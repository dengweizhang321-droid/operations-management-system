"""Synthetic provider probes; no business tool, data or external delivery."""
import json
import uuid
from copy import deepcopy
from django.db.models import F, JSONField
from django.db.models.functions import Cast
from django.utils import timezone
from . import output_schemas
from .policy import AiError, canonical, digest, mutation, current_principal
from .provider_contract import PROVIDER_ADAPTER_VERSION, InvalidProviderResponse
from .model_capabilities import options, structured_output_parameters

LABELS = {"connection": "普通连接", "tool_roundtrip_json": "非流式工具闭环",
          "tool_roundtrip_sse": "SSE 工具闭环", "structured_output": "Skill 原生 JSON Schema"}
KINDS = {"connection": "connection", "tool_roundtrip_json": "nonStreaming", "tool_roundtrip_sse": "sse",
         "structured_output": "structuredOutput"}
STRUCTURED_CONTRACT = "skill-candidate-v1"


class ProbeIntentPending(AiError):
    def __init__(self):
        super().__init__("此配置的同项测试已受理或结果未知，请等待回执或人工核对。", "conflict", 409)


def check_probe_intent(request_id, *, path, audit_name, intent, legacy_args):
    """Check and return the audit binding while holding the AI mutation lock."""
    from . import models
    from .control_models import AiWriteReceipt

    binding = "model-probe-intent-" + digest(intent)
    pending = AiWriteReceipt.objects.filter(path=path, request_id__startswith="w10-probe-",
        status__in=("processing", "stale_manual_review")).exclude(request_id=request_id).values("request_id")
    started = models.AiToolAuditLogs.objects.filter(tool_name=audit_name, status="started", request_id__in=pending)
    # Earlier candidates put the signed request ID in invocation_id. They
    # did not record a version for native Schema, so those rows fence the model ID.
    legacy = started.filter(invocation_id=F("request_id")).annotate(_args=Cast("arguments_json", JSONField()))
    if started.filter(invocation_id=binding).exists() or legacy.filter(**{
        "_args__" + key: value for key, value in legacy_args.items()
    }).exists():
        raise ProbeIntentPending()
    return binding


def fingerprint(model):
    # Version changes on every configuration save, including credential edits.
    # No credential bytes or credential digest enter the stored evidence.
    # "pricing" is deliberately excluded from the hashed options: it is a
    # billing concern, not a provider-endpoint capability, so configuring or
    # changing a unit price must not itself read as "untested configuration"
    # here (model.version already changes on every save regardless).
    capability_options = {k: v for k, v in options(model).items() if k != "pricing"}
    return digest(canonical({"modelId": model.id, "modelVersion": model.version,
        "adapterVersion": PROVIDER_ADAPTER_VERSION, "protocol": model.protocol,
        "modelType": model.model_type, "modelName": model.model_name,
        "baseUrl": model.base_url, "maxTokens": model.max_tokens,
        "timeoutMs": model.timeout_ms, "reasoningMode": model.reasoning_mode,
        "temperatureMilli": model.temperature_milli, "maxToolRounds": model.max_tool_rounds,
        "maxTotalToolCalls": model.max_total_tool_calls, "options": capability_options}))


def stored(model):
    try:
        value = json.loads(model.last_test_result or "")
        return value if isinstance(value, dict) and value.get("kind") == "provider-capabilities-v1" else {}
    except (ValueError, TypeError):
        return {}


def thinking_levels_record(model):
    """The thinking_levels probe's own stored result, or None when absent/stale.

    Kept separate from record()/summary() by design (task requirement: the
    other four probes' storage and display shape is unchanged). A stale
    result (configuration edited or adapter upgraded since the probe ran) is
    not surfaced as current -- same staleness rule the other four probes use.
    """
    value = stored(model)
    current = value.get("fingerprint") == fingerprint(model) and value.get("adapterVersion") == PROVIDER_ADAPTER_VERSION
    result = value.get("thinkingLevels")
    return result if current and isinstance(result, dict) else None


def record(model):
    value = stored(model)
    current = value.get("fingerprint") == fingerprint(model) and value.get("adapterVersion") == PROVIDER_ADAPTER_VERSION
    result = {"adapterVersion": PROVIDER_ADAPTER_VERSION}
    for key in KINDS.values():
        observation = value.get(key, {})
        applicable = current
        if key == "structuredOutput" and isinstance(observation, dict):
            applicable = applicable and observation.get("schemaDigest") == output_schemas.resolve(STRUCTURED_CONTRACT)["schemaDigest"]
        status = observation.get("status") if isinstance(observation, dict) else None
        known = {"passed", "failed", "inconclusive"}
        item = {"status": (status if applicable else "expired") if isinstance(status, str) and status in known else "unverified"}
        if isinstance(observation, dict):
            for field in ("testedAt", "errorCode", "reason"):
                if isinstance(observation.get(field), str) and len(observation[field]) <= 100:
                    item[field] = observation[field]
        result[key] = item
    return result


def summary(model):
    value = record(model)
    labels = {"passed": "通过", "failed": "失败", "inconclusive": "未取得结论", "expired": "已过期，需重测", "unverified": "未验证"}
    return " · ".join(f"{LABELS[mode]}：{labels[value[key]['status']]}" for mode, key in KINDS.items())


def require_structured(model, contract):
    value = stored(model)
    observation = value.get("structuredOutput", {})
    if (value.get("fingerprint") != fingerprint(model)
            or value.get("adapterVersion") != PROVIDER_ADAPTER_VERSION
            or not isinstance(observation, dict) or observation.get("status") != "passed"
            or observation.get("schemaDigest") != contract["schemaDigest"]
            or options(model)["structuredOutputSupport"] != "json_schema"):
        raise AiError("该模型当前配置尚未通过 Skill 原生 JSON Schema 测试，请在 AI 管理中核验",
                      "structured_output_unverified", 409)


def structured_probe(model, contract, before_call):
    from . import provider
    schema = deepcopy(contract["schema"])
    # The randomly generated value exists only in the native schema, not in
    # the prompt or a tool definition. Plain JSON and ignored schemas fail.
    schema["properties"]["goal"]["enum"] = ["SCHEMA_OK_" + uuid.uuid4().hex]
    structured = {"name": contract["name"], "schema": schema}
    structured_output_parameters(model, schema_name=structured["name"], schema=schema)
    with provider.conversation_session("schema-probe-" + uuid.uuid4().hex):
        before_call(1)
        result = provider.turn(model, [{"role": "user", "content": "测试正文格式。"}],
                               "只返回单词 READY。", [], structured_output=structured, preserve_context=True)
    try:
        if (result["calls"] or result["truncated"]
                or not output_schemas.matches(json.loads(result["text"]), schema)):
            raise ValueError
    except (ValueError, TypeError, RecursionError) as error:
        raise InvalidProviderResponse("probe_native_schema_mismatch", stage="capability",
                                      protocol=model.protocol, mode="json") from error


def probe_outcome_known(error):
    from . import provider, transport
    if isinstance(error, provider.ProviderCredentialError):
        return True
    if isinstance(error, transport.ProviderTransportError):
        return not error.diagnostics["requestStarted"]
    if isinstance(error, transport.ProviderHttpError):
        return error.diagnostics["httpStatus"] < 500
    return error.code not in {"provider_timeout", "provider_unavailable", "service_unavailable"}


def tool_roundtrip(model, *, streaming, before_call):
    from . import provider
    tool = {"name": "provider_roundtrip_check", "description": "仅供模型能力测试的合成工具，无业务数据。",
            "inputSchema": {"type": "object", "properties": {"probe": {"type": "string", "enum": ["ready"]}},
                            "required": ["probe"], "additionalProperties": False}}
    system = "这是合成工具闭环测试。必须先调用 provider_roundtrip_check，参数 probe=ready；取得工具结果后，只原样回答工具结果的 answer 字段，不加其他文字。"
    frames = [{"role": "user", "content": "请执行工具闭环测试。"}]
    kw = {"on_text": lambda _: None} if streaming else {}
    mode = "sse" if streaming else "json"
    with provider.conversation_session("capability-probe-" + uuid.uuid4().hex):
        before_call(1)
        first = provider.turn(model, frames, system, [tool], retain_reasoning=True, **kw)
        if (first["truncated"] or len(first["calls"]) != 1
                or first["calls"][0]["name"] != tool["name"]
                or first["calls"][0]["arguments"] != {"probe": "ready"}):
            raise InvalidProviderResponse("probe_tool_request", stage="capability", protocol=model.protocol, mode=mode)
        # Generated after turn one, so ordinary text connectivity cannot pass.
        answer = "CAPABILITY_OK_" + uuid.uuid4().hex
        frames += [first["frame"], *provider.tool_frames(model, first["calls"], [{"answer": answer}])]
        before_call(2)
        second = provider.turn(model, frames, system, [], retain_reasoning=True, **kw)
        if second["calls"] or second["truncated"] or second["text"] != answer:
            raise InvalidProviderResponse("probe_final_answer", stage="capability", protocol=model.protocol, mode=mode)


THINKING_PROBE_PROMPT = "小明有 3 个苹果，又买了 4 个，之后吃掉 2 个，还剩多少个？只回复数字，不要解释。"
# A one-shot "reply with a digit" prompt needs no reasoning at all, so a
# model could pass every level without ever actually thinking. This small
# two-step arithmetic question needs at least a step of reasoning to answer
# correctly.
# max_tokens for the probe's own synthetic request, kept well below the
# model's configured max_tokens to bound real spend. 2048 (not a tiny
# constant) so a genuinely higher reasoning level actually has room to
# produce more completion/reasoning tokens than a lower one -- a floor
# too close to the answer's own length would suppress exactly the
# difference between levels the probe exists to detect.
THINKING_PROBE_NON_BUDGET_MAX_TOKENS = 2048
THINKING_PROBE_BUDGET_REPLY_MARGIN = 256  # Headroom for the final answer after anthropic_budget's own thinking budget.


def _thinking_levels_probe(model, principal, request_id):
    """One short real request per thinking_levels_for_model() level, in order.

    Stops at the first level whose outcome is unknown (probe_outcome_known()
    false) rather than continuing to a level that might re-send a dispatch
    the provider already received -- same "unknown means stop, don't retry"
    rule the other probes follow via dispatch_budget()/record_attempt(), but
    applied across levels here instead of within one.

    Returns (per_level, suspected_ignored, stopped_early, aborted_reason).
    aborted_reason is "model_version_changed" when the configuration changed
    between two levels -- the loop stops immediately but the already-paid-
    for per_level results up to that point are still returned, never
    discarded. Never raises for an individual level's own failure; only a
    hard local/config problem before any request in a level (budget
    exhausted) propagates, matching the other probes' error handling in
    run().
    """
    from . import chat, configuration, provider, transport
    from .pi_native import thinking_levels_for_model
    from .pi_workspace import effective_model
    levels = thinking_levels_for_model(model)
    per_level = []
    reasoning_by_level = {}
    stopped_early = False
    aborted_reason = None
    for level in levels:
        with mutation(principal):
            current_principal(principal, write=True, admin=True)
            current = configuration.resolve_probe_model(model.id)
            if current.version != model.version:
                # The configuration changed mid-probe (another admin edit,
                # or this same edit racing a second tab). Every level
                # completed so far already made a real, billed request --
                # keep those results rather than raising and losing them.
                aborted_reason = "model_version_changed"
                break
            chat.dispatch_budget(principal.email.lower(), model.id)
            chat.audit(principal, request_id, "model_probe", "started",
                       arguments={"modelId": model.id, "mode": "thinking_levels", "level": level,
                                  "adapterVersion": PROVIDER_ADAPTER_VERSION})
        started = timezone.now()
        entry = {"level": level}
        try:
            leveled = effective_model(model, level)
            # Cap this synthetic probe's own output budget well below the
            # model's configured max_tokens (never mutated on the real row --
            # this is the same in-memory copy pattern effective_model()
            # itself uses). anthropic_budget reserves its own fixed thinking
            # budget per level (already validated < the ORIGINAL max_tokens
            # inside effective_model(), not this smaller one), so that
            # format keeps its existing budget-plus-reply-margin rule; every
            # other reasoning format has no fixed token reservation to
            # respect and gets a flat, level-independent cap -- flat so a
            # genuinely higher level still has room to use more of it than a
            # lower one, which a per-level-shrinking cap would suppress.
            cfg = options(leveled)
            if cfg["reasoningFormat"] == "anthropic_budget":
                leveled.max_tokens = min(model.max_tokens, cfg["thinkingBudgetTokens"] + THINKING_PROBE_BUDGET_REPLY_MARGIN)
            else:
                leveled.max_tokens = min(model.max_tokens, THINKING_PROBE_NON_BUDGET_MAX_TOKENS)
            entry["maxTokens"] = leveled.max_tokens
            with transport.request_budget(options(model)["taskTimeoutMs"] / 1000):
                result = provider.turn(leveled, [{"role": "user", "content": THINKING_PROBE_PROMPT}], "思考档测试", [])
            usage = result.get("usage") if isinstance(result, dict) else None
            reasoning = None
            if isinstance(usage, dict):
                detail = usage.get("completion_tokens_details") or usage.get("output_tokens_details")
                if isinstance(detail, dict):
                    value = detail.get("reasoning_tokens", detail.get("thinking_tokens"))
                    if type(value) is int and 0 <= value <= 100_000_000:
                        reasoning = value
            truncated = bool(result.get("truncated")) if isinstance(result, dict) else False
            entry.update(status="ok", reasoningTokens=reasoning, truncated=truncated)
            # A truncated level's reasoning-token count (or lack of one) is
            # not a trustworthy read on how much this level actually
            # thinks -- the response was cut off before finishing, by
            # max_tokens rather than by the model choosing to stop. Exclude
            # it from the suspectedIgnored comparison below rather than
            # measuring an artifact of the cap.
            if not truncated:
                reasoning_by_level[level] = reasoning
        except AiError as error:
            known = probe_outcome_known(error)
            # A level that spent the whole max_tokens budget on reasoning and
            # produced no answer text is a truncation, not an endpoint refusal.
            output_limited = error.code == "provider_output_limit"
            entry.update(status="truncated" if output_limited else "rejected" if known else "error",
                         truncated=True if output_limited else entry.get("truncated", False),
                         errorCode=error.code,
                         httpStatus=error.diagnostics.get("httpStatus") if isinstance(getattr(error, "diagnostics", None), dict) else None)
            per_level.append({**entry, "durationMs": int((timezone.now() - started).total_seconds() * 1000)})
            if not known:
                stopped_early = True
                break
            continue
        per_level.append({**entry, "durationMs": int((timezone.now() - started).total_seconds() * 1000)})
    # suspectedIgnored compares only the lowest and highest LEVELS with a
    # measured reasoning-token count (not the lowest/highest token counts),
    # ignoring whatever happens in between -- a provider that reports
    # non-monotonic middle levels but a genuinely higher top level should
    # not be flagged. Needs at least two measured levels to mean anything.
    measured = [(level, reasoning_by_level[level]) for level in levels
                if level in reasoning_by_level and reasoning_by_level[level] is not None]
    suspected_ignored = len(measured) >= 2 and measured[-1][1] <= measured[0][1]
    return per_level, suspected_ignored, stopped_early, aborted_reason


def run(model, principal, request_id, mode):
    from . import chat, configuration, models as m, provider, transport
    if mode == "thinking_levels":
        current_principal(principal, write=True, admin=True)
        per_level, suspected_ignored, stopped_early, aborted_reason = _thinking_levels_probe(model, principal, request_id)
        if aborted_reason:
            # The configuration changed mid-probe. Whatever row/version
            # exists now was never actually exercised by THIS probe run --
            # attaching these levels' results to it as last_test_result
            # would misrepresent the new configuration as tested. Keep the
            # already-paid-for evidence only in the audit log (a per-level
            # summary: level/status/reasoningTokens), with aborted set, and
            # leave whatever last_test_result the current row already has
            # completely untouched.
            with mutation(principal):
                # The completed-level summary goes into `arguments`, not
                # `result`: chat.audit() only ever stores a one-way digest
                # of `result` (AiToolAuditLogs has no result payload column
                # at all), so putting it there would make this evidence
                # unrecoverable. `arguments` is stored verbatim (redacted by
                # key name, then truncated past 4000 chars) as
                # arguments_json -- the only place on this row a reader can
                # actually read the data back from. The reasoning-token
                # count is named "reasoningCount" here (not
                # "reasoningTokens") because chat.audit()'s redact() blanks
                # any key matching /token/i to guard real secrets, and would
                # otherwise erase this harmless count too.
                chat.audit(principal, request_id, "model_probe", "stopped_unknown",
                           arguments={"modelId": model.id, "mode": "thinking_levels", "providerCalls": len(per_level),
                                      "aborted": aborted_reason,
                                      "completedLevels": [{"level": entry["level"], "status": entry["status"],
                                                            "reasoningCount": entry.get("reasoningTokens")} for entry in per_level]})
            current = configuration.resolve_probe_model(model.id)
            return {"ok": True, "message": f"模型配置在测试过程中发生变化，已完成 {len(per_level)} 个档位的结果未保存，其余档位未测试",
                    "capabilityProbe": record(current),
                    "thinkingLevels": {"testedAt": timezone.now().isoformat(), "levels": per_level,
                                        "stoppedEarly": stopped_early, "suspectedIgnored": suspected_ignored,
                                        "aborted": aborted_reason, "saved": False}}
        with mutation(principal):
            current = m.AiModels.objects.filter(id=model.id, version=model.version).first()
            if not current:
                raise AiError("模型配置已变化，本次测试不适用于当前配置", "model_version_changed", 409)
            value = stored(current)
            if value.get("fingerprint") != fingerprint(current):
                value = {}
            value.update(kind="provider-capabilities-v1", fingerprint=fingerprint(current), adapterVersion=PROVIDER_ADAPTER_VERSION)
            value["thinkingLevels"] = {
                "testedAt": timezone.now().isoformat(), "levels": per_level,
                "stoppedEarly": stopped_early,
                "suspectedIgnored": suspected_ignored,
                **({"suspectedIgnoredReason": "最高档位的思考/推理 Token 数未超过最低档位，疑似该端点未按请求档位实际生效。"} if suspected_ignored else {}),
            }
            current.last_test_result = canonical(value)
            current.last_tested_at = timezone.now()
            current.save(update_fields=["last_test_result", "last_tested_at"])
            # "stopped_unknown" (not "succeeded") when the loop ended on an
            # ambiguous outcome -- the probe did not run to completion the
            # way a normal pass/fail test does, and that distinction matters
            # for anyone reading the audit log rather than the stored result.
            audit_status = "stopped_unknown" if stopped_early else "succeeded"
            chat.audit(principal, request_id, "model_probe", audit_status,
                       arguments={"modelId": model.id, "mode": "thinking_levels", "providerCalls": len(per_level)},
                       result={"levels": len(per_level), "stoppedEarly": stopped_early, "suspectedIgnored": suspected_ignored})
        message = "逐个思考档实测完成" + ("（已在未知结果处停止）" if stopped_early else "")
        return {"ok": True, "message": message,
                "capabilityProbe": record(current), "thinkingLevels": value["thinkingLevels"]}
    if not isinstance(mode, str) or mode not in KINDS:
        raise AiError("模型测试模式无效")
    current_principal(principal, write=True, admin=True)
    contract = output_schemas.resolve(STRUCTURED_CONTRACT) if mode == "structured_output" else None
    attempted = []
    invocation_id = ""
    arguments = {"modelId": model.id, "mode": mode}
    if contract:
        arguments.update(modelVersion=model.version, schemaDigest=contract["schemaDigest"])

    def before_call(ordinal):
        nonlocal invocation_id
        with mutation(principal):
            current_principal(principal, write=True, admin=True)
            current = configuration.resolve_probe_model(model.id)
            if current.version != model.version:
                raise AiError("模型配置已变化，请重新测试", "model_version_changed", 409)
            if contract:
                invocation_id = check_probe_intent(request_id, path="/api/ai/models", audit_name="model_probe",
                    intent=[mode, model.id, model.version, contract["schemaDigest"]],
                    legacy_args={"modelId": model.id, "mode": mode})
            chat.dispatch_budget(principal.email.lower(), model.id)
            chat.audit(principal, request_id, "model_probe", "started",
                       invocation_id=invocation_id,
                       arguments={**arguments, "ordinal": ordinal, "adapterVersion": PROVIDER_ADAPTER_VERSION})
            attempted.append(ordinal)
    error = None
    try:
        with transport.request_budget(options(model)["taskTimeoutMs"] / 1000):
            if mode == "connection":
                before_call(1)
                provider.probe(model)
            elif contract:
                structured_probe(model, contract, before_call)
            else:
                if model.max_tool_rounds < 2 or model.max_total_tool_calls < 1:
                    raise InvalidProviderResponse("probe_budget_insufficient", stage="capability", protocol=model.protocol,
                                                  mode="sse" if mode == "tool_roundtrip_sse" else "json")
                tool_roundtrip(model, streaming=mode == "tool_roundtrip_sse", before_call=before_call)
    except ProbeIntentPending:
        raise
    except AiError as caught:
        error = caught
    observation = {"status": "failed" if error else "passed", "testedAt": timezone.now().isoformat()}
    if error:
        observation["errorCode"] = error.code
        if isinstance(error, InvalidProviderResponse):
            observation["reason"] = error.diagnostics["reason"]
    if contract:
        observation["schemaDigest"] = contract["schemaDigest"]
        if error and observation.get("reason") != "probe_native_schema_mismatch":
            observation["status"] = "inconclusive"
    with mutation(principal):
        # Preserve the other mode's result, but never bind this observation to
        # a configuration edited during a paid call.
        current = m.AiModels.objects.filter(id=model.id, version=model.version).first()
        if not current:
            raise AiError("模型配置已变化，本次测试不适用于当前配置", "model_version_changed", 409)
        value = stored(current)
        if value.get("fingerprint") != fingerprint(model):
            value = {}
        value.update(kind="provider-capabilities-v1", fingerprint=fingerprint(model), adapterVersion=PROVIDER_ADAPTER_VERSION)
        value[KINDS[mode]] = observation
        current.last_test_result = canonical(value)
        current.last_tested_at = timezone.now()
        current.save(update_fields=["last_test_result", "last_tested_at"])
        chat.audit(principal, request_id, "model_probe", "failed" if error else "succeeded",
                   invocation_id=invocation_id, arguments={**arguments, "providerCalls": len(attempted)},
                   result={"status": observation["status"], "reason": observation.get("reason")},
                   error_code=error.code if error else None)
    if error:
        if contract and (not attempted or probe_outcome_known(error)):
            return {"ok": False, "message": str(error), "capabilityProbe": record(current)}
        raise error
    return {"ok": True, "message": LABELS[mode] + "测试通过", "capabilityProbe": record(current)}
