"""Incremental provider SSE -> existing validated provider.turn result contract.

Reasoning/signatures/tool arguments remain request-local; only public text deltas
reach the client. No model-name heuristics, requests retries, or new tools.
"""
import codecs
import json
import re
from .policy import AiError
from .model_capabilities import MAX_PROVIDER_BYTES, MAX_REPLY_CHARACTERS
from .provider_contract import InvalidProviderResponse


def invalid(reason="sse_event_shape"):
    return InvalidProviderResponse(reason, stage="stream", mode="sse")


class ProviderStream:
    def __init__(self, protocol, on_text, on_thinking=None):
        self.protocol, self.on_text, self.on_thinking = protocol, on_text, on_thinking
        self._thinking_notified = False
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.buffer, self.done, self.started, self.stopped = "", False, False, False
        self.message = {"content": "", "reasoning_content": ""}
        self.calls, self.blocks, self.partial_json = {}, {}, {}
        self.closed_blocks = set()
        self.result, self.reason, self.text_count = {}, None, 0

    def _notify_thinking(self):
        if self.on_thinking and not self._thinking_notified:
            self._thinking_notified = True
            self.on_thinking()

    def text(self, value):
        if not isinstance(value, str):
            raise invalid("sse_content_text_shape")
        self.text_count += len(value)
        if self.text_count > MAX_REPLY_CHARACTERS:
            raise AiError("模型回复超过系统消息上限", "response_too_large", 503)
        if value:
            self.on_text(value)

    def feed(self, chunk):
        self.buffer += self.decoder.decode(chunk)
        while not self.done:
            boundary = re.search(r"\r?\n\r?\n", self.buffer)
            if not boundary:
                break
            block = self.buffer[:boundary.start()]
            if self.protocol == "openai_responses" and len(block.encode()) > MAX_PROVIDER_BYTES:
                raise invalid("sse_event_size")
            self.buffer = self.buffer[boundary.end():]
            data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if not data:
                continue
            if data == "[DONE]":
                if self.protocol in {"anthropic", "openai_responses"} or self.reason not in {"stop", "length", "tool_calls"}:
                    raise invalid("sse_terminal_order")
                self.done = True
                break
            try:
                event = json.loads(data)
            except (ValueError, RecursionError) as error:
                raise invalid("sse_event_json") from error
            if not isinstance(event, dict) or event.get("error"):
                raise invalid("sse_error_event" if isinstance(event, dict) and event.get("error") else "sse_event_shape")
            if self.protocol == "openai_responses":
                self.responses(event)
            elif self.protocol == "anthropic":
                self.anthropic(event)
            else:
                self.openai(event)
        # A Responses terminal event repeats the complete response, including
        # every output item. Bound it like a JSON response, not a small delta.
        limit = MAX_PROVIDER_BYTES if self.protocol == "openai_responses" else 256 * 1024
        if len(self.buffer.encode()) > limit:
            raise invalid("sse_event_size")

    def responses(self, event):
        from .provider_responses import normalize
        kind = event.get("type")
        if not isinstance(kind, str):
            raise invalid()
        if kind in {"response.output_text.delta", "response.refusal.delta"}:
            delta = event.get("delta")
            self.text(delta)
            self.message["content"] += delta
        elif kind in {"response.completed", "response.incomplete"}:
            result = event.get("response")
            if not isinstance(result, dict) or kind != "response." + str(result.get("status")):
                raise invalid("responses_terminal_shape")
            final = normalize(result)["publicText"]
            if self.text_count and self.message["content"] != final:
                raise invalid("responses_stream_text_mismatch")
            if not self.text_count:
                self.text(final)
            self.result, self.done = result, True
        elif kind in {"error", "response.failed", "response.cancelled"}:
            raise invalid("responses_stream_failure")

    def openai(self, event):
        if "id" in event:
            self.result["id"] = event["id"]
        if isinstance(event.get("usage"), dict):
            self.result["usage"] = event["usage"]
        choices = event.get("choices")
        if choices == [] and event.get("usage"):
            return
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict) or choices[0].get("index", 0) != 0:
            raise invalid("sse_choices_shape")
        choice = choices[0]
        delta = choice.get("delta", {})
        if not isinstance(delta, dict):
            raise invalid("sse_delta_shape")
        if self.reason is not None:
            # Some compatible providers report usage with a single empty
            # choice after the terminal choice, before [DONE]. This frame
            # carries no further text, reasoning or tool arguments.
            if isinstance(event.get("usage"), dict) and not delta and choice.get("finish_reason") is None:
                return
            raise invalid("sse_payload_after_terminal")
        if delta.get("content") is not None:
            self.text(delta["content"])
            self.message["content"] += delta["content"]
        if delta.get("reasoning_content") is not None:
            if not isinstance(delta["reasoning_content"], str):
                raise invalid("sse_reasoning_shape")
            if delta["reasoning_content"]:
                self._notify_thinking()
            self.message["reasoning_content"] += delta["reasoning_content"]
        updates = delta.get("tool_calls")
        if updates is None:
            updates = []
        if not isinstance(updates, list) or len(updates) > 8:
            raise invalid("sse_tool_calls_shape")
        for update in updates:
            if not isinstance(update, dict) or type(update.get("index")) is not int or not 0 <= update["index"] < 8:
                raise invalid("sse_tool_index")
            if update.get("type", "function") != "function":
                raise invalid("sse_tool_type")
            call = self.calls.setdefault(update["index"], {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            function = update.get("function", {})
            if not isinstance(function, dict):
                raise invalid("sse_tool_function_shape")
            for container, key, value in [(call, "id", update.get("id")), (call["function"], "name", function.get("name")), (call["function"], "arguments", function.get("arguments"))]:
                if value is not None:
                    if not isinstance(value, str):
                        raise invalid("sse_tool_fragment_shape")
                    container[key] += value
        if choice.get("finish_reason") is not None:
            self.reason = choice["finish_reason"]
            if self.reason not in ("stop", "length", "tool_calls"):
                raise invalid("sse_finish_reason")

    def anthropic(self, event):
        kind = event.get("type")
        if kind == "ping":
            return
        if kind == "message_start":
            if (self.started or not isinstance(event.get("message"), dict)
                    or not isinstance(event["message"].get("usage", {}), dict)):
                raise invalid()
            self.started = True
            self.result = {**event["message"]}
        elif not self.started or self.stopped:
            raise invalid()
        elif kind == "content_block_start":
            index, block = event.get("index"), event.get("content_block")
            if type(index) is not int or not 0 <= index < 32 or index in self.blocks or not isinstance(block, dict):
                raise invalid()
            self.blocks[index] = {**block}
            if block.get("type") == "text":
                self.text(block.get("text", ""))
        elif kind == "content_block_delta":
            index, delta = event.get("index"), event.get("delta")
            if type(index) is not int or index not in self.blocks or index in self.closed_blocks or not isinstance(delta, dict):
                raise invalid()
            block = self.blocks[index]
            mapping = {"text_delta": ("text", "text"), "thinking_delta": ("thinking", "thinking"), "signature_delta": ("thinking", "signature")}
            delta_type = delta.get("type")
            if isinstance(delta_type, str) and delta_type in mapping:
                block_type, key = mapping[delta_type]
                value = delta.get(key)
                if block.get("type") != block_type or not isinstance(value, str):
                    raise invalid()
                block[key] = block.get(key, "") + value
                if key == "text":
                    self.text(value)
                elif key == "thinking" and value:
                    self._notify_thinking()
            elif delta_type == "input_json_delta" and block.get("type") == "tool_use" and isinstance(delta.get("partial_json"), str):
                self.partial_json[index] = self.partial_json.get(index, "") + delta["partial_json"]
            else:
                raise invalid()
        elif kind == "content_block_stop":
            index = event.get("index")
            if type(index) is not int or index not in self.blocks or index in self.closed_blocks:
                raise invalid()
            self.closed_blocks.add(index)
            if index in self.partial_json:
                raw_json = self.partial_json.pop(index)
                try:
                    self.blocks[index]["input"] = json.loads(raw_json) if raw_json.strip() else {}
                except (ValueError, RecursionError) as error:
                    raise invalid("sse_tool_arguments_json") from error
            elif self.blocks[index].get("type") == "tool_use" and self.blocks[index].get("input") is None:
                self.blocks[index]["input"] = {}
        elif kind == "message_delta":
            if not isinstance(event.get("delta"), dict) or not isinstance(event.get("usage", {}), dict):
                raise invalid()
            self.reason = event["delta"].get("stop_reason") or self.reason
            self.result["usage"] = {**self.result.get("usage", {}), **event.get("usage", {})}
        elif kind == "message_stop":
            if self.reason not in ("end_turn", "tool_use", "max_tokens", "stop_sequence") or self.partial_json or set(self.blocks) != self.closed_blocks:
                raise invalid()
            self.done, self.stopped = True, True
        else:
            raise invalid()

    def finish(self):
        self.decoder.decode(b"", final=True)
        if not self.done:
            raise invalid("sse_incomplete")
        if self.protocol == "openai_responses":
            return self.result
        if self.protocol == "anthropic":
            return {**self.result, "content": [self.blocks[k] for k in sorted(self.blocks)], "stop_reason": self.reason}
        if self.calls:
            self.message["tool_calls"] = [self.calls[k] for k in sorted(self.calls)]
        if self.reason == "tool_calls" and not self.calls:
            raise invalid("sse_missing_tool_calls")
        return {**self.result, "choices": [{"message": self.message, "finish_reason": self.reason}]}
