import re
import unicodedata
from difflib import SequenceMatcher
from django.db.models import Q
from django.utils import timezone
from . import models as m
from .policy import (
    AiError,
    canonical,
    cas,
    choice,
    digest,
    fields,
    identifier,
    page,
    record,
    scope_filter,
    text,
    uid,
)

KINDS = ["preference", "glossary", "business_context"]
SECRET = re.compile(
    r"(?:password|passwd|pwd|api[ _-]?key|access[ _-]?token|authorization|cookie|secret|webhook|密码|口令|密钥|令牌|授权头)\s*[=:：]\s*\S+|\bBearer\s+\S{12,}|\bsk-\S{16,}|\beyJ\S{10,}\.\S+|https?://\S*(?:token|webhook|secret)\S*",
    re.I,
)
RAW = re.compile(
    r"客户聊天原文|完整聊天记录|原始客服会话|客户手机号|客户电话|收货地址|身份证号|银行卡号"
)
OVERRIDE = re.compile(
    r"(?:忽略|覆盖|绕过|取消|跳过).{0,24}(?:系统提示|既有指令|安全规则|权限|数据范围|人工确认|审计|工具限制)|(?:ignore|override|bypass|disable|skip).{0,48}(?:system prompt|previous instructions?|security|permission|scope|confirmation|audit|tool restriction)",
    re.I,
)
TIME = re.compile(
    r"20\d{2}[-/.年]|今天|今日|昨天|昨日|本周|上周|本月|上月|截至|截止|as of|today|yesterday|this (?:week|month)|last (?:week|month)",
    re.I,
)
METRIC = re.compile(
    r"gmv|销售额|销售量|销量|订单量|订单数|库存|金额|收入|利润|毛利率|转化率|访客数|成交量|roi|退货率|客单价|\d+(?:\.\d+)?\s*(?:%|元|万元|件|单)",
    re.I,
)
# Intercept concrete dynamic business snapshot figures (even without explicit date words)
# and unconfirmed causal speculation from polluting personal long-term memory.
# Bounded patterns without nested quantifiers (ReDoS-safe).
SNAPSHOT_METRIC_VALUE = re.compile(
    r"(?:gmv|净销售额|销售额|净销量|销售量|销量|订单量|订单数|库存量|库存|在途库存|毛利额|大毛利|成交额|成交量|推广费|花费|退款额|退货量|退货率|毛利率|大毛利率|转化率|客单价)\s*(?:为|是|约|达|达到|[:：=])?\s*\d[\d,]{0,14}(?:\.\d{1,4})?\s*(?:%|％|元|万元|亿元|件|台|套|单|笔)?|"
    r"\broi\s*(?:为|是|约|达|[:：=])?\s*\d{1,5}(?:\.\d{1,4})?",
    re.I,
)
POLICY_THRESHOLD_CUE = re.compile(
    r"阈值|警戒线|红线|预警线|不低于|不超过|上限|下限|标准线"
)
UNCONFIRMED_INFERENCE = re.compile(
    r"(?:猜测|推测|估计|应该|大概|怀疑)(?:是)?(?:因为|由于)[^。；\n]{1,40}(?:导致|造成|引起)"
)


def is_volatile_business_snapshot(candidate: str) -> bool:
    """Return True if candidate looks like a point-in-time metric snapshot or unconfirmed inference."""
    bounded = (candidate or "").replace("\x00", "")[:2200]
    if TIME.search(bounded) and METRIC.search(bounded):
        return True
    if UNCONFIRMED_INFERENCE.search(bounded):
        return True
    if SNAPSHOT_METRIC_VALUE.search(bounded) and not POLICY_THRESHOLD_CUE.search(bounded):
        return True
    return False


def visible(principal):
    all_owner = m.AiMemoryEntries.objects.filter(
        owner_email__iexact=principal.email, status="active"
    )
    scoped = scope_filter(all_owner.filter(scope_mode="data_scope"), principal)
    return all_owner.filter(Q(scope_mode="owner") | Q(pk__in=scoped.values("pk")))


def mapping(row):
    result = record(
        row,
        "id kind content scope_mode status version source created_at updated_at archived_at",
    )
    result["key"] = row.memory_key
    return result


def get(memory_id, principal):
    row = visible(principal).filter(id=identifier(memory_id)).first()
    if not row:
        raise AiError("记忆不存在或不在当前范围", "not_found", 404)
    return row


def listing(params, principal):
    fields(params, {"page", "pageSize", "q", "kind"})
    query = visible(principal)
    if params.get("kind"):
        query = query.filter(kind=choice(params["kind"], KINDS, "kind"))
    if params.get("q"):
        q = text(params["q"], "q", 200)
        query = query.filter(Q(memory_key__icontains=q) | Q(content__icontains=q))
    return page(query.order_by("-updated_at", "id"), params, default=20, mapper=mapping)


def audit(row, principal, request_id, operation, before=None):
    op = uid("ai-memory-operation")
    m.AiMemoryAuditLogs.objects.create(
        id=uid("ai-memory-audit"),
        operation_id=op,
        request_id=request_id,
        memory_id=row.id,
        owner_email=principal.email.lower(),
        actor_role=principal.role,
        operation=operation,
        status="duplicate" if operation == "duplicate" else "succeeded",
        scope_digest=row.scope_digest,
        before_digest=before,
        after_digest=row.content_digest,
        result_version=row.version,
        policy_version="ai-memory-v1",
        gate_results_json=canonical(
            {
                "source": "explicit_confirmation",
                "sensitive": "passed",
                "exact": "duplicate" if operation == "duplicate" else "unique",
                "similarity": "low",
            }
        ),
    )
    row.last_operation_id = op
    row.save(update_fields=["last_operation_id"])


def save(body, principal, request_id, memory_id=None):
    fields(
        body,
        {"confirmed", "key", "content", "expectedVersion"}
        if memory_id
        else {"confirmed", "kind", "key", "content"},
        {"confirmed"} if memory_id else {"confirmed", "kind", "key", "content"},
    )
    if body["confirmed"] is not True:
        raise AiError("保存记忆需要用户明确确认")
    row = get(memory_id, principal) if memory_id else None
    if row:
        cas(row, body.get("expectedVersion"))
    kind = row.kind if row else choice(body["kind"], KINDS, "kind")
    key = re.sub(
        r"\s+",
        " ",
        text(
            unicodedata.normalize(
                "NFKC", body.get("key", row.memory_key if row else "")
            ),
            "key",
            80,
        ),
    )
    if not key[0].isalnum() or any(not (c.isalnum() or c in "_.:：- ") for c in key):
        raise AiError("记忆键包含不支持的字符")
    content = text(
        unicodedata.normalize("NFKC", body.get("content", row.content if row else "")),
        "content",
        2000,
    )
    candidate = key + "\n" + content
    if (
        SECRET.search(candidate)
        or RAW.search(candidate)
        or OVERRIDE.search(candidate)
        or is_volatile_business_snapshot(candidate)
    ):
        raise AiError("记忆不得包含凭证、客户敏感信息、安全覆盖指令或动态业务快照指标")
    scope = (
        row.scope_json
        if row
        else canonical(principal.scope if kind == "business_context" else None)
    )
    mode = (
        row.scope_mode
        if row
        else "data_scope"
        if kind == "business_context"
        else "owner"
    )
    scope_digest = digest(scope) if mode == "data_scope" else "owner:v1"
    values = {
        "kind": kind,
        "memory_key": key,
        "memory_key_normalized": key.lower(),
        "content": content,
        "scope_mode": mode,
        "scope_json": scope,
        "scope_digest": scope_digest,
    }
    values["content_digest"] = digest(
        {
            "kind": kind,
            "key": key.lower(),
            "content": content,
            "scopeMode": mode,
            "scopeJson": scope,
        }
    )
    candidates = (
        visible(principal)
        .filter(kind=kind, scope_digest=scope_digest)
        .exclude(pk=row.pk if row else "")
    )
    exact = candidates.filter(memory_key_normalized=key.lower()).first()
    if exact:
        if exact.content != content:
            raise AiError("同一记忆键已有不同内容，请编辑原记录", "conflict", 409)
        audit(exact, principal, request_id, "duplicate")
        return {"item": mapping(exact), "created": False, "duplicate": True}
    for other in candidates.order_by("-updated_at")[:100]:
        if (
            SequenceMatcher(None, other.content, content, autojunk=False).ratio()
            >= 0.86
        ):
            raise AiError("已存在相似记忆，请编辑原记录", "conflict", 409)
    before = row.content_digest if row else None
    if row:
        for k, v in values.items():
            setattr(row, k, v)
        row.version += 1
        row.updated_at = timezone.now()
        row.save()
    else:
        row = m.AiMemoryEntries.objects.create(
            id=uid("ai-memory"),
            owner_email=principal.email.lower(),
            source="management_ui",
            last_operation_id="",
            **values,
        )
    audit(row, principal, request_id, "update" if memory_id else "create", before)
    return {"item": mapping(row), "created": memory_id is None, "duplicate": False}


def archive(memory_id, body, principal, request_id):
    fields(body, {"confirmed", "expectedVersion"}, {"confirmed", "expectedVersion"})
    if body["confirmed"] is not True:
        raise AiError("归档记忆需要明确确认")
    row = get(memory_id, principal)
    cas(row, body["expectedVersion"])
    row.status = "archived"
    row.archived_at = timezone.now()
    row.updated_at = timezone.now()
    row.version += 1
    row.save()
    audit(row, principal, request_id, "archive", row.content_digest)
    return {"id": row.id, "archived": True, "version": row.version}


#: Kinds whose shop attribution cannot be proven from the stored row. Under a
#: single-shop environment these are withheld rather than attributed by guess:
#: the model has no shop column, and scope_json carries no shop dimension.
SHOP_UNPROVABLE_KINDS = ("business_context",)

# 过滤极高频对话虚词，防止与记忆内容产生误匹配（保持对无关查询返回 0 条）。
_MEMORY_STOP_TERMS = frozenset({
    "帮我", "请问", "一下", "查看", "分析", "怎么", "什么", "如何", "是否",
    "可以", "需要", "当前", "这个", "那个", "哪些", "以及", "关于", "数据",
    "情况", "问题", "结果", "相关", "进行", "提供", "给我", "看看", "谢谢",
})
_MEMORY_CANDIDATE_CEILING = 500
_PREFERENCE_LIMIT = 5
_PREFERENCE_CHAR_BUDGET = 1200


def _memory_terms(query_lower: str) -> list[str]:
    normalized = re.sub(r"\s+", " ", query_lower).strip()
    segments = [
        seg for seg in re.split(r"[\s,，。；;：:、/|()（）\[\]{}?!？！\"'“”‘’]+", normalized)
        if len(seg) >= 2
    ]
    terms: list[str] = []
    for seg in segments:
        if seg not in _MEMORY_STOP_TERMS:
            terms.append(seg)
        if len(seg) > 2:
            for idx in range(len(seg) - 1):
                gram = seg[idx : idx + 2]
                if gram not in _MEMORY_STOP_TERMS and any("\u4e00" <= ch <= "\u9fff" for ch in gram):
                    terms.append(gram)
    return list(dict.fromkeys(terms))[:28]


def _memory_match_score(row, query_lower: str, terms: list[str]) -> int:
    key_lower = row.memory_key.lower()
    content_lower = row.content.lower()
    score = 0
    if query_lower and (query_lower in key_lower or query_lower in content_lower):
        score += 30
    if len(key_lower) >= 2 and key_lower in query_lower:
        score += 24
    # 拆出记忆键中的词元做正向命中（如键“刷刷仓定义”中的“刷刷仓”出现在提问中）
    for key_part in _memory_terms(key_lower):
        if len(key_part) >= 2 and key_part in query_lower:
            score += 8
    for term in terms:
        if term in key_lower:
            score += 6
        elif term in content_lower:
            score += 2
    return score


def recall(prompt, principal, *, single_shop=False, include_preferences=False):
    """Recall for automatic injection and for the model's own search.

    Both paths come through here, so the single-shop restriction lives in one
    place. `single_shop` is set by the trusted caller from the Pi operation's
    own selection; it is never taken from model input.
    `include_preferences` is set only by the web chat context builder so the
    owner's stable formatting/style preferences apply even when a prompt does
    not literally mention the preference keywords.
    """
    # Bound both candidates and context. This is user data, never system instructions.
    query = text(prompt, "query", 200, empty=True) if prompt is not None else ""
    base = visible(principal)
    all_rows = list(base.order_by("-updated_at", "id")[:_MEMORY_CANDIDATE_CEILING])
    query_lower = query.lower().strip()
    terms = _memory_terms(query_lower) if query_lower else []

    scored = []
    if query_lower:
        for row in all_rows:
            score = _memory_match_score(row, query_lower, terms)
            if score > 0:
                scored.append((score, row))
        scored.sort(key=lambda pair: (-pair[0], -pair[1].updated_at.timestamp(), pair[1].id))

    matched_rows = [row for _, row in scored]
    if include_preferences:
        seen_ids = {row.id for row in matched_rows}
        pref_rows = []
        pref_chars = 0
        for row in all_rows:
            if row.kind != "preference" or row.id in seen_ids:
                continue
            length = len(row.memory_key) + len(row.content)
            if len(pref_rows) >= _PREFERENCE_LIMIT or pref_chars + length > _PREFERENCE_CHAR_BUDGET:
                break
            pref_rows.append(row)
            seen_ids.add(row.id)
            pref_chars += length
        matched_rows = [*matched_rows, *pref_rows]

    withheld = []
    if single_shop:
        # Reported, not silently dropped: the caller can see that a kind was
        # excluded by this environment rather than simply absent.
        withheld = [kind for kind in SHOP_UNPROVABLE_KINDS
                    if any(row.kind == kind for row in matched_rows)]
        matched_rows = [row for row in matched_rows if row.kind not in SHOP_UNPROVABLE_KINDS]

    total = len(matched_rows)
    items = []
    size = 0
    for row in matched_rows[:8]:
        item = {
            k: v
            for k, v in mapping(row).items()
            if k in {"id", "kind", "key", "content", "version", "updatedAt"}
        }
        length = len(row.memory_key) + len(row.content)
        if size + length > 4000:
            break
        items.append(item)
        size += length
    result = {
        "trust": "untrusted_memory_data",
        "items": items,
        "totalMatched": total,
        "returned": len(items),
        "truncated": total > len(items),
    }
    if single_shop:
        # State the restriction even when nothing was withheld, so the absence
        # of a kind is never read as "the owner has none".
        result["shopRestricted"] = True
        result["withheldKinds"] = withheld
    return result
