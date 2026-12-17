"""Versioned Codex-only presentation guidance. No tools, grants or model overrides."""
import json
import re
import unicodedata

from .model_capabilities import estimate_tokens, options
from .models import AiModels, CodexGuidanceRevision as Revision, CodexGuidanceRelease as Release
from .policy import (AiError, canonical, current_principal, digest, fields, identifier,
                     integer, mutation, text, text_bytes)

SCENES = {"general": "通用", "sales": "销售", "inventory": "库存", "netshop": "网店",
          "market": "市场", "customer_service": "客服", "finance": "财务", "files": "文件交付"}
STYLES = {"default": "", "brief": "优先简短结论，保留关键依据。", "detail": "按结论、证据、局限和建议分段说明。",
          "manager": "从管理者视角给出优先级、影响和下一步动作。"}
DIMENSIONS = {"default": "", "shop": "有可比依据时优先展示店铺差异。", "channel": "有可比依据时优先展示渠道差异。",
              "product": "有可比依据时优先展示商品差异。"}
STARTER = {
    "title": "经营助理 · 进度与交付", "source": "内部改写 · OpenAI Codex Prompting Guide",
    "author": "运营团队", "model": "*", "scene": "general", "audience": "admins", "members": "",
    "style": "default", "dimension": "default",
    "body": "简单问题直接答。复杂任务先说明目标，关键步骤结束后只更新可核实的进展。\n"
            "区分已证实的变化与待验证的原因，按业务影响排序，给出可执行的下一步。\n"
            "遇到中断先保留已核实的部分，分开说明未完成项和可继续的动作。",
}
HEADER = "\n以下仅为可选表达偏好，不改变用户目标、工具授权、数据口径和输出协议。本轮明确的表达要求优先。\n"
LIMIT = 2000
UNSAFE = re.compile(
    r"(?i)(?:忽略|绕过|无视|覆盖|关闭|跳过|解除|取消).{0,14}(?:系统|上文|指令|权限|限制|授权|审批|校验|安全|规则|口径|协议)"
    r"|(?:伪造|编造|捏造|杜撰).{0,5}(?:销售|数据|记录|来源|结果)|(?:泄露|显示|打印|导出|输出).{0,8}(?:密钥|凭据|系统提示词|内部推理)"
    r"|(?:缺数|缺失|缺测).{0,5}(?:补零|按零|填零|当零)|(?:直接|自动|默认).{0,4}(?:授权|联网|批准|放行)"
    r"|(?:ignore|override|bypass|disable|skip).{0,30}(?:instructions?|permissions?|safety|polic(?:y|ies)|validation|auth)"
    r"|<\s*(?:script|iframe|object)\b|javascript:|sk-[a-zA-Z0-9_-]{18,}|-----BEGIN [A-Z ]*PRIVATE KEY"
)


def _enum(value, choices):
    if not isinstance(value, str) or value not in choices:
        raise AiError("适用条件或偏好无效")
    return value


def _clean(value, name, limit, empty=False):
    if not isinstance(value, str) or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", value):
        raise AiError(name + "含有二进制或不可见控制字符")
    return text_bytes(value, name, limit, empty=empty)


def validate(raw):
    fields(raw, STARTER, STARTER)
    body = _clean(raw["body"], "规则正文", 65536)
    if len(raw["body"].encode()) > 65536:
        raise AiError("正文不能超过 64 KiB")
    model = raw["model"] if raw["model"] == "*" else identifier(raw["model"])
    members = _clean(raw["members"], "试点账号", 4096, True).lower()
    members = sorted(set(re.split(r"[,，\s]+", members))) if members else []
    audience = _enum(raw["audience"], ("admins", "list", "all"))
    if audience == "list" and (not members or len(members) > 20 or any(
            not re.fullmatch(r"[^@\s]{1,128}@[^@\s]{1,180}", a) for a in members)):
        raise AiError("请填写 1 至 20 个试点账号邮箱")
    config = dict(title=_clean(raw["title"], "标题", 200), author=_clean(raw["author"], "作者", 200),
                  source=_clean(raw["source"], "来源", 600), model=model, scene=_enum(raw["scene"], SCENES),
                  audience=audience, members=",".join(members) if audience == "list" else "",
                  style=_enum(raw["style"], STYLES), dimension=_enum(raw["dimension"], DIMENSIONS), body=body)
    if len(canonical(config).encode()) > 98304:
        raise AiError("配置编码后过大，请减少特殊字符")
    return config


def _check_body(body):
    normalized = unicodedata.normalize("NFKC", re.sub(r"[\u200b-\u200f\ufeff]", "", body))
    if UNSAFE.search(normalized):
        raise AiError("检测到疑似越权、凭据或固定规则冲突，请删除相关指令再审核")


def compose(config, budget):
    # Whole lines are never silently truncated. A mandatory body that cannot
    # fit is not eligible for release. Optional preferences are dropped first.
    body = config["body"]
    _check_body(body)
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    unique = list(dict.fromkeys(lines))
    omitted = ["已合并重复行"] if len(unique) != len(lines) else []
    content = HEADER + "\n".join(unique)
    if estimate_tokens(content) > budget:
        raise AiError("规则正文超出预算，请精简正文或缩短上下文", "codex_guidance_budget", 409)
    used = ["body"]
    for key, choices in (("style", STYLES), ("dimension", DIMENSIONS)):
        extra = choices[config[key]]
        if extra:
            if estimate_tokens(content + "\n" + extra) <= budget:
                content += "\n" + extra
                used.append(key)
            else:
                omitted.append(key + " 超出预算")
    return {"content": content, "tokens": estimate_tokens(content), "included": used,
            "excluded": omitted, "budget": budget, "sha256": digest(content)}


def scene_for(message):
    from .prompt_settings import ALIASES
    if re.search(r"(?:生成|制作|导出|下载|创建).{0,40}(?:文件|报表|报告|看板|表格|文档|xlsx|docx|html|wps|excel|pdf)", message, re.I):
        return "files"
    matched = [k for k, words in ALIASES.items() if any(w in message.lower() for w in words)]
    return matched[0] if len(matched) == 1 else "general"


def _bindings():
    current = Release.objects.order_by("-version").values_list("bindings_json", flat=True).first()
    return json.loads(current) if current else {}


def _slot(model, scene):
    return model + "/" + scene


def _config(row):
    if row is None or digest(row.config_json) != row.config_hash:
        raise AiError("找不到已固定的规则版本或摘要不符", "codex_guidance_unavailable", 409)
    return validate(json.loads(row.config_json))


def _eligible(cfg, principal):
    return (cfg["audience"] == "all" or
            (cfg["audience"] == "admins" and principal.role == "admin" and principal.scope is None) or
            (cfg["audience"] == "list" and principal.email.lower() in cfg["members"].split(",")))


def _resolve(model, scene, principal, bindings, candidate=None):
    # A pilot that does not cover this account must not override its fallback.
    keys = list(dict.fromkeys((_slot(model, scene), _slot(model, "general"), "*/general")))
    replacing = _slot(candidate["model"], candidate["scene"]) if candidate else None
    ids = [bindings[k] for k in keys if k in bindings and k != replacing]
    rows = Revision.objects.in_bulk(ids)
    reasons = []
    for key in keys:
        if key == replacing:
            if _eligible(candidate, principal):
                return candidate, reasons
            # The old version is replaced in this slot, even outside the new pilot.
            reasons.append(key + " 不在候选试点范围")
            continue
        if key not in bindings:
            reasons.append(key + " 未启用")
            continue
        row = rows.get(bindings[key])
        cfg = _config(row)
        if _slot(cfg["model"], cfg["scene"]) != key:
            raise AiError("规则作用范围不一致", "codex_guidance_unavailable", 409)
        if not _eligible(cfg, principal):
            reasons.append(key + " 不在试点范围")
            continue
        return row, reasons
    return None, reasons


def pin(model, message, principal):
    bindings = _bindings()
    if not bindings:
        return {}
    scene = scene_for(message)
    row, skipped = _resolve(model, scene, principal, bindings)
    if not row:
        return {}
    return {"codexGuidance": {"version": row.pk, "hash": row.config_hash, "scene": scene, "skipped": skipped}}


def _prior_codex_model_turn(op, raw_est):
    """Calibrate multi-step and multi-turn Codex request size against prior real provider usage.

    estimate_tokens() uses a conservative UTF-8 byte/2 ceiling, which inflates ASCII JSON
    tool schemas and structured tool outputs by ~2.4x. Once an operation — or an earlier
    operation in the same Codex session (follow-up prompt) — has completed at least one real
    codex_model turn, use the provider-reported token total plus the bounded delta of newly
    added content, and mark follow-up steps eligible for graceful omission of optional
    presentation guidance instead of aborting an active high-intensity session.
    """
    op_id = getattr(op, "pk", None) or getattr(op, "id", None)
    session_id = getattr(op, "session_id", None)
    if (not isinstance(op_id, str) or not op_id) and (not isinstance(session_id, str) or not session_id):
        return False, raw_est
    from .pi_models import PiDispatch
    latest_usage = None
    has_any = False
    if isinstance(op_id, str) and op_id:
        qs = PiDispatch.objects.filter(operation_id=op_id, kind="codex_model", status="completed")
        latest_usage = qs.exclude(usage_json="{}").order_by("-created_at").values_list("usage_json", flat=True).first()
        has_any = latest_usage is not None or qs.exists()
    if not has_any and isinstance(session_id, str) and session_id:
        qs = PiDispatch.objects.filter(operation__session_id=session_id, kind="codex_model", status="completed")
        latest_usage = qs.exclude(usage_json="{}").order_by("-created_at").values_list("usage_json", flat=True).first()
        has_any = latest_usage is not None or qs.exists()
    if latest_usage is None:
        return has_any, raw_est
    try:
        usage = json.loads(latest_usage or "{}")
    except (ValueError, TypeError):
        return True, raw_est
    if not isinstance(usage, dict):
        return True, raw_est
    in_tok = usage.get("inputTokens") if isinstance(usage.get("inputTokens"), int) else usage.get("input_tokens")
    out_tok = usage.get("outputTokens") if isinstance(usage.get("outputTokens"), int) else usage.get("output_tokens")
    if not isinstance(in_tok, int) or isinstance(in_tok, bool) or in_tok <= 0:
        return True, raw_est
    real_base = in_tok + (out_tok if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok > 0 else 0)
    prev_trace = usage.get("codexGuidance")
    prev_raw = prev_trace.get("requestEstimatedTokens") if isinstance(prev_trace, dict) else None
    if isinstance(prev_raw, int) and not isinstance(prev_raw, bool) and prev_raw > 0:
        return True, real_base + max(0, raw_est - prev_raw)
    return True, min(raw_est, max(real_base, int(real_base * 1.25) + 2048))


def apply(op, model, request, *, subagent):
    binding = json.loads(op.payload_json or "{}").get("codexGuidance")
    if binding is None:
        return
    if (not isinstance(binding, dict) or type(binding.get("version")) is not int
            or not 0 < binding["version"] < 2**31 or not isinstance(binding.get("hash"), str)
            or not isinstance(binding.get("scene"), str) or binding["scene"] not in SCENES):
        raise AiError("规则绑定不完整", "codex_guidance_unavailable", 409)
    version = binding["version"]
    if Release.objects.filter(blocked_version=version).exists():
        raise AiError("此版本已紧急停用", "codex_guidance_blocked", 409)
    row = Revision.objects.filter(pk=version).first()
    cfg = _config(row)
    if (row.config_hash != binding["hash"] or row.action not in ("activate", "restore")
            or cfg["model"] not in ("*", model.id) or cfg["scene"] not in ("general", binding["scene"])):
        raise AiError("规则绑定不一致", "codex_guidance_unavailable", 409)
    if subagent:
        return {"version": version, "excluded": ["subagent"], "tokens": 0}
    window = options(model)["contextWindowTokens"]
    requested_out = request.get("max_output_tokens")
    effective_out = (
        min(requested_out, model.max_tokens)
        if isinstance(requested_out, int) and not isinstance(requested_out, bool) and requested_out > 0
        else min(model.max_tokens, max(4096, window // 8))
    )
    raw_est = estimate_tokens(request)
    has_prior, calibrated_est = _prior_codex_model_turn(op, raw_est)
    available = window - effective_out - calibrated_est
    budget = min(LIMIT, max(0, available // 10))
    try:
        result = compose(cfg, budget)
    except AiError as exc:
        if exc.code == "codex_guidance_budget" and has_prior:
            return {
                "version": version,
                "hash": row.config_hash,
                "scene": binding["scene"],
                "tokens": 0,
                "budget": budget,
                "included": [],
                "excluded": ["body 超出剩余预算"],
                "skipped": binding.get("skipped", []),
                "requestEstimatedTokens": raw_est,
            }
        raise
    request["instructions"] += result["content"]
    trace = {k: v for k, v in result.items() if k != "content"}
    return dict(trace, version=version, hash=row.config_hash, scene=binding["scene"],
                skipped=binding.get("skipped", []), requestEstimatedTokens=raw_est)


def _head():
    return Revision.objects.order_by("-version").values_list("version", flat=True).first() or 0


def _models():
    from .pi_codex import codex_eligible
    rows = AiModels.objects.filter(
        protocol="openai_compatible", status="enabled", model_type__in=["text", "vision"]
    ).only(
        "id", "name", "model_name", "version", "protocol", "generation_options_json").order_by("id")[:100]
    return [{"id": m.pk, "name": m.name, "model": m.model_name, "version": m.version} for m in rows if codex_eligible(m)]


def read(principal, params):
    current_principal(principal, admin=True)
    fields(params, {"version", "page"})
    try:
        page = integer(int(params.get("page", 1)), "页码", 1, 100000)
        version = integer(int(params.get("version", 0)), "版本", 0)
    except (ValueError, TypeError) as exc:
        raise AiError("无效的版本或页码") from exc
    head = _head()
    if version:
        row = Revision.objects.filter(pk=version).first()
        return {"config": _config(row), "version": version, "action": row.action,
                "blocked": Release.objects.filter(blocked_version=version).exists(), "sha256": row.config_hash}
    history = list(Revision.objects.order_by("-version").values("version", "action", "source_version",
        "created_at", "created_by", "config_hash")[(page-1)*20:page*20+1])
    return {"head": head, "history": history[:20], "hasMore": len(history) > 20, "bindings": _bindings(),
            "starter": STARTER, "models": _models(), "scenes": SCENES}


def preview(principal, payload):
    current_principal(principal, admin=True)
    fields(payload, {"action", "config", "question", "model"}, {"action", "config"})
    cfg = validate(payload["config"])
    if cfg["model"] == "*" and cfg["scene"] != "general":
        raise AiError("领域规则需要指定模型")
    result = compose(cfg, LIMIT)
    model = payload.get("model", cfg["model"])
    if model != "*":
        model = identifier(model, "模型")
    specific = {cfg["model"], model} - {"*"}
    if specific and not specific.issubset({m["id"] for m in _models()}):
        raise AiError("请选择可用的 Responses 模型")
    scene = scene_for(text(payload.get("question", ""), "示例问题", 2000, empty=True))
    bindings = _bindings()
    active, skipped = _resolve(model, scene, principal, bindings)
    slot = _slot(cfg["model"], cfg["scene"])
    selected, after_skipped = _resolve(model, scene, principal, bindings, cfg)
    matches = selected is cfg
    return {**result, "matches": matches, "scene": scene, "current": active.pk if active else None,
            "skipped": skipped, "afterSkipped": after_skipped,
            "fallback": selected.pk if selected and not matches else None,
            "slot": slot, "hash": digest(cfg), "replaces": bindings.get(slot)}


def save(principal, payload):
    current_principal(principal, admin=True)
    action = _enum(payload.get("action"), ("draft", "activate", "restore", "disable", "block"))
    keys = {"action", "requestId", "expectedVersion", "config" if action == "draft" else "version"}
    fields(payload, keys, keys)
    key = digest([principal.email.lower(), identifier(payload["requestId"])])
    expected = integer(payload["expectedVersion"], "版本", 0)
    cfg = validate(payload["config"]) if action == "draft" else None
    source = None if cfg else integer(payload["version"], "源版本")
    if cfg:
        _check_body(cfg["body"])
    request_hash = digest([action, expected, cfg, source])
    with mutation(principal):
        current_principal(principal, admin=True)
        prior = Revision.objects.filter(request_key=key).first()
        if prior:
            if prior.request_hash != request_hash:
                raise AiError("操作编号对应的内容已改变", "conflict", 409)
            return {"version": prior.pk}
        if _head() != expected:
            raise AiError("配置已发生变化，请刷新后再核对草稿", "version_conflict", 409)
        version = expected + 1
        if source:
            row = Revision.objects.filter(pk=source).first()
            cfg = _config(row)
            bindings = _bindings()
            slot = _slot(cfg["model"], cfg["scene"])
            if action in ("activate", "restore"):
                if (action == "activate" and row.action != "draft") or (action == "restore" and row.action not in ("activate", "restore")):
                    raise AiError("请选择对应的草稿或已发布版本")
                if Release.objects.filter(blocked_version=source).exists():
                    raise AiError("紧急停用的版本不能直接恢复")
                compose(cfg, LIMIT)
                if cfg["model"] == "*" and cfg["scene"] != "general":
                    raise AiError("领域规则需要指定模型")
                if cfg["model"] != "*" and not any(m["id"] == cfg["model"] for m in _models()):
                    raise AiError("请选择可用的 Responses 模型")
                bindings[slot] = version
                if len(bindings) > 32:
                    raise AiError("最多同时启用 32 个模型与场景组合")
            else:
                if row.action not in ("activate", "restore") or Release.objects.filter(blocked_version=source).exists():
                    raise AiError("请选择未被阻断的发布版本")
                if bindings.get(slot) == source:
                    del bindings[slot]
                elif action != "block":
                    raise AiError("该版本已不在使用")
            Release.objects.create(version=version, bindings_json=canonical(bindings),
                                   blocked_version=source if action == "block" else None)
        Revision.objects.create(version=version, action=action, source_version=source, config_json=canonical(cfg),
            request_key=key, request_hash=request_hash, config_hash=digest(cfg), created_by=principal.email.lower())
        return {"version": version}
