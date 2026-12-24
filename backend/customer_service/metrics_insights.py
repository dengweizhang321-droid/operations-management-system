from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
import re
from typing import Iterable, Sequence
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from .errors import CustomerServiceApiError
from .models import (
    CustomerServiceAgentGroup,
    CustomerServiceConversation,
    CustomerServiceCustomerExclusion,
    CustomerServiceShopSetting,
)
from .revisions import bump_revision


BEIJING = ZoneInfo("Asia/Shanghai")

DEFAULT_ATTRIBUTION_DAYS = 7
DEFAULT_CONVERSION_DAYS = 7
DEFAULT_SLOW_RESPONSE_SECS = 30
DEFAULT_BUSY_PER_AGENT_THRESHOLD = 6

VALID_GROUP_TYPES = frozenset({"presale", "aftersale", "robot"})
VALID_EXCLUSION_REASONS = frozenset({"test_account", "internal_staff", "spam"})

DEFAULT_WELCOME_PATTERNS: tuple[str, ...] = (
    r"^(?:您好[，,!！\s]*)?欢迎光临",
    r"^欢迎来到",
    r"^亲(?:爱的)?[，,!！\s]*(?:在的|您好|欢迎光临|很高兴为您服务)",
    r"智能(?:客服|助手)为您服务",
    r"请问有什么可以帮(?:您|到您)",
    r"^\[自动回复\]",
    r"^系统自动回复",
)

_ROBOT_NAME_TOKENS = ("机器人", "智能客服", "小蜜", "咚咚助手", "ai助手", "robot", "bot")
_AFTERSALE_TOKENS = ("售后", "维修", "退换", "安装", "投诉")
_CUSTOMER_SENDER_TOKENS = ("顾客", "客户", "买家", "用户", "buyer", "customer")
_MAX_PATTERN_LEN = 120
_MAX_PATTERNS = 30
_MAX_WELCOME_CHECK_CHARS = 300
_MAX_MARKDOWN_CHARS = 3_400
_REGEX_METACHARS = frozenset(r".^$*+?{}[]\|()")
_BACKREF_OR_LOOKAROUND_RE = re.compile(r"\\[1-9]|\(\?(?:=|!|<=|<!|P=)")
_CHAINED_WILDCARD_RE = re.compile(r"(?:\.\*|\.\+){2,}")


def _validate_safe_welcome_pattern(raw_pattern: str) -> str:
    if not isinstance(raw_pattern, str):
        raise CustomerServiceApiError("welcomeStripPatterns 规则必须是字符串")
    cleaned = raw_pattern.strip()
    if len(cleaned) > _MAX_PATTERN_LEN:
        raise CustomerServiceApiError(f"welcomeStripPatterns 每条规则长度不能超过 {_MAX_PATTERN_LEN} 字符")
    if not cleaned:
        return ""
    # Pure literal substring or ^literal prefix -> O(N) string match, zero ReDoS surface
    body = cleaned[1:] if cleaned.startswith("^") else cleaned
    if not any(ch in _REGEX_METACHARS for ch in body):
        return cleaned
    if _BACKREF_OR_LOOKAROUND_RE.search(cleaned) or _CHAINED_WILDCARD_RE.search(cleaned):
        raise CustomerServiceApiError("welcomeStripPatterns 禁止使用回溯引用、环视或连续通配符")

    # Detect nested quantifiers such as (a+)+, (.*a)*, ([a-z]+){2,}, (a|aa)+
    group_stack: list[dict[str, bool]] = []
    quantifier_count = 0
    escaped = False
    in_char_class = False
    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue
        if ch == "[":
            in_char_class = True
            i += 1
            continue
        if ch == "(":
            group_stack.append({"has_quantifier": False, "has_alt": False})
            i += 1
            continue
        if ch == "|" and group_stack:
            group_stack[-1]["has_alt"] = True
            i += 1
            continue
        if ch == ")":
            frame = group_stack.pop() if group_stack else {"has_quantifier": False, "has_alt": False}
            next_ch = cleaned[i + 1] if i + 1 < n else ""
            is_repeated_group = next_ch in {"*", "+", "{", "?"}
            if is_repeated_group and next_ch in {"*", "+", "{"}:
                if frame["has_quantifier"] or frame["has_alt"]:
                    raise CustomerServiceApiError(
                        "welcomeStripPatterns 禁止嵌套量词或重复分支正则（防 ReDoS），请改用子串或前缀匹配"
                    )
            if group_stack and (frame["has_quantifier"] or is_repeated_group):
                group_stack[-1]["has_quantifier"] = True
            i += 1
            continue
        if ch in {"*", "+"} or (ch == "{" and "}" in cleaned[i + 1 : i + 12]):
            quantifier_count += 1
            if quantifier_count > 4:
                raise CustomerServiceApiError("welcomeStripPatterns 单条正则量词数量超过安全上限（最多 4 个）")
            if group_stack:
                group_stack[-1]["has_quantifier"] = True
        i += 1

    try:
        re.compile(cleaned, re.IGNORECASE)
    except re.error as err:
        raise CustomerServiceApiError(f"welcomeStripPatterns 正则语法无效：{err}") from err
    return cleaned


class WelcomePatternMatcher:
    """Safe welcome-script matcher preferring O(N) prefix/substring checks over regex backtracking."""

    __slots__ = ("raw", "_kind", "_literal", "_regex")

    def __init__(self, raw: str, *, kind: str, literal: str = "", regex: re.Pattern[str] | None = None) -> None:
        self.raw = raw
        self._kind = kind
        self._literal = literal
        self._regex = regex

    def search(self, text: str) -> object | None:
        bounded = text[:_MAX_WELCOME_CHECK_CHARS]
        if self._kind == "prefix":
            return True if bounded.casefold().startswith(self._literal) else None
        if self._kind == "substring":
            return True if self._literal in bounded.casefold() else None
        if self._regex is not None:
            return self._regex.search(bounded)
        return None


@dataclass(frozen=True)
class ShopSettingSnapshot:
    shop_name: str
    attribution_days: int = DEFAULT_ATTRIBUTION_DAYS
    conversion_days: int = DEFAULT_CONVERSION_DAYS
    slow_response_secs: int = DEFAULT_SLOW_RESPONSE_SECS
    busy_per_agent_threshold: int = DEFAULT_BUSY_PER_AGENT_THRESHOLD
    welcome_strip_patterns: tuple[str, ...] = ()


def _parse_dt(text: object) -> datetime | None:
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip()[:19]
    try:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _safe_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round2(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _round4(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def setting_payload(row: CustomerServiceShopSetting) -> dict[str, object]:
    return {
        "id": int(row.id),
        "shopName": row.shop_name,
        "attributionDays": int(row.attribution_days),
        "conversionDays": int(row.conversion_days),
        "slowResponseSecs": int(row.slow_response_secs),
        "busyPerAgentThreshold": int(row.busy_per_agent_threshold),
        "welcomeStripPatterns": list(row.welcome_strip_patterns or []),
        "updatedBy": row.updated_by,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    }


def agent_group_payload(row: CustomerServiceAgentGroup) -> dict[str, object]:
    return {
        "id": int(row.id),
        "shopName": row.shop_name,
        "agentName": row.agent_name,
        "groupType": row.group_type,
        "active": bool(row.active),
        "updatedBy": row.updated_by,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    }


def exclusion_payload(row: CustomerServiceCustomerExclusion) -> dict[str, object]:
    return {
        "id": int(row.id),
        "shopName": row.shop_name,
        "customerId": row.customer_id,
        "customerAlias": row.customer_alias,
        "reason": row.reason,
        "note": row.note,
        "createdBy": row.created_by,
        "createdAt": row.created_at.isoformat() if row.created_at else None,
    }


def load_shop_settings(shop_name: str | None = None) -> dict[str, ShopSettingSnapshot]:
    qs = CustomerServiceShopSetting.objects.all()
    if shop_name:
        qs = qs.filter(shop_name=shop_name)
    out: dict[str, ShopSettingSnapshot] = {}
    for row in qs:
        patterns = tuple(
            str(p).strip()
            for p in (row.welcome_strip_patterns or [])
            if isinstance(p, str) and p.strip()
        )
        out[row.shop_name] = ShopSettingSnapshot(
            shop_name=row.shop_name,
            attribution_days=int(row.attribution_days),
            conversion_days=int(row.conversion_days),
            slow_response_secs=int(row.slow_response_secs),
            busy_per_agent_threshold=int(row.busy_per_agent_threshold),
            welcome_strip_patterns=patterns,
        )
    return out


def get_setting_for_shop(
    shop_name: str, settings_map: dict[str, ShopSettingSnapshot] | None = None
) -> ShopSettingSnapshot:
    if settings_map is not None and shop_name in settings_map:
        return settings_map[shop_name]
    if settings_map is None:
        row = CustomerServiceShopSetting.objects.filter(shop_name=shop_name).first()
        if row is not None:
            return ShopSettingSnapshot(
                shop_name=row.shop_name,
                attribution_days=int(row.attribution_days),
                conversion_days=int(row.conversion_days),
                slow_response_secs=int(row.slow_response_secs),
                busy_per_agent_threshold=int(row.busy_per_agent_threshold),
                welcome_strip_patterns=tuple(
                    str(p).strip()
                    for p in (row.welcome_strip_patterns or [])
                    if isinstance(p, str) and p.strip()
                ),
            )
    return ShopSettingSnapshot(shop_name=shop_name)


def list_settings(*, shop_name: str | None = None) -> dict[str, object]:
    qs = CustomerServiceShopSetting.objects.order_by("shop_name")
    if shop_name:
        qs = qs.filter(shop_name=shop_name)
    items = [setting_payload(row) for row in qs]
    return {
        "items": items,
        "defaults": {
            "attributionDays": DEFAULT_ATTRIBUTION_DAYS,
            "conversionDays": DEFAULT_CONVERSION_DAYS,
            "slowResponseSecs": DEFAULT_SLOW_RESPONSE_SECS,
            "busyPerAgentThreshold": DEFAULT_BUSY_PER_AGENT_THRESHOLD,
            "welcomeStripPatterns": list(DEFAULT_WELCOME_PATTERNS),
        },
    }


def upsert_setting(body: dict[str, object], actor_email: str) -> dict[str, object]:
    allowed = {
        "shopName",
        "attributionDays",
        "conversionDays",
        "slowResponseSecs",
        "busyPerAgentThreshold",
        "welcomeStripPatterns",
    }
    if not set(body).issubset(allowed):
        raise CustomerServiceApiError("店铺客服配置包含未知字段")
    shop_name = str(body.get("shopName") or "").strip()
    if not shop_name or len(shop_name) > 100:
        raise CustomerServiceApiError("shopName 不能为空且不能超过 100 字符")

    def _pos_int(key: str, default: int, maximum: int) -> int:
        val = body.get(key, default)
        if isinstance(val, bool) or not isinstance(val, int) or val < 1 or val > maximum:
            raise CustomerServiceApiError(f"{key} 必须是 1 到 {maximum} 的整数")
        return val

    existing = CustomerServiceShopSetting.objects.filter(shop_name=shop_name).first()
    attribution_days = _pos_int(
        "attributionDays",
        int(existing.attribution_days) if existing else DEFAULT_ATTRIBUTION_DAYS,
        90,
    )
    conversion_days = _pos_int(
        "conversionDays",
        int(existing.conversion_days) if existing else DEFAULT_CONVERSION_DAYS,
        90,
    )
    slow_response_secs = _pos_int(
        "slowResponseSecs",
        int(existing.slow_response_secs) if existing else DEFAULT_SLOW_RESPONSE_SECS,
        3600,
    )
    busy_threshold = _pos_int(
        "busyPerAgentThreshold",
        int(existing.busy_per_agent_threshold) if existing else DEFAULT_BUSY_PER_AGENT_THRESHOLD,
        500,
    )
    if "welcomeStripPatterns" in body:
        raw_patterns = body["welcomeStripPatterns"]
        if not isinstance(raw_patterns, list) or len(raw_patterns) > _MAX_PATTERNS:
            raise CustomerServiceApiError(f"welcomeStripPatterns 必须是最多 {_MAX_PATTERNS} 条规则的数组")
        patterns: list[str] = []
        for item in raw_patterns:
            cleaned = _validate_safe_welcome_pattern(item)
            if cleaned and cleaned not in patterns:
                patterns.append(cleaned)
    else:
        patterns = list(existing.welcome_strip_patterns) if existing else []

    with transaction.atomic():
        obj, created = CustomerServiceShopSetting.objects.update_or_create(
            shop_name=shop_name,
            defaults={
                "attribution_days": attribution_days,
                "conversion_days": conversion_days,
                "slow_response_secs": slow_response_secs,
                "busy_per_agent_threshold": busy_threshold,
                "welcome_strip_patterns": patterns,
                "updated_by": actor_email,
            },
        )
        recalculated_count = apply_shop_governance_to_conversations(
            shop_name, force_robot_scope=True
        )
        bump_revision({"op": "cs_setting_upsert", "shopName": shop_name, "recalculated": recalculated_count})
    return {
        "item": setting_payload(obj),
        "created": created,
        "recalculatedConversations": recalculated_count,
    }


def list_agent_groups(*, shop_name: str | None = None, group_type: str | None = None) -> dict[str, object]:
    qs = CustomerServiceAgentGroup.objects.order_by("shop_name", "group_type", "agent_name")
    if shop_name:
        qs = qs.filter(shop_name=shop_name)
    if group_type:
        if group_type not in VALID_GROUP_TYPES:
            raise CustomerServiceApiError("groupType 必须是 presale、aftersale 或 robot")
        qs = qs.filter(group_type=group_type)
    return {"items": [agent_group_payload(row) for row in qs]}


def upsert_agent_group(body: dict[str, object], actor_email: str) -> dict[str, object]:
    allowed = {"shopName", "agentName", "groupType", "active"}
    if not {"shopName", "agentName", "groupType"}.issubset(body) or not set(body).issubset(allowed):
        raise CustomerServiceApiError("客服分组请求字段无效")
    shop_name = str(body["shopName"] or "").strip()
    agent_name = str(body["agentName"] or "").strip()
    group_type = str(body["groupType"] or "").strip()
    active = body.get("active", True)
    if not shop_name or len(shop_name) > 100 or not agent_name or len(agent_name) > 200:
        raise CustomerServiceApiError("shopName 或 agentName 无效")
    if group_type not in VALID_GROUP_TYPES or not isinstance(active, bool):
        raise CustomerServiceApiError("groupType 或 active 无效")
    with transaction.atomic():
        obj, created = CustomerServiceAgentGroup.objects.update_or_create(
            shop_name=shop_name,
            agent_name=agent_name,
            defaults={
                "group_type": group_type,
                "active": active,
                "updated_by": actor_email,
            },
        )
        recalculated_count = apply_shop_governance_to_conversations(
            shop_name, force_robot_scope=True
        )
        bump_revision(
            {
                "op": "cs_agent_group_upsert",
                "shopName": shop_name,
                "agentName": agent_name,
                "recalculated": recalculated_count,
            }
        )
    return {
        "item": agent_group_payload(obj),
        "created": created,
        "recalculatedConversations": recalculated_count,
    }


def delete_agent_group(body: dict[str, object]) -> dict[str, object]:
    allowed = {"id", "shopName", "agentName"}
    if not set(body).issubset(allowed):
        raise CustomerServiceApiError("删除客服分组请求字段无效")
    with transaction.atomic():
        target_shop_name = ""
        if "id" in body:
            row_id = body["id"]
            if isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
                raise CustomerServiceApiError("id 无效")
            existing = CustomerServiceAgentGroup.objects.filter(id=row_id).first()
            if existing is not None:
                target_shop_name = existing.shop_name
            deleted, _ = CustomerServiceAgentGroup.objects.filter(id=row_id).delete()
        else:
            shop_name = str(body.get("shopName") or "").strip()
            agent_name = str(body.get("agentName") or "").strip()
            if not shop_name or not agent_name:
                raise CustomerServiceApiError("必须提供 id 或 shopName + agentName")
            target_shop_name = shop_name
            deleted, _ = CustomerServiceAgentGroup.objects.filter(
                shop_name=shop_name, agent_name=agent_name
            ).delete()
        if not deleted:
            raise CustomerServiceApiError("客服分组规则不存在", code="not_found", status=404)
        recalculated_count = apply_shop_governance_to_conversations(
            target_shop_name, force_robot_scope=True
        )
        bump_revision({"op": "cs_agent_group_delete", "recalculated": recalculated_count})
    return {"deleted": int(deleted), "recalculatedConversations": recalculated_count}


def list_exclusions(*, shop_name: str | None = None, reason: str | None = None) -> dict[str, object]:
    qs = CustomerServiceCustomerExclusion.objects.order_by("shop_name", "-created_at", "id")
    if shop_name:
        qs = qs.filter(shop_name=shop_name)
    if reason:
        if reason not in VALID_EXCLUSION_REASONS:
            raise CustomerServiceApiError("reason 必须是 test_account、internal_staff 或 spam")
        qs = qs.filter(reason=reason)
    return {"items": [exclusion_payload(row) for row in qs]}


def create_exclusion(body: dict[str, object], actor_email: str) -> dict[str, object]:
    allowed = {"shopName", "customerId", "customerAlias", "reason", "note"}
    if not set(body).issubset(allowed):
        raise CustomerServiceApiError("排除账号请求字段无效")
    shop_name = str(body.get("shopName") or "").strip()
    customer_id = str(body.get("customerId") or "").strip()
    customer_alias = str(body.get("customerAlias") or "").strip()
    reason = str(body.get("reason") or "test_account").strip()
    note = str(body.get("note") or "").strip()
    if len(shop_name) > 100 or len(customer_id) > 200 or len(customer_alias) > 200 or len(note) > 500:
        raise CustomerServiceApiError("排除账号字段长度超出限制")
    if not customer_id and not customer_alias:
        raise CustomerServiceApiError("customerId 与 customerAlias 至少填写一项")
    if reason not in VALID_EXCLUSION_REASONS:
        raise CustomerServiceApiError("reason 必须是 test_account、internal_staff 或 spam")
    with transaction.atomic():
        obj = CustomerServiceCustomerExclusion.objects.create(
            shop_name=shop_name,
            customer_id=customer_id,
            customer_alias=customer_alias,
            reason=reason,
            note=note,
            created_by=actor_email,
        )
        bump_revision({"op": "cs_exclusion_create", "id": obj.id})
    return {"item": exclusion_payload(obj)}


def delete_exclusion(body: dict[str, object]) -> dict[str, object]:
    if set(body) != {"id"} or isinstance(body["id"], bool) or not isinstance(body["id"], int) or body["id"] <= 0:
        raise CustomerServiceApiError("排除规则删除需要有效的 id")
    with transaction.atomic():
        deleted, _ = CustomerServiceCustomerExclusion.objects.filter(id=body["id"]).delete()
        if not deleted:
            raise CustomerServiceApiError("排除规则不存在", code="not_found", status=404)
        bump_revision({"op": "cs_exclusion_delete", "id": body["id"]})
    return {"deleted": int(deleted)}


def load_agent_groups(shop_name: str | None = None) -> dict[tuple[str, str], str]:
    qs = CustomerServiceAgentGroup.objects.filter(active=True)
    if shop_name:
        qs = qs.filter(shop_name__in=[shop_name, ""])
    out: dict[tuple[str, str], str] = {}
    for s, agent, gtype in qs.values_list("shop_name", "agent_name", "group_type"):
        out[(s.strip(), agent.strip())] = gtype
    return out


def guess_agent_group(agent_name: str, skill_group: str = "") -> str:
    lower_name = (agent_name or "").strip().lower()
    if any(token in lower_name for token in _ROBOT_NAME_TOKENS):
        return "robot"
    combined = f"{agent_name or ''} {skill_group or ''}"
    if any(token in combined for token in _AFTERSALE_TOKENS):
        return "aftersale"
    return "presale"


def resolve_agent_group(
    shop_name: str,
    agent_name: str,
    skill_group: str = "",
    *,
    group_map: dict[tuple[str, str], str] | None = None,
) -> str:
    clean_agent = (agent_name or "").strip()
    clean_shop = (shop_name or "").strip()
    if group_map is None:
        group_map = load_agent_groups(clean_shop or None)
    if (clean_shop, clean_agent) in group_map:
        return group_map[(clean_shop, clean_agent)]
    if ("", clean_agent) in group_map:
        return group_map[("", clean_agent)]
    return guess_agent_group(clean_agent, skill_group)


def load_exclusions(shop_name: str | None = None) -> list[tuple[str, str, str, str]]:
    qs = CustomerServiceCustomerExclusion.objects.all()
    if shop_name:
        qs = qs.filter(shop_name__in=[shop_name, ""])
    return [
        (s.strip(), cid.strip().casefold(), alias.strip().casefold(), reason)
        for s, cid, alias, reason in qs.values_list("shop_name", "customer_id", "customer_alias", "reason")
    ]


def is_customer_excluded(
    shop_name: str,
    customer_id: str,
    customer_alias: str,
    chat_customer_alias: str = "",
    *,
    rules: Sequence[tuple[str, str, str, str]] | None = None,
) -> bool:
    if rules is None:
        rules = load_exclusions(shop_name)
    if not rules:
        return False
    clean_shop = (shop_name or "").strip()
    cid = (customer_id or "").strip().casefold()
    aliases = {
        a
        for a in ((customer_alias or "").strip().casefold(), (chat_customer_alias or "").strip().casefold())
        if a
    }
    for rule_shop, rule_cid, rule_alias, _reason in rules:
        if rule_shop and rule_shop != clean_shop:
            continue
        if rule_cid and cid and cid == rule_cid:
            return True
        if rule_alias:
            if rule_alias in aliases:
                return True
            if any(rule_alias in alias for alias in aliases) and len(rule_alias) >= 2:
                return True
    return False


def compile_welcome_patterns(
    custom_patterns: Sequence[str] = (),
) -> list[WelcomePatternMatcher]:
    compiled: list[WelcomePatternMatcher] = []
    seen: set[str] = set()
    default_set = frozenset(DEFAULT_WELCOME_PATTERNS)
    for raw in (*DEFAULT_WELCOME_PATTERNS, *custom_patterns):
        if not isinstance(raw, str):
            continue
        pat = raw.strip()
        if not pat or pat in seen:
            continue
        seen.add(pat)
        if pat not in default_set:
            if len(pat) > _MAX_PATTERN_LEN:
                pat = pat[:_MAX_PATTERN_LEN]
            is_prefix = pat.startswith("^")
            literal_body = pat[1:] if is_prefix else pat
            if literal_body and not any(ch in _REGEX_METACHARS for ch in literal_body):
                compiled.append(
                    WelcomePatternMatcher(
                        pat,
                        kind="prefix" if is_prefix else "substring",
                        literal=literal_body.casefold(),
                    )
                )
                continue
            try:
                _validate_safe_welcome_pattern(pat)
                compiled.append(
                    WelcomePatternMatcher(pat, kind="regex", regex=re.compile(pat, re.IGNORECASE))
                )
            except CustomerServiceApiError:
                # Defense-in-depth for any legacy DB pattern: degrade unsafe regex to literal substring
                compiled.append(
                    WelcomePatternMatcher(pat, kind="substring", literal=pat.casefold())
                )
            continue
        compiled.append(
            WelcomePatternMatcher(pat, kind="regex", regex=re.compile(pat, re.IGNORECASE))
        )
    return compiled


def is_welcome_message(content: str, patterns: Sequence[WelcomePatternMatcher | re.Pattern[str]]) -> bool:
    text = (content or "").strip()
    if not text:
        return False
    bounded = text[:_MAX_WELCOME_CHECK_CHARS]
    return any(p.search(bounded) is not None for p in patterns)


def _classify_sender(
    sender: str,
    *,
    shop_name: str,
    customer_id: str,
    customer_alias: str,
    chat_customer_alias: str,
    group_map: dict[tuple[str, str], str],
) -> str:
    clean = (sender or "").strip()
    lower = clean.lower()
    customer_names = {
        v.strip().casefold()
        for v in (customer_id, customer_alias, chat_customer_alias)
        if isinstance(v, str) and v.strip()
    }
    if clean.casefold() in customer_names or any(tok in lower for tok in _CUSTOMER_SENDER_TOKENS):
        return "customer"
    if (shop_name, clean) in group_map:
        return "robot" if group_map[(shop_name, clean)] == "robot" else "agent"
    if ("", clean) in group_map:
        return "robot" if group_map[("", clean)] == "robot" else "agent"
    if any(tok in lower for tok in _ROBOT_NAME_TOKENS):
        return "robot"
    return "agent"


def recalculate_conversation_metrics(
    conversation: CustomerServiceConversation,
    *,
    setting: ShopSettingSnapshot | None = None,
    agent_groups: dict[tuple[str, str], str] | None = None,
    compiled_patterns: Sequence[re.Pattern[str]] | None = None,
) -> dict[str, object]:
    shop_name = (conversation.shop_name or "").strip()
    if setting is None:
        setting = get_setting_for_shop(shop_name)
    if agent_groups is None:
        agent_groups = load_agent_groups(shop_name)
    if compiled_patterns is None:
        compiled_patterns = compile_welcome_patterns(setting.welcome_strip_patterns)

    primary_group = resolve_agent_group(
        shop_name, conversation.agent, conversation.skill_group, group_map=agent_groups
    )
    transfer_group = (
        resolve_agent_group(shop_name, conversation.transferred_agent, group_map=agent_groups)
        if (conversation.transferred_agent or "").strip()
        else None
    )
    effective_group = (
        "aftersale" if (primary_group == "presale" and transfer_group == "aftersale") else primary_group
    )

    messages = conversation.messages if isinstance(conversation.messages, list) else []
    stripped_welcome_count = 0
    customer_msg_count = 0
    substantive_agent_msgs = 0
    substantive_robot_msgs = 0
    orig_agent_msgs = 0
    orig_robot_msgs = 0

    first_customer_dt: datetime | None = None
    first_agent_reply_dt: datetime | None = None
    first_robot_reply_dt: datetime | None = None

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        sender = str(msg.get("sender") or "")
        content = str(msg.get("content") or "")
        sent_dt = _parse_dt(msg.get("sentAt"))
        role = _classify_sender(
            sender,
            shop_name=shop_name,
            customer_id=conversation.customer_id,
            customer_alias=conversation.customer_alias,
            chat_customer_alias=conversation.chat_customer_alias,
            group_map=agent_groups,
        )
        if role == "customer":
            customer_msg_count += 1
            if first_customer_dt is None and sent_dt is not None:
                first_customer_dt = sent_dt
            continue

        if role == "robot":
            orig_robot_msgs += 1
        else:
            orig_agent_msgs += 1

        if is_welcome_message(content, compiled_patterns):
            stripped_welcome_count += 1
            continue

        if role == "robot":
            substantive_robot_msgs += 1
        else:
            substantive_agent_msgs += 1

        if (
            first_customer_dt is not None
            and sent_dt is not None
            and sent_dt >= first_customer_dt
        ):
            if role == "robot":
                if first_robot_reply_dt is None:
                    first_robot_reply_dt = sent_dt
            else:
                if first_agent_reply_dt is None:
                    first_agent_reply_dt = sent_dt

    first_substantive_reply_dt: datetime | None = (
        first_agent_reply_dt if first_agent_reply_dt is not None else first_robot_reply_dt
    )

    # Recalculate true first-response seconds when messages exist.
    if messages:
        if first_customer_dt is not None and first_substantive_reply_dt is not None:
            recalculated_secs: float | None = round(
                (first_substantive_reply_dt - first_customer_dt).total_seconds(), 3
            )
        elif stripped_welcome_count > 0:
            # All replies after customer message were welcome scripts; no true human/substantive reply yet.
            recalculated_secs = None
        else:
            recalculated_secs = _safe_float(conversation.response_seconds)
    else:
        recalculated_secs = _safe_float(conversation.response_seconds)

    # Recalculate robot_scope after stripping welcome scripts.
    if substantive_agent_msgs > 0 and substantive_robot_msgs > 0:
        robot_scope = "contains_robot"
    elif substantive_agent_msgs > 0:
        robot_scope = "exclude_robot"
    elif substantive_robot_msgs > 0:
        robot_scope = "robot_only"
    elif orig_robot_msgs > 0 and orig_agent_msgs == 0:
        robot_scope = "robot_only"
    elif orig_agent_msgs > 0 and orig_robot_msgs > 0:
        robot_scope = "contains_robot"
    elif orig_agent_msgs > 0:
        robot_scope = "exclude_robot"
    else:
        robot_scope = (conversation.robot_scope or "").strip() or (
            "robot_only" if primary_group == "robot" else "exclude_robot"
        )

    is_manual = robot_scope != "robot_only" and primary_group != "robot"
    is_slow = bool(
        is_manual
        and recalculated_secs is not None
        and recalculated_secs > setting.slow_response_secs
    )

    return {
        "firstResponseSeconds": recalculated_secs,
        "robotScope": robot_scope,
        "strippedWelcomeCount": stripped_welcome_count,
        "substantiveAgentMessageCount": substantive_agent_msgs,
        "substantiveRobotMessageCount": substantive_robot_msgs,
        "customerMessageCount": customer_msg_count,
        "agentGroup": primary_group,
        "effectiveGroup": effective_group,
        "isSlowResponse": is_slow,
        "slowThresholdSecs": setting.slow_response_secs,
    }


def apply_shop_governance_to_conversations(
    shop_name: str,
    *,
    batch_id: str | None = None,
    ai_reset_keys: set[str] | None = None,
    force_robot_scope: bool = False,
) -> int:
    """Recalculate true first-response seconds and robot_scope after stripping welcome scripts and persist to DB."""
    clean_shop = (shop_name or "").strip()
    if clean_shop:
        target_shops = [clean_shop]
    else:
        target_shops = list(
            CustomerServiceConversation.objects.exclude(shop_name="")
            .values_list("shop_name", flat=True)
            .distinct()[:100]
        )
    if not target_shops:
        return 0

    now = timezone.now()
    total_updated = 0
    reset_keys = ai_reset_keys or set()

    for s_name in target_shops:
        has_shop_setting = CustomerServiceShopSetting.objects.filter(shop_name=s_name).exists()
        setting = get_setting_for_shop(s_name)
        agent_groups = load_agent_groups(s_name)
        has_shop_groups = bool(agent_groups)
        compiled_patterns = compile_welcome_patterns(setting.welcome_strip_patterns)

        qs = CustomerServiceConversation.objects.filter(shop_name=s_name)
        if batch_id:
            qs = qs.filter(last_import_batch_id=batch_id)

        to_update: list[CustomerServiceConversation] = []
        for conv in qs.order_by("id").iterator(chunk_size=200):
            messages = conv.messages if isinstance(conv.messages, list) else []
            has_messages = bool(messages)
            recalc = recalculate_conversation_metrics(
                conv,
                setting=setting,
                agent_groups=agent_groups,
                compiled_patterns=compiled_patterns,
            )
            new_secs_raw = recalc["firstResponseSeconds"]
            new_resp = (
                Decimal(str(new_secs_raw)).quantize(Decimal("0.001"))
                if new_secs_raw is not None
                else None
            )
            if not has_messages:
                new_resp = conv.response_seconds

            if conv.analysis_source == "manual":
                new_rscope = conv.robot_scope
            elif (
                not force_robot_scope
                and conv.conversation_key in reset_keys
                and not has_shop_setting
                and not has_shop_groups
                and int(recalc["strippedWelcomeCount"] or 0) == 0
                and recalc["robotScope"] not in {"robot_only", "contains_robot"}
            ):
                # Preserve empty robot_scope on AI-reset reimport when no shop governance or robot/welcome strip fired
                new_rscope = ""
            elif not force_robot_scope and not has_messages and not has_shop_groups and not (conv.robot_scope or "").strip():
                new_rscope = ""
            else:
                new_rscope = str(recalc["robotScope"] or "")

            resp_changed = conv.response_seconds != new_resp
            scope_changed = conv.robot_scope != new_rscope
            if resp_changed or scope_changed:
                conv.response_seconds = new_resp
                conv.robot_scope = new_rscope
                conv.version = (conv.version or 0) + 1
                conv.updated_at = now
                to_update.append(conv)
                if len(to_update) >= 200:
                    CustomerServiceConversation.objects.bulk_update(
                        to_update,
                        ["response_seconds", "robot_scope", "version", "updated_at"],
                        batch_size=200,
                    )
                    total_updated += len(to_update)
                    to_update.clear()

        if to_update:
            CustomerServiceConversation.objects.bulk_update(
                to_update,
                ["response_seconds", "robot_scope", "version", "updated_at"],
                batch_size=200,
            )
            total_updated += len(to_update)
            to_update.clear()

    return total_updated


def _default_week_range(shop_name: str | None = None, end_date: date | None = None) -> tuple[date, date]:
    """Resolve real Shanghai last-7-days calendar window (never anchoring to stale historical DB timestamps)."""
    _ = shop_name
    if end_date is not None:
        return end_date - timedelta(days=6), end_date
    today = datetime.now(BEIJING).date()
    end = today - timedelta(days=1)
    return end - timedelta(days=6), end


def build_weekly_slow_and_unconverted_insights(
    *,
    shop_name: str | None = None,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    recalculate: bool = True,
    top_limit: int = 20,
) -> dict[str, object]:
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    if isinstance(end_date, str):
        end_date = date.fromisoformat(end_date)
    if start_date is None and end_date is None:
        start_date, end_date = _default_week_range(shop_name)
    elif start_date is None and end_date is not None:
        start_date = end_date - timedelta(days=6)
    elif start_date is not None and end_date is None:
        end_date = start_date + timedelta(days=6)
    assert start_date is not None and end_date is not None
    if start_date > end_date:
        raise CustomerServiceApiError("startDate 不能晚于 endDate")

    qs = CustomerServiceConversation.objects.filter(
        consulted_at__gte=f"{start_date.isoformat()} 00:00:00",
        consulted_at__lt=f"{(end_date + timedelta(days=1)).isoformat()} 00:00:00",
    )
    if shop_name:
        qs = qs.filter(shop_name=shop_name)

    settings_map = load_shop_settings(shop_name)
    agent_groups = load_agent_groups(shop_name)
    exclusion_rules = load_exclusions(shop_name)
    pattern_cache: dict[str, list[re.Pattern[str]]] = {}

    excluded_count = 0
    kept_records: list[dict[str, object]] = []

    for conv in qs.order_by("consulted_at", "id"):
        if is_customer_excluded(
            conv.shop_name,
            conv.customer_id,
            conv.customer_alias,
            conv.chat_customer_alias,
            rules=exclusion_rules,
        ):
            excluded_count += 1
            continue

        setting = get_setting_for_shop(conv.shop_name, settings_map)
        if conv.shop_name not in pattern_cache:
            pattern_cache[conv.shop_name] = compile_welcome_patterns(setting.welcome_strip_patterns)

        if recalculate:
            recalc = recalculate_conversation_metrics(
                conv,
                setting=setting,
                agent_groups=agent_groups,
                compiled_patterns=pattern_cache[conv.shop_name],
            )
        else:
            primary_group = resolve_agent_group(
                conv.shop_name, conv.agent, conv.skill_group, group_map=agent_groups
            )
            transfer_group = (
                resolve_agent_group(conv.shop_name, conv.transferred_agent, group_map=agent_groups)
                if (conv.transferred_agent or "").strip()
                else None
            )
            eff = "aftersale" if (primary_group == "presale" and transfer_group == "aftersale") else primary_group
            secs = _safe_float(conv.response_seconds)
            rscope = (conv.robot_scope or "").strip() or (
                "robot_only" if primary_group == "robot" else "exclude_robot"
            )
            is_manual = rscope != "robot_only" and primary_group != "robot"
            recalc = {
                "firstResponseSeconds": secs,
                "robotScope": rscope,
                "strippedWelcomeCount": 0,
                "substantiveAgentMessageCount": int(conv.agent_message_count or 0),
                "substantiveRobotMessageCount": 0,
                "customerMessageCount": int(conv.customer_message_count or 0),
                "agentGroup": primary_group,
                "effectiveGroup": eff,
                "isSlowResponse": bool(is_manual and secs is not None and secs > setting.slow_response_secs),
                "slowThresholdSecs": setting.slow_response_secs,
            }

        consulted_dt = _parse_dt(conv.consulted_at)
        kept_records.append(
            {
                "conv": conv,
                "recalc": recalc,
                "setting": setting,
                "consulted_dt": consulted_dt,
            }
        )

    # Summary & byGroup aggregation
    by_group: dict[str, dict[str, object]] = {}
    for gkey in ("presale", "aftersale", "robot", "all"):
        by_group[gkey] = {
            "groupType": gkey,
            "sessions": 0,
            "customers": set(),
            "respSum": 0.0,
            "respCount": 0,
            "slowCount": 0,
            "convertedCount": 0,
            "notConvertedCount": 0,
            "unknownConversionCount": 0,
            "strippedWelcomeTotal": 0,
        }

    # 24h hourly profile
    hourly: dict[int, dict[str, object]] = {
        h: {
            "hour": h,
            "sessions": 0,
            "manualSessions": 0,
            "respSum": 0.0,
            "respCount": 0,
            "slowCount": 0,
            "agentDayPairs": set(),
        }
        for h in range(24)
    }

    slow_conversations: list[dict[str, object]] = []
    agent_stats: dict[tuple[str, str, str], dict[str, object]] = {}
    unconverted_problem_counter: Counter[tuple[str, str, str]] = Counter()
    unconverted_problem_types: Counter[str] = Counter()
    unconverted_service_issues: Counter[str] = Counter()
    unconverted_samples: dict[tuple[str, str, str], list[str]] = defaultdict(list)

    for rec in kept_records:
        conv: CustomerServiceConversation = rec["conv"]
        recalc = rec["recalc"]
        setting: ShopSettingSnapshot = rec["setting"]
        dt: datetime | None = rec["consulted_dt"]

        eff_group = str(recalc["effectiveGroup"])
        rscope = str(recalc["robotScope"])
        secs = recalc["firstResponseSeconds"]
        is_slow = bool(recalc["isSlowResponse"])
        is_manual = rscope != "robot_only" and eff_group != "robot"
        cust_key = (conv.shop_name, conv.customer_id or conv.customer_alias or f"conv:{conv.id}")
        conv_status = (conv.conversion_status or "unknown").strip() or "unknown"

        for bucket_key in (eff_group, "all"):
            b = by_group[bucket_key]
            b["sessions"] += 1
            b["customers"].add(cust_key)
            b["strippedWelcomeTotal"] += int(recalc["strippedWelcomeCount"])
            if secs is not None:
                b["respSum"] += float(secs)
                b["respCount"] += 1
            if is_slow:
                b["slowCount"] += 1
            if conv_status == "converted":
                b["convertedCount"] += 1
            elif conv_status == "not_converted":
                b["notConvertedCount"] += 1
            else:
                b["unknownConversionCount"] += 1

        if dt is not None:
            hb = hourly[dt.hour]
            hb["sessions"] += 1
            if is_manual:
                hb["manualSessions"] += 1
                if secs is not None:
                    hb["respSum"] += float(secs)
                    hb["respCount"] += 1
                if is_slow:
                    hb["slowCount"] += 1
                if (conv.agent or "").strip():
                    hb["agentDayPairs"].add((dt.date().isoformat(), conv.agent.strip()))

        if (conv.agent or "").strip():
            akey = (conv.shop_name, conv.agent.strip(), eff_group)
            ab = agent_stats.setdefault(
                akey,
                {
                    "shopName": conv.shop_name,
                    "agentName": conv.agent.strip(),
                    "groupType": eff_group,
                    "sessions": 0,
                    "respSum": 0.0,
                    "respCount": 0,
                    "slowCount": 0,
                },
            )
            ab["sessions"] += 1
            if secs is not None:
                ab["respSum"] += float(secs)
                ab["respCount"] += 1
            if is_slow:
                ab["slowCount"] += 1

        if is_slow:
            slow_conversations.append(
                {
                    "id": int(conv.id),
                    "shopName": conv.shop_name,
                    "consultedAt": conv.consulted_at,
                    "agent": conv.agent,
                    "groupType": eff_group,
                    "customerAlias": conv.customer_alias or conv.customer_id,
                    "productSku": conv.product_sku,
                    "productName": conv.product_name,
                    "firstResponseSeconds": _round2(float(secs)) if secs is not None else None,
                    "slowThresholdSecs": setting.slow_response_secs,
                    "strippedWelcomeCount": int(recalc["strippedWelcomeCount"]),
                    "robotScope": rscope,
                    "conversionStatus": conv_status,
                }
            )

        if conv_status == "not_converted":
            ptype = (conv.problem_type or "").strip() or "未标注问题"
            sku = (conv.product_sku or "").strip()
            pname = (conv.product_name or "").strip()
            unconverted_problem_counter[(ptype, sku, pname)] += 1
            unconverted_problem_types[ptype] += 1
            if (conv.service_issues or "").strip():
                unconverted_service_issues[conv.service_issues.strip()] += 1
            if (conv.summary_text or "").strip() and len(unconverted_samples[(ptype, sku, pname)]) < 3:
                unconverted_samples[(ptype, sku, pname)].append(conv.summary_text.strip()[:120])

    # Finalize byGroup
    by_group_out: dict[str, dict[str, object]] = {}
    for gkey, b in by_group.items():
        resp_count = int(b["respCount"])
        sessions = int(b["sessions"])
        by_group_out[gkey] = {
            "groupType": gkey,
            "sessions": sessions,
            "uniqueCustomers": len(b["customers"]),
            "avgFirstResponseSeconds": _round2(b["respSum"] / resp_count) if resp_count else None,
            "slowCount": int(b["slowCount"]),
            "slowRate": _round4(b["slowCount"] / resp_count) if resp_count else None,
            "convertedCount": int(b["convertedCount"]),
            "notConvertedCount": int(b["notConvertedCount"]),
            "unknownConversionCount": int(b["unknownConversionCount"]),
            "strippedWelcomeTotal": int(b["strippedWelcomeTotal"]),
        }

    # Finalize 24h profile
    ref_setting = get_setting_for_shop(shop_name or "", settings_map)
    slow_threshold = ref_setting.slow_response_secs
    busy_threshold = ref_setting.busy_per_agent_threshold
    hours_24h: list[dict[str, object]] = []
    for h in range(24):
        hb = hourly[h]
        rc = int(hb["respCount"])
        manual_n = int(hb["manualSessions"])
        agent_days = len(hb["agentDayPairs"])
        avg_secs = _round2(hb["respSum"] / rc) if rc else None
        per_agent = _round2(manual_n / agent_days) if agent_days else None
        hours_24h.append(
            {
                "hour": h,
                "hourLabel": f"{h:02d}:00",
                "sessions": int(hb["sessions"]),
                "manualSessions": manual_n,
                "avgFirstResponseSeconds": avg_secs,
                "slowCount": int(hb["slowCount"]),
                "slowRate": _round4(hb["slowCount"] / rc) if rc else None,
                "activeAgentDays": agent_days,
                "perAgent": per_agent,
                "slow": bool(avg_secs is not None and rc > 0 and avg_secs > slow_threshold),
                "busy": bool(per_agent is not None and per_agent >= busy_threshold),
            }
        )

    slow_peak_hours = sorted(
        [row for row in hours_24h if row["slowCount"] > 0],
        key=lambda r: (-(r["avgFirstResponseSeconds"] or 0.0), -r["slowCount"], r["hour"]),
    )[:5]

    slow_conversations.sort(
        key=lambda item: (-(item["firstResponseSeconds"] or 0.0), item["consultedAt"]),
    )

    slow_agents = []
    for ab in agent_stats.values():
        rc = int(ab["respCount"])
        if rc == 0:
            continue
        slow_agents.append(
            {
                "shopName": ab["shopName"],
                "agentName": ab["agentName"],
                "groupType": ab["groupType"],
                "sessions": int(ab["sessions"]),
                "avgFirstResponseSeconds": _round2(ab["respSum"] / rc),
                "slowCount": int(ab["slowCount"]),
                "slowRate": _round4(ab["slowCount"] / rc),
            }
        )
    slow_agents.sort(key=lambda a: (-(a["slowCount"]), -(a["avgFirstResponseSeconds"] or 0.0), a["agentName"]))

    unconverted_top_problems = []
    for (ptype, sku, pname), count in unconverted_problem_counter.most_common(top_limit):
        unconverted_top_problems.append(
            {
                "problemType": ptype,
                "productSku": sku,
                "productName": pname,
                "count": int(count),
                "sampleSummaries": unconverted_samples[(ptype, sku, pname)],
            }
        )

    unconverted_by_type = [
        {"problemType": ptype, "count": int(cnt)}
        for ptype, cnt in unconverted_problem_types.most_common(top_limit)
    ]
    unconverted_issues = [
        {"serviceIssue": issue, "count": int(cnt)}
        for issue, cnt in unconverted_service_issues.most_common(top_limit)
    ]

    no_new_conversations = (len(kept_records) == 0 and excluded_count == 0)
    title = "《24h 慢响应与未转化高频问题榜》"
    markdown = _format_weekly_insights_markdown(
        title=title,
        shop_name=shop_name,
        start_date=start_date,
        end_date=end_date,
        excluded_count=excluded_count,
        no_new_conversations=no_new_conversations,
        summary=by_group_out["all"],
        slow_peak_hours=slow_peak_hours,
        slow_agents=slow_agents[:10],
        unconverted_by_type=unconverted_by_type[:10],
        unconverted_top_problems=unconverted_top_problems[:10],
    )

    return {
        "title": title,
        "shopName": shop_name or "全部店铺",
        "weekStart": start_date.isoformat(),
        "weekEnd": end_date.isoformat(),
        "recalculated": recalculate,
        "noNewConversations": no_new_conversations,
        "excludedCount": excluded_count,
        "summary": by_group_out["all"],
        "byGroup": by_group_out,
        "slowHours24h": hours_24h,
        "slowPeakHours": slow_peak_hours,
        "slowTopAgents": slow_agents[:top_limit],
        "slowTopConversations": slow_conversations[:top_limit],
        "unconvertedByProblemType": unconverted_by_type,
        "unconvertedServiceIssues": unconverted_issues,
        "unconvertedTopProblems": unconverted_top_problems,
        "markdown": markdown,
    }


def _format_weekly_insights_markdown(
    *,
    title: str,
    shop_name: str | None,
    start_date: date,
    end_date: date,
    excluded_count: int,
    no_new_conversations: bool = False,
    summary: dict[str, object],
    slow_peak_hours: list[dict[str, object]],
    slow_agents: list[dict[str, object]],
    unconverted_by_type: list[dict[str, object]],
    unconverted_top_problems: list[dict[str, object]],
) -> str:
    scope_label = shop_name or "全部店铺"
    if no_new_conversations:
        return "\n".join(
            [
                f"### {title}",
                f"- 范围：{scope_label} | 周期：{start_date.isoformat()} ~ {end_date.isoformat()}",
                "- 近 7 天无新导入客服会话，暂不播报历史旧数据；请核查客服会话采集与导入链路。",
            ]
        )
    avg_resp = summary.get("avgFirstResponseSeconds")
    avg_txt = f"{avg_resp:.1f}s" if avg_resp is not None else "—"
    slow_rate = summary.get("slowRate")
    slow_rate_txt = f"{slow_rate * 100:.1f}%" if slow_rate is not None else "—"
    lines = [
        f"### {title}",
        f"- 范围：{scope_label} | 周期：{start_date.isoformat()} ~ {end_date.isoformat()}",
        (
            f"- 有效会话：{summary.get('sessions', 0)} 通（已剔除测试/内部账号 {excluded_count} 通）"
            f" | 剔除欢迎语：{summary.get('strippedWelcomeTotal', 0)} 条"
        ),
        (
            f"- 真实首响均值：{avg_txt} | 慢响应：{summary.get('slowCount', 0)} 通（{slow_rate_txt}）"
            f" | 未转化：{summary.get('notConvertedCount', 0)} 通"
        ),
        "",
        "**一、24h 慢响应高峰时段（Top 5）**",
    ]
    if slow_peak_hours:
        for item in slow_peak_hours:
            busy_tag = " [高负载]" if item.get("busy") else ""
            lines.append(
                f"- {item['hourLabel']}：均值 {item['avgFirstResponseSeconds']}s，"
                f"慢响应 {item['slowCount']}/{item['manualSessions']} 通{busy_tag}"
            )
    else:
        lines.append("- 本周暂无超过阈值的慢响应高峰时段")

    if slow_agents:
        lines.extend(["", "**二、慢响应客服排行（Top 5）**"])
        for a in slow_agents[:5]:
            lines.append(
                f"- {a['agentName']}（{a['shopName']} / {a['groupType']}）："
                f"均值 {a['avgFirstResponseSeconds']}s，慢响应 {a['slowCount']} 通"
            )

    lines.extend(["", "**三、未转化高频问题榜**"])
    if unconverted_by_type:
        for row in unconverted_by_type[:5]:
            lines.append(f"- {row['problemType']}：{row['count']} 通")
    if unconverted_top_problems:
        lines.append("- 高频 SKU/问题明细：")
        for row in unconverted_top_problems[:5]:
            sku_txt = row["productName"] or row["productSku"] or "未关联商品"
            lines.append(f"  - [{row['problemType']}] {sku_txt}：{row['count']} 通")
    if not unconverted_by_type and not unconverted_top_problems:
        lines.append("- 本周暂无未转化会话记录")

    text = "\n".join(lines)
    if len(text) > _MAX_MARKDOWN_CHARS:
        text = text[: _MAX_MARKDOWN_CHARS - 12] + "\n…（已截断）"
    return text


def generate_weekly_cs_insights(
    shop_name: str | None = None,
    *,
    end_date: date | str | None = None,
    recalculate: bool = True,
    top_limit: int = 20,
) -> dict[str, object]:
    """Deterministic callable entrypoint for M9 dingtalk_schedules (`cs_weekly_insights`)."""
    return build_weekly_slow_and_unconverted_insights(
        shop_name=shop_name,
        end_date=end_date,
        recalculate=recalculate,
        top_limit=top_limit,
    )
