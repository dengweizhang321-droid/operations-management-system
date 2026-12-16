"""Admin-editable web-search provider config for the Pi agent's web_search tool.

Stored in the one-row ai_web_search_settings singleton (production writer has
SELECT/INSERT/UPDATE; reader has no grant at all, like
ai_customer_service_auto_analysis_settings -- see database_contract.py).
pi_network.search_config()/_search_credentials() read this table first and
fall back to the TERUISI_WEB_SEARCH_* environment variables only when no row
exists or the stored provider is "" (the only config surface before this
table existed). The key is accepted on write and never returned -- only its
4-char suffix is -- matching configuration.save_model's existing pattern for
model API keys.
"""
from django.utils import timezone

from . import models as m
from .policy import AiError, choice, current_principal, fields, identifier, mutation, text
from .secrets import encrypt

PROVIDERS = ("", "bocha", "tavily", "model")
EXTERNAL_PROVIDERS = ("bocha", "tavily")


def _snapshot():
    row = m.AiWebSearchSettings.objects.filter(pk=1).first()
    if not row:
        return {"provider": "", "modelId": "", "baseUrl": "", "apiKeySuffix": "",
            "version": 0, "updatedBy": "", "updatedAt": None}
    return {"provider": row.provider, "modelId": row.model_id, "baseUrl": row.base_url,
        "apiKeySuffix": row.api_key_suffix, "version": row.version,
        "updatedBy": row.updated_by, "updatedAt": row.updated_at.isoformat()}


def read(principal):
    current_principal(principal, admin=True)
    return {"config": _snapshot()}


def stored_config():
    """Read-only, called by pi_network at the moment of an actual outbound call
    or config() probe -- never admin-gated. Returns the raw row fields (not the
    admin-facing snapshot) so the caller can decrypt the key itself; an absent
    row or a blank provider both mean "no DB config", the same way
    pi_network.search_config() treats a missing environment variable.
    """
    row = m.AiWebSearchSettings.objects.filter(pk=1).first()
    if not row or not row.provider:
        return None
    return row


def save(body, principal):
    current_principal(principal, admin=True)
    fields(body, {"provider", "modelId", "baseUrl", "apiKey", "expectedVersion"},
           {"provider", "expectedVersion"})
    if type(body["expectedVersion"]) is not int:
        raise AiError("版本无效")
    provider = choice(body["provider"], list(PROVIDERS), "搜索服务提供方")
    key = text(body.get("apiKey", ""), "API Key", 2000, empty=True)
    with mutation(principal):
        row = m.AiWebSearchSettings.objects.select_for_update().filter(pk=1).first()
        existing = row is not None
        if not existing:
            if body["expectedVersion"] != 0:
                raise AiError("配置已被修改，请重新加载后保存", "version_conflict", 409)
            row = m.AiWebSearchSettings(id=1, version=0)
        elif row.version != body["expectedVersion"]:
            raise AiError("配置已被修改，请重新加载后保存", "version_conflict", 409)
        model_id, base_url = "", ""
        if provider == "model":
            if "baseUrl" in body or key:
                raise AiError("使用模型搜索时不能提供 API 地址或 API Key")
            model_id = identifier(body.get("modelId", ""), "modelId")
            from . import configuration, pi_codex
            candidate = configuration.resolve_probe_model(model_id)
            if candidate.status != "enabled" or candidate.model_type not in {"text", "vision"} or not pi_codex.codex_eligible(candidate):
                raise AiError("搜索模型必须是已启用的 Responses 模式对话模型")
        elif provider in EXTERNAL_PROVIDERS:
            if "modelId" in body:
                raise AiError("使用第三方搜索服务时不能指定模型")
            base_url = text(body.get("baseUrl", row.base_url if existing else ""), "API 地址", 1000, empty=True)
            from .configuration import endpoint, origin
            from .pi_network import _PROVIDER_DEFAULT_BASE_URL
            if base_url:
                base_url = endpoint(base_url)
                origin_changed = existing and row.base_url and origin(row.base_url) != origin(base_url)
            else:
                # Validate the effective built-in default endpoint at save time so
                # admins get an immediate allowlist error instead of saving an
                # unusable "configured" provider that fails at dispatch time.
                endpoint(_PROVIDER_DEFAULT_BASE_URL[provider])
                origin_changed = False
            if not key:
                if not existing:
                    raise AiError("新配置的第三方搜索服务必须提供 API Key")
                if not row.api_key_encrypted:
                    raise AiError("该搜索服务尚无已保存的 API Key，必须提供")
                if row.provider != provider or origin_changed:
                    raise AiError("更换搜索服务提供方或地址必须提供新 API Key")
        else:
            if "modelId" in body or "baseUrl" in body or key:
                raise AiError("关闭联网搜索时不能提供模型、API 地址或 API Key")
        row.provider, row.model_id, row.base_url = provider, model_id, base_url
        if provider in EXTERNAL_PROVIDERS and key:
            row.api_key_encrypted, row.api_key_suffix = encrypt(key), key[-4:]
        elif provider not in EXTERNAL_PROVIDERS:
            row.api_key_encrypted, row.api_key_suffix = "", ""
        row.version += 1
        row.updated_by, row.updated_at = principal.email, timezone.now()
        row.save()
    return {"config": _snapshot()}
