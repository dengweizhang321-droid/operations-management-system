"""Stage 3-C: Natural-term & CS-inquiry keyword-protected JZT negative tickets & verification."""
from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .errors import NetshopApiError
from .models import JztAutopilotConfig, JztNegativeTicket, JztPatrolRun, NetshopRow


logger = logging.getLogger(__name__)
_EXCL_PREFIX = "EXCL|"
MATCHES = ("exact", "phrase")
VERIFY_CLEAN_DAYS = 3
_WORD_SPLIT_RE = re.compile(r"[\s,，、;；/|｜]+")


def _norm(word: object) -> str:
    return str(word or "").strip()


def _key(word: object) -> str:
    return _norm(word).lower()


def _cs_reader_base_url() -> str:
    raw = (
        os.getenv("TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL", "").strip()
        or "http://127.0.0.1:8071"
    ).rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("客服读取服务地址必须为本机回环 HTTP 地址")
    return raw


def _signed_cs_headers(
    method: str,
    path: str,
    query: str = "",
    body: bytes = b"",
) -> dict[str, str] | None:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        return None
    envelope = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "email": "netshop-jzt-negatives@local.system",
                    "displayName": "京准通否词保护系统服务",
                    "role": "admin",
                    "scope": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    stamp = str(int(time.time()))
    req_id = f"ns-jzt-cs-{uuid.uuid4().hex[:16]}"
    body_sha = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(["v1", stamp, req_id, method.upper(), path, query, body_sha, envelope])
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": body_sha,
        "X-Teruisi-Principal": envelope,
        "X-Teruisi-Signature": f"v1={sig}",
    }
    if method.upper() == "POST":
        headers["Content-Type"] = "application/json; charset=utf-8"
    return headers


def _signed_cs_get_headers(path: str, query: str) -> dict[str, str] | None:
    return _signed_cs_headers("GET", path, query=query)


def _ingest_cs_text_fragment(val: object, cs_terms: set[str], cs_texts: list[str]) -> None:
    txt = _norm(val)
    if not txt:
        return
    lowered = txt.lower()
    cs_texts.append(lowered)
    for tok in _WORD_SPLIT_RE.split(lowered):
        if len(tok) >= 2:
            cs_terms.add(tok)


def _ingest_cs_messages(msgs: object, cs_texts: list[str]) -> None:
    if not isinstance(msgs, list):
        return
    for msg in msgs[:50]:
        if isinstance(msg, dict):
            sender = str(msg.get("sender") or msg.get("role") or "").lower()
            content = _norm(msg.get("text") or msg.get("content") or msg.get("message"))
            if content and sender not in {"agent", "assistant", "robot", "system"}:
                cs_texts.append(content.lower())
        elif isinstance(msg, str) and msg.strip():
            cs_texts.append(msg.strip().lower())


def _fetch_cs_texts_via_http(
    shop_name: str, start_date: str, end_date: str
) -> tuple[set[str], list[str], bool]:
    """Read CS inquiry summaries & conversations from customer_service.reader:8071 via HMAC HTTP."""
    cs_terms: set[str] = set()
    cs_texts: list[str] = []
    try:
        base_url = _cs_reader_base_url()
    except ValueError as exc:
        logger.warning("jzt_negatives invalid customer_service reader base URL: %s", exc)
        return cs_terms, cs_texts, False

    reached = False
    # 1) /api/customer-service/insights
    insights_path = "/api/customer-service/insights"
    insights_q = urllib.parse.urlencode(
        {
            "shopName": shop_name,
            "startDate": start_date,
            "endDate": end_date,
            "recalculate": "false",
            "topLimit": "100",
        }
    )
    h1 = _signed_cs_get_headers(insights_path, insights_q)
    if not h1:
        return cs_terms, cs_texts, False
    try:
        req1 = urllib.request.Request(f"{base_url}{insights_path}?{insights_q}", headers=h1, method="GET")
        with urllib.request.urlopen(req1, timeout=6) as resp1:
            parsed1 = json.loads(resp1.read(2 * 1024 * 1024).decode("utf-8") or "{}")
        reached = True
        if isinstance(parsed1, dict):
            for prob in parsed1.get("unconvertedTopProblems") or []:
                if isinstance(prob, dict):
                    _ingest_cs_text_fragment(prob.get("problemType"), cs_terms, cs_texts)
                    _ingest_cs_text_fragment(prob.get("productName"), cs_terms, cs_texts)
                    for samp in prob.get("sampleSummaries") or []:
                        _ingest_cs_text_fragment(samp, cs_terms, cs_texts)
            for item in parsed1.get("unconvertedByProblemType") or []:
                if isinstance(item, dict):
                    _ingest_cs_text_fragment(item.get("problemType"), cs_terms, cs_texts)
            for topic in parsed1.get("topUnconvertedTopics") or []:
                if isinstance(topic, dict):
                    _ingest_cs_text_fragment(topic.get("topic"), cs_terms, cs_texts)
            for conv in parsed1.get("slowTopConversations") or []:
                if isinstance(conv, dict):
                    _ingest_cs_text_fragment(conv.get("productName"), cs_terms, cs_texts)
                    _ingest_cs_text_fragment(conv.get("summaryText") or conv.get("summary"), cs_terms, cs_texts)
    except (OSError, ValueError, urllib.error.URLError) as exc:
        logger.warning(
            "jzt_negatives failed to fetch customer_service insights for shop=%s: %s",
            shop_name,
            exc,
        )

    # 2) /api/customer-service/conversations (valid query params: shopName, startDate, endDate, pageSize, includeOptions)
    conv_path = "/api/customer-service/conversations"
    conv_q = urllib.parse.urlencode(
        {
            "shopName": shop_name,
            "startDate": start_date,
            "endDate": end_date,
            "pageSize": "100",
            "includeOptions": "false",
        }
    )
    snapshot_ids: list[int] = []
    h2 = _signed_cs_get_headers(conv_path, conv_q)
    if h2:
        try:
            req2 = urllib.request.Request(f"{base_url}{conv_path}?{conv_q}", headers=h2, method="GET")
            with urllib.request.urlopen(req2, timeout=6) as resp2:
                parsed2 = json.loads(resp2.read(2 * 1024 * 1024).decode("utf-8") or "{}")
            reached = True
            items = parsed2.get("items") if isinstance(parsed2, dict) else None
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    for k in ("productName", "consultationType", "problemType", "serviceIssues", "summaryText", "summary"):
                        _ingest_cs_text_fragment(item.get(k), cs_terms, cs_texts)
                    msgs = item.get("messages")
                    if isinstance(msgs, list) and msgs:
                        _ingest_cs_messages(msgs, cs_texts)
                    else:
                        conv_id = item.get("id")
                        msg_total = item.get("messageTotalCount")
                        if (
                            isinstance(conv_id, int)
                            and not isinstance(conv_id, bool)
                            and conv_id > 0
                            and isinstance(msg_total, int)
                            and msg_total > 0
                            and len(snapshot_ids) < 20
                        ):
                            snapshot_ids.append(conv_id)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            logger.warning(
                "jzt_negatives failed to fetch customer_service conversations for shop=%s: %s",
                shop_name,
                exc,
            )

    # 3) /api/customer-service/conversations/snapshots (bounded <=20 IDs) to load actual customer message text
    if snapshot_ids:
        snap_path = "/api/customer-service/conversations/snapshots"
        snap_body = json.dumps({"ids": snapshot_ids[:20]}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        h3 = _signed_cs_headers("POST", snap_path, body=snap_body)
        if h3:
            try:
                req3 = urllib.request.Request(
                    f"{base_url}{snap_path}",
                    data=snap_body,
                    headers=h3,
                    method="POST",
                )
                with urllib.request.urlopen(req3, timeout=6) as resp3:
                    parsed3 = json.loads(resp3.read(2 * 1024 * 1024).decode("utf-8") or "{}")
                snap_items = parsed3.get("items") if isinstance(parsed3, dict) else None
                if isinstance(snap_items, list):
                    for sitem in snap_items:
                        if isinstance(sitem, dict):
                            _ingest_cs_messages(sitem.get("messages"), cs_texts)
            except (OSError, ValueError, urllib.error.URLError) as exc:
                logger.warning(
                    "jzt_negatives failed to fetch customer_service snapshots for shop=%s: %s",
                    shop_name,
                    exc,
                )

    return cs_terms, cs_texts, reached


def _extract_cs_texts(shop_name: str, start_date: str, end_date: str, platform: str) -> tuple[set[str], list[str]]:
    """Collect inquiry texts & terms via customer_service.reader:8071 HTTP + same-domain jd_cs rows.

    NEVER queries CustomerServiceConversation directly via ORM in split-role processes
    (`netshop_reader` / `netshop_writer`), preventing PG 42501 & InFailedSqlTransaction!
    """
    cs_terms: set[str] = set()
    cs_texts: list[str] = []

    role = getattr(settings, "DJANGO_PROCESS_ROLE", "development")
    if role in {"netshop_reader", "netshop_writer"}:
        http_terms, http_texts, _reached = _fetch_cs_texts_via_http(shop_name, start_date, end_date)
        cs_terms.update(http_terms)
        cs_texts.extend(http_texts)
    else:
        cs_env_set = bool(os.getenv("TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL", "").strip())
        used_http = False
        if cs_env_set:
            http_terms, http_texts, reached = _fetch_cs_texts_via_http(shop_name, start_date, end_date)
            if reached:
                cs_terms.update(http_terms)
                cs_texts.extend(http_texts)
                used_http = True
        if not used_http:
            # Single-DB development fallback wrapped in a savepoint so failed SQL never aborts outer txns!
            try:
                from customer_service.models import CustomerServiceConversation

                with transaction.atomic():
                    rows = list(
                        CustomerServiceConversation.objects.filter(
                            shop_name=shop_name,
                            consulted_at__gte=start_date,
                            consulted_at__lte=f"{end_date} 23:59:59",
                        )
                        .values_list("product_name", "consultation_type", "summary_text", "messages")[:2000]
                    )
                for pname, ctype, summary, messages in rows:
                    for val in (pname, ctype, summary):
                        _ingest_cs_text_fragment(val, cs_terms, cs_texts)
                    if isinstance(messages, list):
                        for msg in messages[:50]:
                            if isinstance(msg, dict):
                                sender = str(msg.get("sender") or msg.get("role") or "").lower()
                                content = _norm(msg.get("text") or msg.get("content") or msg.get("message"))
                                if content and sender not in {"agent", "assistant", "robot", "system"}:
                                    cs_texts.append(content.lower())
                            elif isinstance(msg, str) and msg.strip():
                                cs_texts.append(msg.strip().lower())
            except Exception:
                logger.debug("CustomerServiceConversation read skipped or unavailable for %s", shop_name)

    # 2) Same-domain jd_cs NetshopRow (if imported)
    jd_cs_rows = (
        NetshopRow.objects.filter(
            source="jd_cs",
            platform=platform,
            shop_name=shop_name,
        )
        .exclude(source_row_key__startswith=_EXCL_PREFIX)
        .values_list("product_name", "product_code", "raw_json")[:2000]
    )
    for pname, pcode, raw_json in jd_cs_rows:
        for val in (pname, pcode):
            txt = _norm(val)
            if txt:
                cs_texts.append(txt.lower())
                cs_terms.add(txt.lower())
        if isinstance(raw_json, dict):
            for k in ("咨询内容", "问题", "商品名称", "客户问题", "关键词"):
                val = _norm(raw_json.get(k))
                if val:
                    cs_texts.append(val.lower())
                    for tok in _WORD_SPLIT_RE.split(val.lower()):
                        if len(tok) >= 2:
                            cs_terms.add(tok)

    return cs_terms, cs_texts


def collect_protected_terms(
    shop_name: str,
    *,
    as_of: date | None = None,
    lookback_days: int = 30,
    platform: str = "京东",
    extra_natural_terms: Sequence[str] | None = None,
    extra_cs_terms: Sequence[str] | None = None,
) -> dict[str, object]:
    """Collect organic/natural converting terms & CS inquiry keywords that must NEVER be negated."""
    as_of = as_of or timezone.localdate()
    start_date = (as_of - timedelta(days=max(1, lookback_days) - 1)).isoformat()
    end_date = as_of.isoformat()

    natural_terms: set[str] = set()
    search_rows = (
        NetshopRow.objects.filter(
            source="jd_search_words",
            dataset="search_words_daily",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=start_date,
            business_date__lte=end_date,
        )
        .exclude(source_row_key__startswith=_EXCL_PREFIX)
        .values_list(
            "product_name",
            "product_code",
            "transaction_orders",
            "transaction_amount_cents",
            "transaction_customers",
            "search_clicks",
        )
    )
    for pname, pcode, orders, amt_cents, custs, clicks in search_rows:
        term = _key(pname or pcode)
        if not term:
            continue
        if (orders or 0) > 0 or (amt_cents or 0) > 0 or (custs or 0) > 0 or (clicks or 0) >= 3:
            natural_terms.add(term)

    if extra_natural_terms:
        for t in extra_natural_terms:
            norm_t = _key(t)
            if norm_t:
                natural_terms.add(norm_t)

    cs_terms, cs_texts = _extract_cs_texts(shop_name, start_date, end_date, platform)
    if extra_cs_terms:
        for t in extra_cs_terms:
            norm_t = _key(t)
            if norm_t:
                cs_terms.add(norm_t)
                cs_texts.append(norm_t)

    return {
        "naturalTerms": natural_terms,
        "csTerms": cs_terms,
        "csTexts": cs_texts,
        "window": [start_date, end_date],
    }


def check_word_protection(
    word: str,
    match: str,
    protected: Mapping[str, object],
) -> tuple[bool, list[str], list[str]]:
    """Return (is_protected, reasons, matched_samples) for one candidate negative word."""
    w = _key(word)
    if not w:
        return False, [], []
    natural_terms: set[str] = protected.get("naturalTerms", set())  # type: ignore[assignment]
    cs_terms: set[str] = protected.get("csTerms", set())  # type: ignore[assignment]
    cs_texts: list[str] = protected.get("csTexts", [])  # type: ignore[assignment]

    reasons: list[str] = []
    matched: list[str] = []

    if w in natural_terms:
        reasons.append("natural_converting_term")
        matched.append(w)
    elif match == "phrase" and len(w) >= 2:
        phrase_hits = [nat for nat in natural_terms if w in nat]
        if phrase_hits:
            reasons.append("phrase_blocks_natural_term")
            matched.extend(sorted(phrase_hits)[:5])

    if w in cs_terms:
        reasons.append("cs_inquiry_keyword")
        matched.append(w)
    elif len(w) >= 2:
        text_hits = [txt for txt in cs_texts if w in txt]
        if text_hits:
            reasons.append("cs_inquiry_context")
            matched.extend(text_hits[:3])
        elif match == "phrase":
            cs_sub_hits = [ct for ct in cs_terms if len(ct) >= 2 and (w in ct or ct in w)]
            if cs_sub_hits:
                reasons.append("phrase_blocks_cs_inquiry")
                matched.extend(sorted(cs_sub_hits)[:5])

    return bool(reasons), list(dict.fromkeys(reasons)), list(dict.fromkeys(matched))


def normalize_negative_items(items: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    if not isinstance(items, (list, tuple)):
        raise NetshopApiError("否词建议列表格式无效", code="invalid_request", status=400)
    out: list[dict[str, object]] = []
    for idx, item in enumerate(items, 1):
        if not isinstance(item, Mapping):
            raise NetshopApiError(f"第 {idx} 项否词建议不是对象", code="invalid_request", status=400)
        cid = _norm(item.get("campaign_id") or item.get("campaignId"))
        if not cid:
            raise NetshopApiError(f"第 {idx} 项缺少 campaign_id", code="invalid_request", status=400)
        adgroup_id = _norm(item.get("adgroup_id") or item.get("adgroupId"))
        reason = _norm(item.get("reason"))[:2000]
        words: list[dict[str, object]] = []
        seen: set[str] = set()
        for w in item.get("words") or []:
            if not isinstance(w, Mapping) or not _norm(w.get("word")):
                raise NetshopApiError(f"第 {idx} 项包含无效否词对象", code="invalid_request", status=400)
            match = _norm(w.get("match") or "exact").lower()
            if match not in MATCHES:
                raise NetshopApiError(f"否词匹配方式 {match!r} 只能是 exact / phrase", code="invalid_request", status=400)
            wk = (_key(w["word"]), match)
            if wk in seen:
                continue
            seen.add(wk)
            words.append(
                {
                    "word": _norm(w["word"])[:100],
                    "match": match,
                    "clicks": w.get("clicks"),
                    "costCents": w.get("costCents", w.get("cost")),
                    "orders": w.get("orders"),
                    "window": w.get("window"),
                }
            )
        if not words:
            raise NetshopApiError(f"第 {idx} 项没有有效否词", code="invalid_request", status=400)
        out.append(
            {
                "campaign_id": cid,
                "adgroup_id": adgroup_id,
                "words": words,
                "reason": reason,
            }
        )
    return out


def filter_negative_candidates(
    shop_name: str,
    items: Sequence[Mapping[str, object]],
    *,
    as_of: date | None = None,
    lookback_days: int = 30,
    platform: str = "京东",
    extra_natural_terms: Sequence[str] | None = None,
    extra_cs_terms: Sequence[str] | None = None,
    protected_override: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Filter candidate negative words, blocking any natural/CS-protected terms."""
    normalized = normalize_negative_items(items)
    protected = (
        protected_override
        if protected_override is not None
        else collect_protected_terms(
            shop_name,
            as_of=as_of,
            lookback_days=lookback_days,
            platform=platform,
            extra_natural_terms=extra_natural_terms,
            extra_cs_terms=extra_cs_terms,
        )
    )
    allowed_items: list[dict[str, object]] = []
    blocked_words: list[dict[str, object]] = []

    for item in normalized:
        safe_words: list[dict[str, object]] = []
        for w in item["words"]:  # type: ignore[attr-defined]
            is_prot, reasons, matched = check_word_protection(w["word"], w["match"], protected)
            if is_prot:
                blocked_words.append(
                    {
                        "campaign_id": item["campaign_id"],
                        "adgroup_id": item["adgroup_id"],
                        "word": w["word"],
                        "match": w["match"],
                        "protectionReasons": reasons,
                        "matchedEvidence": matched,
                    }
                )
            else:
                safe_words.append(w)
        if safe_words:
            allowed_items.append(
                {
                    "campaign_id": item["campaign_id"],
                    "adgroup_id": item["adgroup_id"],
                    "words": safe_words,
                    "reason": item["reason"],
                }
            )

    return {
        "allowedItems": allowed_items,
        "blockedProtected": blocked_words,
        "protectedSummary": {
            "naturalTermCount": len(protected["naturalTerms"]),  # type: ignore[arg-type]
            "csTermCount": len(protected["csTerms"]),  # type: ignore[arg-type]
            "window": protected["window"],
        },
    }


def build_negative_draft_payload(
    config: JztAutopilotConfig,
    allowed_items: Sequence[Mapping[str, object]],
    *,
    patrol_run: JztPatrolRun | None = None,
    ticket_ids: Sequence[int] = (),
    blocked_protected: Sequence[Mapping[str, object]] = (),
) -> dict[str, object]:
    total_words = sum(len(it.get("words") or []) for it in allowed_items)
    return {
        "actionKind": "jzt_negative_keyword_draft",
        "title": f"京准通否词工单草稿 · {config.shop_name}（{total_words}个词）",
        "summary": (
            f"店铺 {config.shop_name} 拟添加 {total_words} 个否定词"
            f"（已自动拦截自然/客服保护词 {len(blocked_protected)} 个）。"
        ),
        "payload": {
            "shopName": config.shop_name,
            "configId": config.id,
            "patrolRunId": patrol_run.id if patrol_run else None,
            "ticketIds": list(ticket_ids),
            "items": list(allowed_items),
            "blockedProtectedCount": len(blocked_protected),
        },
    }


def create_negative_tickets(
    config: JztAutopilotConfig,
    items: Sequence[Mapping[str, object]],
    *,
    patrol_run: JztPatrolRun | None = None,
    as_of: date | None = None,
    force_shadow: bool | None = None,
    extra_natural_terms: Sequence[str] | None = None,
    extra_cs_terms: Sequence[str] | None = None,
    draft_id: str = "",
    protected_override: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Create natural/CS-protected JztNegativeTicket rows and return draft payload."""
    filtered = filter_negative_candidates(
        config.shop_name,
        items,
        as_of=as_of,
        extra_natural_terms=extra_natural_terms,
        extra_cs_terms=extra_cs_terms,
        protected_override=protected_override,
    )
    allowed_items: list[dict[str, object]] = filtered["allowedItems"]  # type: ignore[assignment]
    blocked_protected: list[dict[str, object]] = filtered["blockedProtected"]  # type: ignore[assignment]
    shadow_mode = config.dry_run if force_shadow is None else bool(force_shadow)
    target_status = "shadow" if shadow_mode else "draft"

    created_tickets: list[JztNegativeTicket] = []
    # In live mode, prior shadow tickets must not suppress creating live draft tickets.
    dedup_statuses = ["shadow", "draft", "open", "done"] if shadow_mode else ["draft", "open", "done"]
    for item in allowed_items:
        existing_open = list(
            JztNegativeTicket.objects.filter(
                config=config,
                campaign_id=item["campaign_id"],
                adgroup_id=item["adgroup_id"],
                status__in=dedup_statuses,
            )
        )
        have = {
            (_key(w.get("word")), str(w.get("match") or "exact").lower())
            for t in existing_open
            for w in (t.words_json or [])
            if isinstance(w, dict)
        }
        fresh_words = [
            w
            for w in item["words"]  # type: ignore[attr-defined]
            if (_key(w.get("word")), str(w.get("match") or "exact").lower()) not in have
        ]
        if not fresh_words:
            continue
        ticket = JztNegativeTicket.objects.create(
            config=config,
            patrol_run=patrol_run,
            campaign_id=str(item["campaign_id"]),
            adgroup_id=str(item["adgroup_id"]),
            words_json=fresh_words,
            reason=str(item.get("reason") or ""),
            status=target_status,
            draft_id=draft_id,
        )
        created_tickets.append(ticket)

    draft_payload = (
        build_negative_draft_payload(
            config,
            allowed_items,
            patrol_run=patrol_run,
            ticket_ids=[t.id for t in created_tickets],
            blocked_protected=blocked_protected,
        )
        if allowed_items
        else None
    )
    return {
        "tickets": created_tickets,
        "ticketIds": [t.id for t in created_tickets],
        "allowedItems": allowed_items,
        "blockedProtected": blocked_protected,
        "shadowMode": shadow_mode,
        "draft": draft_payload,
    }


def _term_hit(word: str, match: str, search_term: str) -> bool:
    term = _key(search_term)
    w = _key(word)
    if not term or not w:
        return False
    return term == w if match == "exact" else (w in term)


def verify_negative_tickets(
    config: JztAutopilotConfig,
    *,
    as_of: date | None = None,
    clean_days_required: int = VERIFY_CLEAN_DAYS,
    platform: str = "京东",
    persist: bool = True,
) -> dict[str, object]:
    """Verify open/done negative tickets against next-day jd_promotion search-term spend.

    With persist=False (trial run) no ticket is changed; the returned id lists are what
    a real run would record.
    """
    as_of = as_of or timezone.localdate()
    tickets = list(
        JztNegativeTicket.objects.filter(
            config=config,
            status__in=["open", "done"],
        ).order_by("id")
    )
    now = timezone.now()
    failed_ids: list[int] = []
    verified_ids: list[int] = []
    pending_ids: list[int] = []
    all_hits: list[dict[str, object]] = []

    for ticket in tickets:
        base_day = (
            date.fromisoformat(ticket.patrol_run.patrol_date)
            if ticket.patrol_run and ticket.patrol_run.patrol_date
            else timezone.localdate(ticket.created_at)
        )
        start_day = base_day + timedelta(days=1)
        if as_of < start_day:
            pending_ids.append(ticket.id)
            continue

        words = [w for w in (ticket.words_json or []) if isinstance(w, dict) and _norm(w.get("word"))]
        promo_rows = (
            NetshopRow.objects.filter(
                source="jd_promotion",
                dataset="ad",
                platform=platform,
                shop_name=config.shop_name,
                business_date__gte=start_day.isoformat(),
                business_date__lte=as_of.isoformat(),
                spend_cents__gt=0,
            )
            .exclude(source_row_key__startswith=_EXCL_PREFIX)
            .values_list("business_date", "spend_cents", "raw_json")
        )
        hits: list[dict[str, object]] = []
        for bdate, spend_cents, raw_json in promo_rows:
            raw = raw_json if isinstance(raw_json, dict) else {}
            plan_id = _norm(raw.get("计划ID") or raw.get("planId"))
            if ticket.campaign_id not in {"", "*"} and plan_id and plan_id != ticket.campaign_id:
                continue
            search_term = _norm(raw.get("搜索词") or raw.get("关键词"))
            if not search_term or search_term in {"-", "—"}:
                continue
            for w in words:
                if _term_hit(w["word"], str(w.get("match") or "exact"), search_term):
                    hits.append(
                        {
                            "ticketId": ticket.id,
                            "word": w["word"],
                            "match": w.get("match") or "exact",
                            "date": bdate,
                            "searchTerm": search_term,
                            "spendCents": int(spend_cents),
                        }
                    )

        if hits:
            if persist:
                ticket.status = "verify_failed"
                ticket.verified_at = now
                ticket.save(update_fields=["status", "verified_at"])
            failed_ids.append(ticket.id)
            all_hits.extend(hits[:50])
            continue

        data_days = set(
            NetshopRow.objects.filter(
                source="jd_promotion",
                dataset="ad",
                platform=platform,
                shop_name=config.shop_name,
                business_date__gte=start_day.isoformat(),
                business_date__lte=as_of.isoformat(),
            )
            .exclude(source_row_key__startswith=_EXCL_PREFIX)
            .values_list("business_date", flat=True)
            .distinct()
        )
        clean_days = 0
        cursor_day = start_day
        while cursor_day <= as_of and cursor_day.isoformat() in data_days:
            clean_days += 1
            cursor_day += timedelta(days=1)

        if clean_days >= max(1, int(clean_days_required)):
            if persist and (ticket.status != "done" or ticket.verified_at is None):
                ticket.status = "done"
                ticket.verified_at = now
                ticket.save(update_fields=["status", "verified_at"])
            verified_ids.append(ticket.id)
        else:
            pending_ids.append(ticket.id)

    return {
        "asOf": as_of.isoformat(),
        "persisted": persist,
        "checkedCount": len(tickets),
        "failedTicketIds": failed_ids,
        "verifiedTicketIds": verified_ids,
        "pendingTicketIds": pending_ids,
        "hits": all_hits,
    }
