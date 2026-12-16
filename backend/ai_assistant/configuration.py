from __future__ import annotations
import ipaddress
import os
from urllib.parse import urlsplit, urlunsplit
from django.conf import settings
from django.db.models import F, JSONField, CharField
from django.db.models.functions import Cast
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone
from . import models as m
from .policy import (
    AiError,
    boolean,
    cas,
    choice,
    current_principal,
    fields,
    identifier,
    integer,
    record,
    text,
    uid,
)
from .secrets import encrypt
from . import model_capabilities as capabilities


def origin(value):
    url = urlsplit(value)
    return url.scheme + "://" + url.netloc.lower()


def endpoint(value):
    raw = text(value, "API 地址", 1000)
    try:
        url = urlsplit(raw)
        host = (url.hostname or "").lower()
        _port = url.port
    except ValueError as error:
        raise AiError("API 地址无效") from error
    if (
        url.username
        or url.password
        or url.query
        or url.fragment
        or not host
        or "%" in host
        or "\\" in raw
    ):
        raise AiError("API 地址不能包含凭证、查询、片段或歧义主机")
    local = host in {"localhost", "127.0.0.1", "::1"}
    local_allowed = (
        settings.DJANGO_ENVIRONMENT == "development"
        and os.getenv("AI_ALLOW_LOCAL_MODEL_ENDPOINTS") == "true"
    )
    if url.scheme != "https" and not (url.scheme == "http" and local and local_allowed):
        raise AiError("模型地址必须使用 HTTPS")
    try:
        address = ipaddress.ip_address(host)
        if not address.is_global and not (local and local_allowed):
            raise AiError("禁止私网模型地址")
    except ValueError:
        pass
    if (
        host.endswith((".local", ".localhost", ".internal")) or "." not in host
    ) and not (local and local_allowed):
        raise AiError("模型主机无效")
    allowed = {"https://api.openai.com", "https://opencode.ai"} | {
        v.strip()
        for v in os.getenv("AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST", "").split(",")
        if v.strip()
    }
    if not (local and local_allowed) and origin(raw) not in allowed:
        raise AiError("模型来源未进入精确 origin 白名单，请由管理员在 AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST 中配置该 HTTPS 来源")
    path = url.path.rstrip("/")
    # OpenCode Go's subscription root is not itself the API base path.
    if origin(raw) == "https://opencode.ai" and path == "/zen/go":
        path += "/v1"
    return urlunsplit((url.scheme, url.netloc, path, "", ""))


# List ORM queries must not fetch model credential ciphertext.  The admin
# settings and internal model-list now run on the writer process, but still
# use only their exact response fields; reader-side chat list is smaller.
MODEL_AVAILABLE_COLUMNS = ("id", "name", "protocol", "model_type",
    "model_name", "is_default_text_model")
MODEL_ADMIN_COLUMNS = ("id", "version", "name", "protocol", "model_type",
    "model_name", "base_url", "api_key_suffix", "is_default_text_model",
    "status", "timeout_ms", "max_tokens", "reasoning_mode",
    "temperature_milli", "max_tool_rounds", "max_total_tool_calls",
    "last_test_result", "last_tested_at", "created_at", "updated_at",
    "generation_options_json")
MODEL_RUNTIME_READER_COLUMNS = tuple(column for column in MODEL_ADMIN_COLUMNS
    if column not in {"api_key_suffix", "last_test_result"})
IMAGE_PROFILE_ADMIN_COLUMNS = ("id", "name", "protocol", "model_name", "base_url", "api_key_suffix",
    "status", "version", "timeout_ms", "last_success_result", "last_success_at", "created_at", "updated_at")


def model_record(row, *, available=False):
    if available:
        result = record(row, "id name protocol model_type model_name")
        result["isDefault"] = bool(row.is_default_text_model)
        return result
    result = record(
        row,
        "id version name protocol model_type model_name base_url api_key_suffix is_default_text_model status timeout_ms max_tokens reasoning_mode temperature_milli max_tool_rounds max_total_tool_calls last_test_result last_tested_at created_at updated_at",
        bool_fields={"is_default_text_model"},
    )
    result["generationOptions"] = capabilities.options(row)
    from . import capability_probes
    result["capabilityProbe"] = capability_probes.record(row)
    if capability_probes.stored(row):
        result["lastTestResult"] = capability_probes.summary(row)
    thinking_levels = capability_probes.thinking_levels_record(row)
    if thinking_levels is not None:
        result["thinkingLevelsProbe"] = thinking_levels
    from .pi_native import thinking_levels_for_model
    result["supportedThinkingLevels"] = thinking_levels_for_model(row)
    return result


def resolve_model(model_id=None):
    query = m.AiModels.objects.filter(
        status="enabled", model_type__in=["text", "vision"]
    )
    if settings.DJANGO_PROCESS_ROLE == "ai_reader":
        # Report verification needs model options but never credential bytes.
        # Provider calls remain on ai_writer with the complete model row.
        query = query.only(*MODEL_RUNTIME_READER_COLUMNS)
    row = (
        query.filter(id=identifier(model_id)).first()
        if model_id
        else query.order_by("-is_default_text_model", "created_at", "id").first()
    )
    if not row:
        raise AiError("尚未配置可用的对话模型", "not_found", 404)
    endpoint(row.base_url)
    return row


def resolve_probe_model(model_id):
    """Admin capability probes may target a disabled model.

    A newly added configuration is often kept disabled until it has been
    tested, so the probe cannot require status="enabled" the way runtime
    model resolution (resolve_model) does. Only the admin probe path uses
    this; Chat, Pi and scheduled work keep the enabled-only resolver.
    """
    row = m.AiModels.objects.filter(
        id=identifier(model_id), model_type__in=["text", "vision"]
    ).first()
    if not row:
        raise AiError("模型配置不存在", "not_found", 404)
    endpoint(row.base_url)
    return row


def model_has_active_execution(model_ids):
    from datetime import timedelta
    from .model_capabilities import ACTIVE_CHAT_LEASE_SECONDS
    from .pi_models import PiOperation

    cutoff = timezone.now() - timedelta(seconds=ACTIVE_CHAT_LEASE_SECONDS)
    return (
        m.AiAgentJobs.objects.filter(model_id__in=model_ids,
            status__in=["queued", "running", "paused"]).exists()
        or m.AiWorkflowRuns.objects.filter(model_id__in=model_ids,
            status__in=["queued", "running", "paused", "waiting_review"]).exists()
        or m.AiChatRequestReceipts.objects.filter(model_id__in=model_ids,
            status__in=["processing", "dispatched"], cancel_requested=False,
            updated_at__gte=cutoff).exists()
        or PiOperation.objects.filter(model_id__in=model_ids,
            status__in=["queued", "claiming", "running"]).exists()
        or m.AiDingTalkScheduleRun.objects.filter(status__in=["queued", "running", "ready", "sending"])
            .annotate(_active_model_id=Cast(KeyTextTransform("id", Cast("model_snapshot_json", JSONField())), CharField()))
            .filter(_active_model_id__in=model_ids).exists()
    )


def clear_other_defaults(model_id):
    # Configuration writes hold the AI domain mutation lock, serializing
    # default selection for both text and vision models. The existing partial
    # unique index additionally protects text defaults.
    others = m.AiModels.objects.filter(is_default_text_model=1).exclude(id=model_id)
    if model_has_active_execution(others.values_list("id", flat=True)):
        raise AiError("当前默认模型仍有活动任务，请等待或取消后再切换", "conflict", 409)
    others.update(is_default_text_model=0, version=F("version") + 1,
                  updated_at=timezone.now())


def set_default_model(body, principal):
    current_principal(principal, write=True, admin=True)
    fields(body, {"action", "id", "expectedVersion"}, {"action", "id", "expectedVersion"})
    row = m.AiModels.objects.filter(id=identifier(body["id"])).first()
    if not row:
        raise AiError("配置不存在", "not_found", 404)
    cas(row, body["expectedVersion"])
    if row.status != "enabled" or row.model_type not in {"text", "vision"}:
        raise AiError("默认对话模型必须启用且支持文本或视觉对话")
    if not row.is_default_text_model:
        if model_has_active_execution([row.id]):
            raise AiError("模型仍有活动任务，请等待或取消后再切换", "conflict", 409)
        clear_other_defaults(row.id)
        row.is_default_text_model = 1
        row.version += 1
        row.updated_at = timezone.now()
        row.save(update_fields=["is_default_text_model", "version", "updated_at"])
    return model_record(row)


def save_model(body, principal, *, image=False):
    current_principal(principal, write=True, admin=True)
    allowed = {
        "id",
        "expectedVersion",
        "name",
        "modelName",
        "baseUrl",
        "apiKey",
        "status",
        "timeoutMs",
    }
    if not image:
        allowed |= {
            "protocol",
            "modelType",
            "isDefaultTextModel",
            "maxTokens",
            "reasoningMode",
            "temperatureMilli",
            "maxToolRounds",
            "maxTotalToolCalls",
            "generationOptions",
        }
    fields(body, allowed, {"name", "modelName"})
    cls = m.AiSpaceModelProfiles if image else m.AiModels
    row = (
        cls.objects.filter(id=identifier(body["id"])).first() if "id" in body else None
    )
    if "id" in body and not row:
        raise AiError("配置不存在", "not_found", 404)
    before = profile_record(row) if row and image else None
    if row:
        cas(row, body.get("expectedVersion"))
        active = (
            m.AiSpaceJobs.objects.filter(
                model_profile_id=row.id, status__in=["queued", "running"]
            ).exists()
            if image
            else model_has_active_execution([row.id])
        )
        if active:
            raise AiError("模型仍有活动任务，请等待或取消后再修改", "conflict", 409)
    url = endpoint(body.get("baseUrl", row.base_url if row else ""))
    protocol = (
        "openai_images"
        if image
        else choice(body.get("protocol"), ["openai_compatible", "anthropic"], "协议")
    )
    key = text(body.get("apiKey", ""), "API Key", 2000, empty=True)
    if (
        row
        and not key
        and (origin(row.base_url) != origin(url) or row.protocol != protocol)
    ):
        raise AiError("更换服务 origin 或协议必须提供新 API Key")
    if not row and not key:
        raise AiError("新模型必须提供 API Key")
    values = {
        "name": text(body["name"], "名称", 100),
        "model_name": text(body["modelName"], "模型标识", 120),
        "base_url": url,
        "protocol": protocol,
        "status": choice(
            body.get("status", "enabled"), ["enabled", "disabled"], "状态"
        ),
        "timeout_ms": integer(
            body.get("timeoutMs", row.timeout_ms if row else 90000 if image else 60000), "timeoutMs", 3000 if image else 1, 120000 if image else capabilities.MAX_CONFIG_INTEGER
        ),
        "updated_at": timezone.now(),
        "version": row.version + 1 if row else 1,
    }
    if key:
        values.update(api_key_encrypted=encrypt(key), api_key_suffix=key[-4:])
    if not image:
        values.update(
            model_type=choice(
                body.get("modelType"),
                ["text", "vision", "embedding", "rerank"],
                "能力类型",
            ),
            is_default_text_model=boolean(
                body.get("isDefaultTextModel", False), "isDefaultTextModel"
            ),
            max_tokens=integer(body.get("maxTokens", row.max_tokens if row else 65536), "maxTokens"),
            reasoning_mode=choice(
                body.get("reasoningMode", "auto"), ["auto", "disabled"], "推理模式"
            ),
            temperature_milli=integer(
                body.get("temperatureMilli", 200), "temperatureMilli", 0
            ),
            max_tool_rounds=integer(
                body.get("maxToolRounds", 6), "maxToolRounds"
            ),
            max_total_tool_calls=integer(
                body.get("maxTotalToolCalls", 12), "maxTotalToolCalls"
            ),
        )
        from .policy import canonical
        values["generation_options_json"] = canonical(capabilities.validate(
            body.get("generationOptions", capabilities.options(row) if row else {}),
            protocol=protocol, max_tokens=values["max_tokens"], reasoning_mode=values["reasoning_mode"]))
        if values["is_default_text_model"]:
            if values["status"] != "enabled" or values["model_type"] not in {"text", "vision"}:
                raise AiError("默认对话模型必须启用且支持文本或视觉对话")
            clear_other_defaults(row.id if row else "")
    if row:
        for k, v in values.items():
            setattr(row, k, v)
        row.save()
    else:
        row = cls.objects.create(
            id=uid("ai-space-profile" if image else "ai-model"), **values
        )
    after = profile_record(row) if image else model_record(row)
    if image:
        from .space import admin_audit

        admin_audit(principal, "upsert_profile", "model_profile", row.id, before, after)
    return after


def profile_record(row):
    from .space import image_admissions

    result = record(row, " ".join(IMAGE_PROFILE_ADMIN_COLUMNS))
    result["lastSuccessResult"] = "真实图片生成成功" if row.last_success_at else None
    result["imageAdmissions"] = image_admissions(row)
    return result


def delete_model(params, principal, *, image=False):
    current_principal(principal, write=True, admin=True)
    fields(params, {"id", "expectedVersion"}, {"id", "expectedVersion"})
    cls = m.AiSpaceModelProfiles if image else m.AiModels
    row = cls.objects.filter(id=identifier(params["id"])).first()
    if not row:
        return {"ok": True, "deleted": False}
    version = params["expectedVersion"]
    if isinstance(version, str) and version.isdigit():
        version = int(version)
    cas(row, version)
    # Historical model identities are not credential foreign keys. Keep the
    # conversations and immutable ledgers when removing a finished model.
    if image:
        used = (
            m.AiSpaceJobs.objects.filter(model_profile_id=row.id).exists()
            or m.AiSpaceTemplates.objects.filter(model_profile_id=row.id).exists()
        )
    else:
        if m.AiDingTalkSchedule.objects.filter(model_id=row.id).exists():
            raise AiError("模型仍被定时任务引用，请先修改任务的模型绑定后再删除", "conflict", 409)
        used = model_has_active_execution([row.id])
    if used:
        raise AiError("配置仍被历史或活动记录引用，可将其停用" if image else
                      "模型仍有活动任务，请等待或取消后再删除", "conflict", 409)
    if image:
        from .space import admin_audit

        admin_audit(
            principal,
            "delete_profile",
            "model_profile",
            row.id,
            profile_record(row),
            None,
        )
    row.delete()
    return {"ok": True, "deleted": True}
