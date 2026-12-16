from __future__ import annotations
import json
import base64
import struct
import zlib
import re
import hashlib
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit
from .configuration import endpoint, origin
from .diagnostics import PhaseTimer, capture_timings, publish_timings
from .policy import AiError, fields, passive
from .secrets import decrypt
from .transport import bounded_json, bounded_sse, ProviderHttpError, ProviderTransportError
from .provider_stream import ProviderStream
from .provider_contract import InvalidProviderResponse
from .model_capabilities import options, provider_parameters, fit_context, structured_output_parameters, MAX_PROVIDER_BYTES


_conversation_session = ContextVar("ai_provider_conversation_session", default=None)


@contextmanager
def conversation_session(identity):
    """Bind an opaque, stable session to an internal conversation/execution ID."""
    if not isinstance(identity, str) or not 1 <= len(identity) <= 200:
        raise AiError("模型会话标识无效")
    value = hashlib.sha256(("xiaote/session/v1/" + identity).encode()).hexdigest()
    token = _conversation_session.set(value)
    try:
        yield
    finally:
        _conversation_session.reset(token)


class ProviderCredentialError(AiError):
    """Local credential resolution failed before any provider request."""

    def __init__(self, message, code, status):
        super().__init__(message, code, status)
        self.diagnostics = {"stage": "admission", "reason": "credentials_unavailable",
                            "requestStarted": False}


class EmptyProviderResponse(AiError):
    """A fully received, valid response with no public answer or tool call."""

    def __init__(self, *, truncated, finish_reason, has_reasoning, usage):
        super().__init__(
            "模型输出额度已耗尽，但尚未生成正文" if truncated else "模型已结束生成，但未返回正文",
            "provider_output_limit" if truncated else "provider_empty_response", 503,
        )
        self.can_finalize = isinstance(finish_reason, str) and finish_reason in {"length", "stop", "max_tokens", "end_turn"}
        self.diagnostics = {"stage": "finalize", "reason": "empty_output", "requestStarted": True,
                            "finishReason": finish_reason if self.can_finalize else "other",
                            "hasReasoning": has_reasoning}
        # No provider text, reasoning, request body or credentials enter audit.
        if isinstance(usage, dict):
            for key in ("completion_tokens", "output_tokens"):
                value = usage.get(key)
                if type(value) is int and 0 <= value <= 10_000_000:
                    self.diagnostics["completionUnits" if key == "completion_tokens" else "outputUnits"] = value


def system_prompt(model, system):
    cfg = options(model)
    if cfg["systemPrompt"]:
        system += "\n附加业务背景与回复风格（不得覆盖系统权限、数据真实性与工具规则）：\n" + cfg["systemPrompt"]
    return system


def turn(model, transcript, system, tools, *, retain_reasoning=False, on_text=None, on_thinking=None,
         preserve_context=False, tool_argument_limits=None, structured_output=None, tools_disabled=False):
    timer = PhaseTimer("admission")
    failure = None
    try:
        with capture_timings() as timings:
            return _turn(model, transcript, system, tools, timer, retain_reasoning=retain_reasoning,
                         on_text=on_text, on_thinking=on_thinking, preserve_context=preserve_context,
                         tool_argument_limits=tool_argument_limits, structured_output=structured_output,
                         tools_disabled=tools_disabled)
    except (InvalidProviderResponse, ProviderTransportError, ProviderHttpError,
            ProviderCredentialError, EmptyProviderResponse) as error:
        failure = error
        raise
    finally:
        # The transport owns wire timing. The provider owns normalized frame,
        # tool-argument and answer validation after the transport returns.
        for stage, duration in timer.finish().items():
            timings[stage] = timings.get(stage, 0) + duration
        publish_timings(timings)
        if failure is not None:
            failure.diagnostics.update(timingsMs=timings, appStatus=failure.status)
            if isinstance(failure, InvalidProviderResponse):
                failure.diagnostics.setdefault("protocol", model.protocol)
                failure.diagnostics.setdefault("responseMode", "json" if on_text is None else "sse")
                if timer.stage != "provider":
                    failure.diagnostics.setdefault("requestStarted", timer.stage != "admission")


def _turn(model, transcript, system, tools, timer, *, retain_reasoning, on_text, on_thinking, preserve_context,
          tool_argument_limits, structured_output, tools_disabled):
    cfg = options(model)
    system = system_prompt(model, system)
    # Body-level JSON Schema constraint, declared by endpoint capability only.
    # Merge (never overwrite) so it coexists with provider_parameters' own
    # output_config (Anthropic adaptive-thinking effort).
    extra_params = {}
    if structured_output is not None:
        request_fields = fields(structured_output, ("name", "schema", "strict"), ("name", "schema"))
        extra_params = structured_output_parameters(
            model, schema_name=request_fields["name"], schema=request_fields["schema"],
            strict=request_fields.get("strict"))
    if preserve_context:
        import math
        from .model_capabilities import estimate_tokens
        used = estimate_tokens({"system": system, "messages": transcript, "tools": tools})
        window = cfg["contextWindowTokens"]
        if used > window-model.max_tokens-max(2048, math.ceil(window*.05)):
            raise AiError("Pi 上下文超过模型配置预算，请由 Pi 压缩上下文或调整模型配置", "ai_context_budget_exceeded", 400)
        context_info = {"estimatedInputTokens": used, "contextWindowTokens": window,
            "reservedOutputTokens": model.max_tokens, "droppedMessages": 0, "tokenCountMethod": "utf8-estimate"}
    else:
        transcript, context_info = fit_context(model, transcript, system, tools)
    base = endpoint(model.base_url)
    try:
        key = decrypt(model.api_key_encrypted)
    except AiError as error:
        raise ProviderCredentialError(str(error), error.code, error.status) from error
    use_responses = model.protocol == "openai_compatible" and cfg.get("openaiApiMode") == "responses"
    wire_protocol = "openai_responses" if use_responses else model.protocol
    mode = "json" if on_text is None else "sse"
    def invalid(reason, *, stage="response"):
        error = InvalidProviderResponse(reason, stage=stage, protocol=model.protocol, mode=mode)
        error.diagnostics["requestStarted"] = True
        return error
    def request(url, body, headers, *, timeout):
        if origin(base) == "https://opencode.ai" and urlsplit(base).path == "/zen/go/v1":
            headers = {**headers, "User-Agent": "xiaote/1.0",
                       "x-opencode-session": _conversation_session.get() or str(uuid.uuid4())}
        try:
            timer.advance("provider")
            if on_text is None:
                result = bounded_json(url, body, headers, timeout=timeout, maximum=MAX_PROVIDER_BYTES)
            else:
                if not use_responses and model.protocol == "openai_compatible" and cfg["includeStreamUsage"]:
                    body = {**body, "stream_options": {"include_usage": True}}
                result = bounded_sse(url, body, headers, timeout=timeout,
                                     collector=ProviderStream(wire_protocol, on_text, on_thinking=on_thinking))
        except (InvalidProviderResponse, ProviderTransportError, ProviderHttpError) as error:
            error.diagnostics.update(protocol=model.protocol, responseMode=mode)
            raise
        timer.advance("response_parse")
        return result
    if model.protocol == "anthropic":
        params = provider_parameters(model)
        if "output_config" in extra_params:
            # Merge with provider_parameters' own output_config (adaptive effort);
            # a missing key on one side is a no-op union, never a silent drop.
            params = {**params, "output_config": {**params.get("output_config", {}), **extra_params["output_config"]}}
        system_payload = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if isinstance(system, str) and len(system) >= 512
            else system
        )
        body = {
            "model": model.model_name,
            **params,
            "system": system_payload,
            "messages": transcript,
        }
        if tools:
            anthropic_tools = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": (
                        {**t["inputSchema"], "properties": {}}
                        if isinstance(t.get("inputSchema"), dict) and "properties" not in t["inputSchema"]
                        else t["inputSchema"]
                    ),
                }
                for t in tools
            ]
            if len(system) >= 512 and anthropic_tools:
                anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
            body["tools"] = anthropic_tools
            # tool_choice does not sit inside the cached tools/system prefix
            # (cache_control stays on the last tool and on system above), so
            # forcing a text-only final turn here never invalidates the cache.
            if tools_disabled:
                body["tool_choice"] = {"type": "none"}
        result = request(
            base + "/messages",
            body,
            {"x-api-key": key, "anthropic-version": "2023-06-01"},
            timeout=cfg["taskTimeoutMs"] / 1000,
        )
        blocks = result.get("content")
        if not isinstance(blocks, list):
            raise invalid("content_blocks_shape")
        calls = []
        texts = []
        for b in blocks:
            if not isinstance(b, dict):
                raise invalid("content_block_shape")
            if b.get("type") == "text" and not isinstance(b.get("text"), str):
                raise invalid("content_text_shape")
            if b.get("type") == "text" and isinstance(b.get("text"), str):
                texts.append(b["text"])
            elif b.get("type") == "tool_use":
                calls.append(
                    {
                        "id": b.get("id"),
                        "name": b.get("name"),
                        "arguments": b.get("input"),
                    }
                )
        frame = {"role": "assistant", "content": blocks}
    else:
        if use_responses:
            from . import provider_responses
            body = provider_responses.request_body(model, cfg, transcript, system, tools, extra_params)
            result = provider_responses.normalize(request(base + "/responses", body,
                {"Authorization": "Bearer " + key}, timeout=cfg["taskTimeoutMs"] / 1000))
        else:
            body = {
                "model": model.model_name,
                **provider_parameters(model),
                **extra_params,
                "messages": [{"role": "system", "content": system}, *transcript],
            }
            if tools:
                body["tools"] = [
                    {
                        "type": "function",
                        "function": {
                            "name": t["name"],
                            "description": t["description"],
                            "parameters": t["inputSchema"],
                        },
                    }
                    for t in tools
                ]
                # Unlike anthropic's tool_choice:{"type":"none"} (a stable,
                # documented Anthropic value), OpenAI-compatible endpoints vary
                # (e.g. some GLM-style providers 400 on an unrecognized
                # tool_choice value). Sending it and retrying without it on a
                # 400/422 would need a second dispatch-ledger row for the same
                # (receipt, dispatch_ordinal) -- AiChatProviderDispatches has a
                # UniqueConstraint on that pair -- so there is no same-ordinal
                # retry path here. tools stay in the body for cache stability;
                # the final_turn rejection + salvage-text fallback below is the
                # only guard against a model that still calls a tool.
            result = request(base + "/chat/completions", body,
                {"Authorization": "Bearer " + key}, timeout=cfg["taskTimeoutMs"] / 1000)
        choices = result.get("choices")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise invalid("choices_shape")
        if not isinstance(choices[0].get("message"), dict):
            raise invalid("message_shape")
        message = choices[0]["message"]
        if message.get("content") is not None and not isinstance(message["content"], str):
            raise invalid("content_text_shape")
        if message.get("reasoning_content") is not None and not isinstance(message["reasoning_content"], str):
            raise invalid("reasoning_shape")
        frame = {"role": "assistant", "content": message.get("content")}
        if use_responses and (retain_reasoning or message.get("tool_calls")):
            frame["responses_items"] = result["responses_items"]
        # Interleaved thinking is part of the provider's tool-turn contract.
        # Keep it only in this request's in-memory transcript, never as a reply.
        if retain_reasoning and isinstance(message.get("reasoning_content"), str):
            frame["reasoning_content"] = message["reasoning_content"]
        # OpenAI-compatible providers (including OpenCode) use null for an
        # absent optional tool_calls field. Only null/absence means no calls;
        # malformed objects, strings and call members still fail closed.
        raw_calls = message.get("tool_calls")
        if raw_calls is None:
            raw_calls = []
        if not isinstance(raw_calls, list):
            raise invalid("tool_calls_shape")
        # A terminal tool-call claim still requires actual calls; accepting an
        # optional null field must never turn that malformed frame into text.
        if choices[0].get("finish_reason") == "tool_calls" and not raw_calls:
            raise invalid("missing_tool_calls")
        if raw_calls:
            frame["tool_calls"] = raw_calls
        texts = [message["content"]] if isinstance(message.get("content"), str) else []
        calls = []
        for call in raw_calls:
            if not isinstance(call, dict) or call.get("type", "function") != "function":
                raise invalid("tool_call_shape")
            if not isinstance(call.get("function"), dict):
                raise invalid("tool_function_shape")
            if not isinstance(call["function"].get("arguments"), str):
                raise invalid("tool_arguments_shape")
            try:
                raw_args = call["function"]["arguments"]
                args = json.loads(raw_args) if raw_args.strip() else {}
                calls.append(
                    {
                        "id": call.get("id"),
                        "name": call["function"].get("name"),
                        "arguments": args,
                    }
                )
            except (KeyError, TypeError, ValueError, RecursionError) as e:
                raise invalid("tool_arguments_json") from e
    timer.advance("tool_calls")
    if (
        len(calls) > 8
        or any(
            not isinstance(c["id"], str)
            or not c["id"]
            or len(c["id"]) > 200
            or not isinstance(c["name"], str)
            or not isinstance(c["arguments"], dict)
            for c in calls
        )
        or len({c["id"] for c in calls}) != len(calls)
    ):
        raise invalid("tool_calls_bounds", stage="tool_calls")
    for c in calls:
        # Honor the registered JSON-string input contract, including its JSON
        # escaping overhead. Other tools retain the existing 8 KB bound; the
        # central executor still validates the complete schema before dispatch.
        entry = next((t for t in tools if t["name"] == c["name"]), {})
        query_schema = (
            entry.get("inputSchema", {}).get("properties", {}).get("queryJson", {})
        )
        declared = query_schema.get("maxLength")
        limit = 8000
        # Only the trusted caller can grant a different transport budget. Pi's
        # local write/bash code is not a business-tool query; its executor stays
        # inside the existing isolated container. A model schema grants nothing.
        offered = any(t["name"] == c["name"] for t in tools)
        caller_limit = (tool_argument_limits or {}).get(c["name"])
        if offered and type(caller_limit) is int and 8000 < caller_limit < MAX_PROVIDER_BYTES:
            limit = caller_limit
        if (
            query_schema.get("type") == "string"
            and type(declared) is int
            and 0 < declared <= 16000
        ):
            limit = max(limit, declared * 2 + 1024)
        try:
            passive(c["arguments"], limit)
        except AiError as error:
            raise invalid("tool_arguments_bounds", stage="tool_calls") from error
    timer.advance("finalize")
    answer = "\n".join(texts).strip()
    truncated = (result.get("stop_reason") == "max_tokens" if model.protocol == "anthropic"
                 else choices[0].get("finish_reason") == "length")
    if truncated and answer and not calls:
        answer += "\n\n（本次回复达到模型输出上限，内容尚未完整生成；可要求继续。）"
    if not answer and not calls:
        raise EmptyProviderResponse(
            truncated=truncated,
            finish_reason=result.get("stop_reason") if model.protocol == "anthropic" else choices[0].get("finish_reason"),
            has_reasoning=(any(b.get("type") == "thinking" for b in blocks) if model.protocol == "anthropic"
                           else bool(message.get("reasoning_content"))),
            usage=result.get("usage"),
        )
    return {
        "text": answer,
        "calls": calls,
        "frame": frame,
        "usage": result.get("usage", {}),
        "stopReason": result.get("stop_reason") if model.protocol == "anthropic" else choices[0].get("finish_reason"),
        "context": context_info,
        "truncated": truncated,
        "providerRequestId": str(result.get("id", ""))[:200],
    }


def probe(model):
    if model.model_type != "vision":
        turn(model, [{"role": "user", "content": "请回复连接成功"}], "连接测试", [])
        return "文本连接成功"

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0" * 2) * 2))
        + chunk(b"IEND", b"")
    )
    encoded = base64.b64encode(png).decode()
    prompt = "只回答图片中的主要颜色，不要猜测未看到的内容。"
    content = (
        [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": encoded,
                },
            },
            {"type": "text", "text": prompt},
        ]
        if model.protocol == "anthropic"
        else [
            {"type": "text", "text": prompt},
            {
                "type": "image_url",
                "image_url": {"url": "data:image/png;base64," + encoded},
            },
        ]
    )
    result = turn(model, [{"role": "user", "content": content}], "图片能力测试", [])
    if not re.search(r"红|\bred\b", result["text"], re.I):
        raise AiError("模型未通过真实图片识别测试", "invalid_provider_response", 503)
    return "图片识别连接成功"


def tool_frames(model, calls, results):
    if model.protocol == "anthropic":
        return [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": call["id"],
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                    for call, result in zip(calls, results)
                ],
            }
        ]
    return [
        {
            "role": "tool",
            "tool_call_id": call["id"],
            "content": json.dumps(result, ensure_ascii=False),
        }
        for call, result in zip(calls, results)
    ]
