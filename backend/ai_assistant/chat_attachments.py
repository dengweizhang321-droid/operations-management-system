"""Controlled per-conversation chat attachment staging, lifecycle cleanup, and deep inspection.

Enforces 4.A guardrails:
- Stores bounded (<= 2 MiB) raw payloads in PostgreSQL table ai_chat_attachments bound to
  (conversation_id, owner_email, scope_json, expires_at = created_at + 7d).
- Never touches retired AI R2 prefixes.
- Never modifies run_pandas_analysis; reuses pandas_sandbox.config / call_runner / _slots
  directly to execute full-sheet aggregation inside the isolated Linux container.
- Strictly fails closed (503 sandbox_unavailable) if the isolated container is unreachable,
  and fails closed (413 payload_too_large) on high-cardinality groupBy / cross-chunk nunique
  overflow instead of silently dropping groups or returning truncated results.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from datetime import timedelta
from typing import Any

from django.db.models import Max
from django.utils import timezone

from . import chat, configuration, document_parser, models as m, pandas_sandbox, provider, secrets, transport
from .model_capabilities import (
    cost_exact_cents,
    options as generation_options,
    price_version as pricing_version,
    round_cents,
    usage_numbers,
)
from .policy import (
    AiError,
    canonical,
    current_principal,
    digest,
    fields,
    identifier,
    integer,
    iso,
    mutation,
    scope_covers,
    uid,
)

logger = logging.getLogger(__name__)

DEFAULT_TTL_DAYS = 7
MAX_ATTACHMENTS_PER_CONVERSATION = 20
MAX_ROWS_READ_LIMIT = 120
MAX_FORMULA_ITEMS = 200
COMPUTE_CHUNK_SIZE = 1800
COMPUTE_MAX_CHUNKS = 25
COMPUTE_MAX_BATCH_BYTES = 1_500_000
COMPUTE_MAX_TARGET_COLS = 10
COMPUTE_MAX_GROUP_COLS = 2
COMPUTE_MAX_GROUP_RESULT_ROWS = 50
COMPUTE_MAX_DISTINCT_PER_CHUNK = 90
COMPUTE_MAX_FILTERS = 10
COMPUTE_MAX_FILTER_VALUE_CHARS = 200
COMPUTE_ALLOWED_METRICS = frozenset({"count", "sum", "mean", "min", "max", "nunique"})
COMPUTE_ALLOWED_OPS = frozenset({"eq", "ne", "gt", "gte", "lt", "lte", "contains"})
INSPECT_ACTIONS = frozenset({"structure", "rows", "formulas", "compute", "pdf_page_vision"})

_NUMERIC_CANDIDATE_RE = re.compile(r"^[+-]?(?:\d{1,15}(?:,\d{3})*|\d+)(?:\.\d+)?$")


def _load_summary(raw_json: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_json or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


def _serialize_attachment(att: m.AiChatAttachment) -> dict[str, Any]:
    summary = _load_summary(att.summary_json)
    return {
        "attachmentId": att.id,
        "conversationId": att.conversation_id,
        "fileName": att.file_name,
        "version": att.version,
        "docKind": att.doc_kind,
        "mimeType": att.mime_type,
        "byteSize": att.byte_size,
        "sha256": att.sha256,
        "summary": summary,
        "createdAt": iso(att.created_at),
        "expiresAt": iso(att.expires_at),
    }


def _prune_expired_in_mutation(limit: int = 50) -> int:
    capped = max(1, min(200, int(limit)))
    stale_ids = list(
        m.AiChatAttachment.objects.filter(expires_at__lte=timezone.now())
        .order_by("expires_at")
        .values_list("id", flat=True)[:capped]
    )
    if not stale_ids:
        return 0
    deleted, _ = m.AiChatAttachment.objects.filter(id__in=stale_ids).delete()
    return deleted


def prune_expired_attachments(principal=None, limit: int = 50) -> int:
    """Physically delete expired chat attachments inside the AI mutation fence."""
    with mutation(principal, audit_only=True):
        return _prune_expired_in_mutation(limit=limit)


def _check_conversation_access(principal, conv: m.AiConversations) -> None:
    if conv.created_by.lower() != principal.email.lower():
        raise AiError("无权访问他人对话附件", "access_denied", 403)
    if conv.ephemeral_expires_at is not None and conv.ephemeral_expires_at <= timezone.now():
        raise AiError("临时对话已过期并失效", "not_found", 404)
    conv_scope = m.AiConversationScopes.objects.filter(conversation_id=conv.id).first()
    stored_scope = conv_scope.scope_json if conv_scope is not None else "null"
    if not scope_covers(principal.scope, stored_scope):
        raise AiError("当前账号数据范围已收窄，无法访问原范围会话附件", "access_denied", 403)


def stage_conversation_attachments(
    principal,
    conversation: m.AiConversations,
    raw_files: list[dict[str, Any]],
    parsed_detailed_list: list[dict[str, Any]] | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
) -> list[dict[str, Any]]:
    """Parse outside the write lock, then persist or reuse staged attachments inside mutation()."""
    if not raw_files:
        return []
    if not isinstance(raw_files, list):
        raise AiError("附件列表格式无效", "invalid_request", 400)
    if len(raw_files) > document_parser.CHAT_DOCUMENT_MAX_COUNT:
        raise AiError(
            f"单条消息最多附带 {document_parser.CHAT_DOCUMENT_MAX_COUNT} 份文档",
            "invalid_request",
            400,
        )
    if parsed_detailed_list is not None and len(parsed_detailed_list) != len(raw_files):
        raise AiError("附件解析结果数量不匹配", "invalid_request", 400)

    ttl_days_safe = max(1, min(30, int(ttl_days)))
    prepared: list[dict[str, Any]] = []
    total_bytes = 0
    per_doc_char_cap = max(8000, document_parser.DEFAULT_MAX_CHARS // len(raw_files))

    for idx, item in enumerate(raw_files):
        raw_bytes, raw_name, mime_type = document_parser._extract_item_bytes(
            item, max_bytes=document_parser.CHAT_DOCUMENT_MAX_BYTES
        )
        total_bytes += len(raw_bytes)
        if total_bytes > document_parser.CHAT_DOCUMENT_TOTAL_BYTES:
            raise AiError("单条消息文档总大小超过 4 MiB 上限", "payload_too_large", 413)
        if parsed_detailed_list is not None:
            parsed = document_parser.strip_null_bytes(parsed_detailed_list[idx])
        else:
            parsed = document_parser.parse_attachment_detailed(
                {"name": raw_name, "mimeType": mime_type, "rawBytes": raw_bytes},
                max_bytes=document_parser.CHAT_DOCUMENT_MAX_BYTES,
                max_chars=per_doc_char_cap,
            )
        storage_summary = parsed.get("storageSummary") or {
            "summary": parsed.get("summary", ""),
            "truncated": bool(parsed.get("truncated")),
            "docKind": parsed.get("docKind") or document_parser.storage_doc_kind(parsed.get("kind", "text")),
        }
        summary_text = canonical(document_parser.strip_null_bytes(storage_summary))
        if len(summary_text.encode("utf-8")) > 24 * 1024:
            compact = {
                "summary": str(storage_summary.get("summary", ""))[:240],
                "truncated": bool(storage_summary.get("truncated")),
                "docKind": storage_summary.get("docKind", "text"),
            }
            summary_text = canonical(compact)
        prepared.append({
            "file_name": document_parser._safe_filename(parsed.get("name") or raw_name),
            "mime_type": str(parsed.get("mimeType") or mime_type or "application/octet-stream")[:120],
            "doc_kind": document_parser.storage_doc_kind(parsed.get("docKind") or parsed.get("kind") or "text"),
            "byte_size": len(raw_bytes),
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "summary_json": summary_text,
            "payload": raw_bytes,
        })

    owner_email = principal.email.lower()
    _check_conversation_access(principal, conversation)
    scope_text = canonical(principal.scope)
    staged_rows: list[m.AiChatAttachment] = []

    with mutation(principal):
        _prune_expired_in_mutation(limit=50)
        now = timezone.now()
        expires_at = now + timedelta(days=ttl_days_safe)

        for entry in prepared:
            # Only reuse if the CURRENT LATEST active version has identical sha256;
            # otherwise (e.g. A -> B -> A) create a new highest version so latest upload wins.
            latest_same_name = (
                m.AiChatAttachment.objects.filter(
                    conversation_id=conversation.id,
                    owner_email__iexact=owner_email,
                    file_name=entry["file_name"],
                    expires_at__gt=now,
                )
                .order_by("-version", "-created_at", "-id")
                .first()
            )
            if (
                latest_same_name is not None
                and latest_same_name.sha256 == entry["sha256"]
                and scope_covers(principal.scope, latest_same_name.scope_json)
            ):
                latest_same_name.expires_at = expires_at
                latest_same_name.summary_json = entry["summary_json"]
                latest_same_name.save(update_fields=["expires_at", "summary_json"])
                staged_rows.append(latest_same_name)
                continue

            max_ver = (
                m.AiChatAttachment.objects.filter(
                    conversation_id=conversation.id,
                    file_name=entry["file_name"],
                ).aggregate(v=Max("version"))["v"]
                or 0
            )
            created = m.AiChatAttachment.objects.create(
                id=f"att_{uid('a').replace('-', '')[:28]}",
                conversation=conversation,
                owner_email=owner_email,
                scope_json=scope_text,
                version=max_ver + 1,
                file_name=entry["file_name"],
                mime_type=entry["mime_type"],
                doc_kind=entry["doc_kind"],
                byte_size=entry["byte_size"],
                sha256=entry["sha256"],
                summary_json=entry["summary_json"],
                payload=entry["payload"],
                created_at=now,
                expires_at=expires_at,
            )
            staged_rows.append(created)

        all_ids = list(
            m.AiChatAttachment.objects.filter(conversation_id=conversation.id)
            .order_by("-created_at", "-version", "-id")
            .values_list("id", flat=True)
        )
        if len(all_ids) > MAX_ATTACHMENTS_PER_CONVERSATION:
            evict_ids = all_ids[MAX_ATTACHMENTS_PER_CONVERSATION:]
            m.AiChatAttachment.objects.filter(id__in=evict_ids).delete()

    return [_serialize_attachment(row) for row in staged_rows]


def list_conversation_attachments(principal, conversation_id: str) -> list[dict[str, Any]]:
    """Return active, scope-compatible staged attachments for a conversation owned by principal."""
    principal = current_principal(principal)
    conv_id = identifier(conversation_id, "conversationId")
    conv = m.AiConversations.objects.filter(id=conv_id).first()
    if conv is None:
        raise AiError("会话不存在", "not_found", 404)
    _check_conversation_access(principal, conv)
    now = timezone.now()
    rows = m.AiChatAttachment.objects.filter(
        conversation_id=conv.id,
        owner_email__iexact=principal.email,
        expires_at__gt=now,
    ).order_by("created_at", "version", "id")
    items: list[dict[str, Any]] = []
    for att in rows:
        if scope_covers(principal.scope, att.scope_json):
            items.append(_serialize_attachment(att))
    return items


def build_conversation_attachments_context(principal, conversation_id: str) -> str:
    """Build compact <conversation_attachments> block for cross-turn attachment inspection."""
    try:
        items = list_conversation_attachments(principal, conversation_id)
    except AiError:
        return ""
    if not items:
        return ""
    lines = ["<conversation_attachments>"]
    lines.append("当前会话已暂存附件（无需用户重传，可直接调用 inspect_chat_attachment 深读、查看截断后行/公式、做隔离容器全表计算或按页识图）：")
    for item in items:
        summary = item.get("summary") or {}
        doc_kind = item["docKind"]
        detail_parts = [f"id={item['attachmentId']}", f"file={item['fileName']}", f"v{item['version']}", f"kind={doc_kind}"]
        if doc_kind == "spreadsheet":
            sheets = summary.get("sheets") or []
            sheet_descs = []
            for s in sheets[:6]:
                desc = f"《{s.get('name', 'Sheet')}》{s.get('totalRows', 0)}行({s.get('dataRows', 0)}数据行)×{s.get('totalCols', 0)}列"
                if s.get("truncatedRows", 0) > 0:
                    desc += f"[预览截断{s['truncatedRows']}行]"
                if s.get("formulaCellCount", 0) > 0:
                    desc += f"[公式{s['formulaCellCount']}个]"
                if s.get("uncachedFormulaCount", 0) > 0:
                    desc += f"[无缓存公式{s['uncachedFormulaCount']}个]"
                sheet_descs.append(desc)
            if sheet_descs:
                detail_parts.append("sheets=" + "; ".join(sheet_descs))
        elif doc_kind == "pdf":
            detail_parts.append(f"pages={summary.get('pageCount', 0)}")
            scanned = summary.get("scannedOrChartPages") or []
            if scanned:
                detail_parts.append("scannedOrChartPages=" + ",".join(str(p) for p in scanned[:15]))
        else:
            if summary.get("summary"):
                detail_parts.append(f"summary={summary['summary']}")
        lines.append("- " + " | ".join(detail_parts))
    lines.append("</conversation_attachments>")
    return "\n".join(lines)


def _authorize_attachment(
    principal,
    *,
    attachment_id: str | None = None,
    conversation_id: str | None = None,
    file_name: str | None = None,
    version: int | None = None,
) -> m.AiChatAttachment:
    principal = current_principal(principal)
    now = timezone.now()
    att: m.AiChatAttachment | None = None
    if attachment_id:
        att = (
            m.AiChatAttachment.objects.select_related("conversation")
            .filter(id=identifier(attachment_id, "attachmentId"))
            .first()
        )
    elif conversation_id and file_name:
        conv_id = identifier(conversation_id, "conversationId")
        qs = m.AiChatAttachment.objects.select_related("conversation").filter(
            conversation_id=conv_id,
            file_name=document_parser._safe_filename(file_name),
        )
        if version is not None:
            qs = qs.filter(version=integer(version, "version", 1, 1000))
        att = qs.order_by("-version", "-created_at", "-id").first()
    else:
        raise AiError("请提供 attachmentId，或提供 conversationId 与 fileName", "invalid_request", 400)

    if att is None:
        raise AiError("附件不存在或已随会话删除", "not_found", 404)
    if att.owner_email.lower() != principal.email.lower():
        raise AiError("无权访问他人对话附件", "access_denied", 403)
    _check_conversation_access(principal, att.conversation)
    if not scope_covers(principal.scope, att.scope_json):
        raise AiError("当前账号数据范围已收窄，无法访问原范围暂存附件", "access_denied", 403)
    if att.expires_at <= now:
        raise AiError("该附件已超过 7 天保存期限并过期，请重新上传", "attachment_expired", 404)
    return att


def _select_sheet(workbook: dict[str, Any], sheet_selector: Any) -> dict[str, Any]:
    sheets = workbook.get("sheets") or []
    if not sheets:
        raise AiError("工作簿中未解析到有效工作表", "invalid_document", 400)
    if sheet_selector is None or sheet_selector == "":
        return sheets[0]
    if isinstance(sheet_selector, int):
        if 1 <= sheet_selector <= len(sheets):
            return sheets[sheet_selector - 1]
        raise AiError(f"工作表序号 {sheet_selector} 超出范围（共 {len(sheets)} 张）", "invalid_request", 400)
    if isinstance(sheet_selector, str):
        needle = sheet_selector.strip()
        for s in sheets:
            if s["summary"]["name"] == needle:
                return s
        for s in sheets:
            if s["summary"]["name"].lower() == needle.lower():
                return s
        if needle.isdigit() and 1 <= int(needle) <= len(sheets):
            return sheets[int(needle) - 1]
    available = "、".join(s["summary"]["name"] for s in sheets)
    raise AiError(f"未找到指定工作表「{sheet_selector}」，可用工作表：{available}", "invalid_request", 400)


def _resolve_column_index(sheet: dict[str, Any], col_ref: str) -> int:
    if not isinstance(col_ref, str) or not col_ref.strip():
        raise AiError("列名不能为空", "invalid_request", 400)
    needle = col_ref.strip()
    headers = sheet["summary"]["headers"]
    for idx, h in enumerate(headers):
        if h == needle:
            return idx
    for idx, h in enumerate(headers):
        if h.lower() == needle.lower():
            return idx
    if re.fullmatch(r"[A-Za-z]{1,3}", needle):
        idx = document_parser._col_letters_to_index(needle)
        if 0 <= idx < len(headers):
            return idx
    raise AiError(f"工作表中不存在列「{needle}」，可用列：{', '.join(headers[:20])}", "invalid_request", 400)


def _looks_numeric(value: str) -> bool:
    cleaned = (value or "").replace("¥", "").replace("￥", "").replace(" ", "").strip()
    if not cleaned:
        return False
    return bool(_NUMERIC_CANDIDATE_RE.fullmatch(cleaned))


def _format_number(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if abs(value - round(value)) < 1e-9:
            return int(round(value))
        return round(value, 6)
    return value


def _build_container_map_code(spec: dict[str, Any]) -> str:
    spec_literal = json.dumps(spec, ensure_ascii=False)
    return f"""import json
spec = json.loads({spec_literal!r})
df = frames["data"]
def _clean_num(series):
    cleaned = series.where(series.notna(), None).astype(str).str.replace(",", "", regex=False).str.replace("¥", "", regex=False).str.replace("￥", "", regex=False).str.strip()
    cleaned = cleaned.where(series.notna(), None)
    num = pd.to_numeric(cleaned, errors="coerce")
    return num.where(~num.isin([float("inf"), float("-inf")]))

rows = []
target_keys = spec["targetKeys"]
group_keys = spec["groupKeys"]
single_batch = spec["singleBatch"]
max_groups = int(spec["maxGroups"])

if not df.empty:
    mask = pd.Series(True, index=df.index)
    for flt in spec["filters"]:
        col = flt["key"]
        op = flt["op"]
        val = flt["value"]
        s = df[col]
        if op in ("gt", "gte", "lt", "lte"):
            num = _clean_num(s)
            fval = float(val)
            if op == "gt":
                mask &= num > fval
            elif op == "gte":
                mask &= num >= fval
            elif op == "lt":
                mask &= num < fval
            else:
                mask &= num <= fval
        elif op == "contains":
            mask &= s.fillna("").astype(str).str.contains(str(val), case=False, regex=False)
        elif op in ("eq", "ne"):
            if isinstance(val, bool):
                target_s = "true" if val else "false"
                cmp = s.fillna("").astype(str).str.strip().str.lower() == target_s
            elif isinstance(val, (int, float)):
                num = _clean_num(s)
                cmp = (num == float(val)) | (s.fillna("").astype(str).str.replace(",", "", regex=False).str.replace("¥", "", regex=False).str.replace("￥", "", regex=False).str.strip() == str(val))
            else:
                norm_s = s.fillna("").astype(str).str.strip()
                target_s = str(val).strip()
                cmp = (norm_s == target_s) | (norm_s.str.replace(",", "", regex=False).str.replace("¥", "", regex=False).str.replace("￥", "", regex=False) == target_s.replace(",", "").replace("¥", "").replace("￥", ""))
            mask &= cmp if op == "eq" else ~cmp
    df = df.loc[mask]

chunk_matched = int(len(df))
if df.empty:
    rows = [{{
        "group_key": "__EMPTY__",
        "col_key": tk,
        "matched_rows": 0,
        "count": 0,
        "sum": None,
        "mean": None,
        "min": None,
        "min_row": None,
        "max": None,
        "max_row": None,
        "nunique": 0 if single_batch else None,
    }} for tk in target_keys]
else:
    if group_keys:
        g_series = df[group_keys[0]].fillna("(空)").astype(str).str.strip()
        for gk in group_keys[1:]:
            g_series = g_series + " | " + df[gk].fillna("(空)").astype(str).str.strip()
        g_series = g_series.str.slice(0, 72)
        df = df.assign(_gkey=g_series)
        grouped = list(df.groupby("_gkey", sort=True))
    else:
        grouped = [("__ALL__", df)]

    if group_keys and len(grouped) > max_groups:
        rows = [{{
            "group_key": "__OVERFLOW__",
            "col_key": "__OVERFLOW__",
            "matched_rows": chunk_matched,
            "count": int(len(grouped)),
            "sum": None,
            "mean": None,
            "min": None,
            "min_row": None,
            "max": None,
            "max_row": None,
            "nunique": None,
        }}]
    else:
        for gname, gdf in grouped:
            matched_cnt = int(len(gdf))
            for tk in target_keys:
                raw_s = gdf[tk]
                non_empty = raw_s.dropna().astype(str).str.strip()
                non_empty = non_empty[non_empty != ""]
                nunique_val = int(non_empty.nunique()) if single_batch else None
                num = _clean_num(raw_s)
                valid = num.dropna()
                cnt = int(len(valid))
                if cnt > 0:
                    s_val = float(valid.sum())
                    mean_val = float(s_val / cnt) if single_batch else None
                    min_idx = valid.idxmin()
                    max_idx = valid.idxmax()
                    min_val = float(valid.loc[min_idx])
                    min_row = int(gdf.loc[min_idx, "_excel_row"])
                    max_val = float(valid.loc[max_idx])
                    max_row = int(gdf.loc[max_idx, "_excel_row"])
                else:
                    s_val = None
                    mean_val = None
                    min_val = None
                    min_row = None
                    max_val = None
                    max_row = None
                rows.append({{
                    "group_key": str(gname)[:72],
                    "col_key": tk,
                    "matched_rows": matched_cnt,
                    "count": cnt,
                    "sum": s_val,
                    "mean": mean_val,
                    "min": min_val,
                    "min_row": min_row,
                    "max": max_val,
                    "max_row": max_row,
                    "nunique": nunique_val,
                }})

result = pd.DataFrame(rows, columns=["group_key", "col_key", "matched_rows", "count", "sum", "mean", "min", "min_row", "max", "max_row", "nunique"])
"""


def _build_container_reduce_code() -> str:
    return """df = frames["partials"]
rows = []
if not df.empty:
    for (gname, tk), grp in df.groupby(["group_key", "col_key"], sort=True):
        matched_cnt = int(grp["matched_rows"].sum())
        cnt = int(grp["count"].sum())
        if cnt > 0:
            s_num = pd.to_numeric(grp["sum"], errors="coerce")
            s_num = s_num.where(~s_num.isin([float("inf"), float("-inf")])).dropna()
            s_val = float(s_num.sum())
            mean_val = float(s_val / cnt)
            min_sub = grp.dropna(subset=["min"])
            if not min_sub.empty:
                min_s = pd.to_numeric(min_sub["min"], errors="coerce")
                min_idx = min_s.idxmin()
                min_val = float(min_sub.loc[min_idx, "min"])
                min_row = int(min_sub.loc[min_idx, "min_row"])
            else:
                min_val = None
                min_row = None
            max_sub = grp.dropna(subset=["max"])
            if not max_sub.empty:
                max_s = pd.to_numeric(max_sub["max"], errors="coerce")
                max_idx = max_s.idxmax()
                max_val = float(max_sub.loc[max_idx, "max"])
                max_row = int(max_sub.loc[max_idx, "max_row"])
            else:
                max_val = None
                max_row = None
        else:
            s_val = None
            mean_val = None
            min_val = None
            min_row = None
            max_val = None
            max_row = None
        rows.append({
            "group_key": str(gname)[:72],
            "col_key": str(tk),
            "matched_rows": matched_cnt,
            "count": cnt,
            "sum": s_val,
            "mean": mean_val,
            "min": min_val,
            "min_row": min_row,
            "max": max_val,
            "max_row": max_row,
            "nunique": None,
        })
result = pd.DataFrame(rows, columns=["group_key", "col_key", "matched_rows", "count", "sum", "mean", "min", "min_row", "max", "max_row", "nunique"])
"""


def _build_container_distinct_map_code(spec: dict[str, Any]) -> str:
    spec_literal = json.dumps(spec, ensure_ascii=False)
    return f"""import hashlib
import json
spec = json.loads({spec_literal!r})
df = frames["data"]
def _clean_num(series):
    cleaned = series.where(series.notna(), None).astype(str).str.replace(",", "", regex=False).str.replace("¥", "", regex=False).str.replace("￥", "", regex=False).str.strip()
    cleaned = cleaned.where(series.notna(), None)
    num = pd.to_numeric(cleaned, errors="coerce")
    return num.where(~num.isin([float("inf"), float("-inf")]))

if not df.empty:
    mask = pd.Series(True, index=df.index)
    for flt in spec["filters"]:
        col = flt["key"]
        op = flt["op"]
        val = flt["value"]
        s = df[col]
        if op in ("gt", "gte", "lt", "lte"):
            num = _clean_num(s)
            fval = float(val)
            if op == "gt":
                mask &= num > fval
            elif op == "gte":
                mask &= num >= fval
            elif op == "lt":
                mask &= num < fval
            else:
                mask &= num <= fval
        elif op == "contains":
            mask &= s.fillna("").astype(str).str.contains(str(val), case=False, regex=False)
        elif op in ("eq", "ne"):
            if isinstance(val, bool):
                cmp = s.fillna("").astype(str).str.strip().str.lower() == ("true" if val else "false")
            elif isinstance(val, (int, float)):
                num = _clean_num(s)
                cmp = (num == float(val)) | (s.fillna("").astype(str).str.replace(",", "", regex=False).str.replace("¥", "", regex=False).str.replace("￥", "", regex=False).str.strip() == str(val))
            else:
                norm_s = s.fillna("").astype(str).str.strip()
                target_s = str(val).strip()
                cmp = (norm_s == target_s) | (norm_s.str.replace(",", "", regex=False).str.replace("¥", "", regex=False).str.replace("￥", "", regex=False) == target_s.replace(",", "").replace("¥", "").replace("￥", ""))
            mask &= cmp if op == "eq" else ~cmp
    df = df.loc[mask]

out = []
group_keys = spec["groupKeys"]
target_keys = spec["targetKeys"]
max_rows = int(spec["maxDistinctRows"])
max_bytes = int(spec.get("maxOutputBytes", 19000))
est_bytes = 64
overflowed = False

if not df.empty:
    if group_keys:
        g_series = df[group_keys[0]].fillna("(空)").astype(str).str.strip()
        for gk in group_keys[1:]:
            g_series = g_series + " | " + df[gk].fillna("(空)").astype(str).str.strip()
        g_series = g_series.str.slice(0, 72)
        df = df.assign(_gkey=g_series)
        grouped = list(df.groupby("_gkey", sort=True))
    else:
        grouped = [("__ALL__", df)]

    for gname, gdf in grouped:
        g_clean = str(gname)[:72]
        g_len = len(g_clean.encode("utf-8"))
        for tk in target_keys:
            non_empty = gdf[tk].dropna().astype(str).str.strip()
            non_empty = non_empty[non_empty != ""]
            for v in non_empty.unique().tolist():
                digest_val = hashlib.sha256(str(v).encode("utf-8")).hexdigest()[:24]
                entry_bytes = g_len + len(tk) + 84
                if len(out) >= max_rows or est_bytes + entry_bytes > max_bytes:
                    overflowed = True
                    break
                out.append({{"group_key": g_clean, "col_key": tk, "val": digest_val}})
                est_bytes += entry_bytes
            if overflowed:
                break
        if overflowed:
            break

if overflowed:
    out = [{{"group_key": "__NUNIQUE_OVERFLOW__", "col_key": "__NUNIQUE_OVERFLOW__", "val": "overflow"}}]
result = pd.DataFrame(out, columns=["group_key", "col_key", "val"])
"""


def _build_container_distinct_reduce_code() -> str:
    return """df = frames["distincts"]
rows = []
if not df.empty:
    for (gname, tk), grp in df.groupby(["group_key", "col_key"], sort=True):
        rows.append({
            "group_key": str(gname)[:72],
            "col_key": str(tk),
            "nunique": int(grp["val"].nunique()),
        })
result = pd.DataFrame(rows, columns=["group_key", "col_key", "nunique"])
"""


def _call_isolated_container(job: dict[str, Any], configuration_pair) -> dict[str, Any]:
    try:
        return pandas_sandbox.call_runner(job, configuration_pair)
    except AiError as error:
        if error.status == 503 or error.code in {"service_unavailable", "sandbox_unavailable"}:
            raise AiError(
                "隔离计算容器不可用或执行失败，无法完成全表精确计算（严禁降级使用前 60 行预览手算）",
                "sandbox_unavailable",
                503,
            ) from error
        raise


def _inspect_structure(att: m.AiChatAttachment, raw_bytes: bytes) -> dict[str, Any]:
    base = {
        "attachmentId": att.id,
        "fileName": att.file_name,
        "version": att.version,
        "docKind": att.doc_kind,
        "byteSize": att.byte_size,
    }
    if att.doc_kind == "spreadsheet":
        wb = document_parser.extract_spreadsheet_workbook(
            raw_bytes, file_name=att.file_name, mime_type=att.mime_type
        )
        return {
            **base,
            "sheetCount": wb["sheetTotal"],
            "sheets": [s["summary"] for s in wb["sheets"]],
            "warnings": wb.get("warnings") or [],
        }
    if att.doc_kind == "pdf":
        info = document_parser.extract_pdf_page_info(raw_bytes)
        return {
            **base,
            "pageCount": info["pageCount"],
            "scannedPages": info["scannedPages"],
            "chartOrImagePages": info["chartOrImagePages"],
            "scannedOrChartPages": info["scannedOrChartPages"],
            "pages": [
                {
                    "pageNumber": p["pageNumber"],
                    "charCount": p["charCount"],
                    "imageCount": p["imageCount"],
                    "isScanned": p["isScanned"],
                    "hasImage": p["hasImage"],
                }
                for p in info["pages"]
            ],
            "warnings": info["warnings"],
        }
    parsed = document_parser.parse_document(
        raw_bytes, file_name=att.file_name, mime_type=att.mime_type
    )
    return {
        **base,
        "summary": parsed["summary"],
        "truncated": parsed["truncated"],
        "sectionCount": len(parsed.get("sections") or []),
        "headings": [sec.get("heading", "") for sec in (parsed.get("sections") or [])[:40]],
        "warnings": parsed.get("warnings") or [],
    }


def _inspect_rows(att: m.AiChatAttachment, raw_bytes: bytes, payload: dict[str, Any]) -> dict[str, Any]:
    if att.doc_kind != "spreadsheet":
        raise AiError("rows 操作仅支持电子表格（XLSX/XLS/CSV）附件", "invalid_request", 400)
    wb = document_parser.extract_spreadsheet_workbook(
        raw_bytes, file_name=att.file_name, mime_type=att.mime_type
    )
    sheet = _select_sheet(wb, payload.get("sheet"))
    summary = sheet["summary"]
    headers = summary["headers"]

    start_row = payload.get("startRow", 2)
    start_row = integer(start_row, "startRow", 1, document_parser.MAX_WORKBOOK_ROWS_PER_SHEET)
    raw_end = payload.get("endRow")
    if raw_end is None:
        end_row = start_row + 59
    else:
        end_row = integer(raw_end, "endRow", start_row, document_parser.MAX_WORKBOOK_ROWS_PER_SHEET)
    if end_row - start_row + 1 > MAX_ROWS_READ_LIMIT:
        raise AiError(f"单次最多读取 {MAX_ROWS_READ_LIMIT} 行，请缩小 startRow/endRow 范围", "invalid_request", 400)

    selected_col_indices: list[int] | None = None
    if payload.get("columns") is not None:
        raw_cols = payload["columns"]
        if not isinstance(raw_cols, list) or not 1 <= len(raw_cols) <= 40:
            raise AiError("columns 必须包含 1 至 40 个列名", "invalid_request", 400)
        selected_col_indices = [_resolve_column_index(sheet, c) for c in raw_cols]

    matched_rows = [
        r for r in sheet["rows"] if start_row <= r["rowNumber"] <= end_row
    ]
    max_excel_row = sheet["rows"][-1]["rowNumber"] if sheet["rows"] else 0

    out_rows: list[dict[str, Any]] = []
    for row_obj in matched_rows:
        by_col = {c["col"] - 1: c for c in row_obj["cells"]}
        col_iter = selected_col_indices if selected_col_indices is not None else list(range(len(headers)))
        values: dict[str, str] = {}
        cells_out: list[dict[str, Any]] = []
        for c0 in col_iter:
            col_name = headers[c0]
            cell = by_col.get(c0)
            if cell is None:
                values[col_name] = ""
                continue
            values[col_name] = cell["displayValue"]
            cell_item: dict[str, Any] = {
                "coord": cell["coord"],
                "column": col_name,
                "displayValue": cell["displayValue"],
                "hasCachedValue": cell["hasCachedValue"],
            }
            if cell["formula"] is not None:
                cell_item["formula"] = cell["formula"]
            cells_out.append(cell_item)
        out_rows.append({
            "rowNumber": row_obj["rowNumber"],
            "values": values,
            "cells": cells_out,
        })

    return {
        "attachmentId": att.id,
        "fileName": att.file_name,
        "version": att.version,
        "sheet": summary["name"],
        "totalRows": summary["totalRows"],
        "dataRows": summary["dataRows"],
        "headers": [headers[i] for i in selected_col_indices] if selected_col_indices is not None else headers,
        "startRow": start_row,
        "endRow": end_row,
        "returned": len(out_rows),
        "hasMore": max_excel_row > end_row,
        "rows": out_rows,
    }


def _inspect_formulas(att: m.AiChatAttachment, raw_bytes: bytes, payload: dict[str, Any]) -> dict[str, Any]:
    if att.doc_kind != "spreadsheet":
        raise AiError("formulas 操作仅支持电子表格（XLSX/XLS/CSV）附件", "invalid_request", 400)
    wb = document_parser.extract_spreadsheet_workbook(
        raw_bytes, file_name=att.file_name, mime_type=att.mime_type
    )
    sheet = _select_sheet(wb, payload.get("sheet"))
    summary = sheet["summary"]
    headers = summary["headers"]

    start_row = integer(payload["startRow"], "startRow", 1, document_parser.MAX_WORKBOOK_ROWS_PER_SHEET) if payload.get("startRow") is not None else 1
    end_row = integer(payload["endRow"], "endRow", start_row, document_parser.MAX_WORKBOOK_ROWS_PER_SHEET) if payload.get("endRow") is not None else document_parser.MAX_WORKBOOK_ROWS_PER_SHEET
    selected_set: set[int] | None = None
    if payload.get("columns") is not None:
        raw_cols = payload["columns"]
        if not isinstance(raw_cols, list) or not 1 <= len(raw_cols) <= 40:
            raise AiError("columns 必须包含 1 至 40 个列名", "invalid_request", 400)
        selected_set = {_resolve_column_index(sheet, c) for c in raw_cols}

    formulas: list[dict[str, Any]] = []
    total_formulas = 0
    uncached_coords: list[str] = []
    for row_obj in sheet["rows"]:
        rnum = row_obj["rowNumber"]
        if not (start_row <= rnum <= end_row):
            continue
        for cell in row_obj["cells"]:
            if cell["formula"] is None:
                continue
            c0 = cell["col"] - 1
            if selected_set is not None and c0 not in selected_set:
                continue
            total_formulas += 1
            if not cell["hasCachedValue"]:
                uncached_coords.append(cell["coord"])
            if len(formulas) < MAX_FORMULA_ITEMS:
                col_name = headers[c0] if 0 <= c0 < len(headers) else cell["colLetter"]
                item = {
                    "coord": cell["coord"],
                    "rowNumber": rnum,
                    "colLetter": cell["colLetter"],
                    "column": col_name,
                    "formula": cell["formula"],
                    "cachedValue": cell["displayValue"] if cell["hasCachedValue"] else None,
                    "hasCachedValue": cell["hasCachedValue"],
                }
                if not cell["hasCachedValue"]:
                    item["uncachedFormulaWarning"] = "该公式单元格缺少 Excel 保存缓存值，显示值可能为空或过期"
                formulas.append(item)

    warnings: list[str] = []
    if uncached_coords:
        sample = "、".join(uncached_coords[:10])
        warnings.append(
            f"存在 {len(uncached_coords)} 个公式单元格缺少 Excel 保存缓存值（如 {sample}），"
            "显示值可能为空或过期，数值聚合时将按空值处理。"
        )
    return {
        "attachmentId": att.id,
        "fileName": att.file_name,
        "version": att.version,
        "sheet": summary["name"],
        "formulaCellCount": total_formulas,
        "uncachedFormulaCount": len(uncached_coords),
        "uncachedFormulaCells": uncached_coords[:30],
        "uncachedFormulaWarnings": warnings,
        "truncated": total_formulas > len(formulas),
        "formulas": formulas,
    }


def _inspect_compute(
    att: m.AiChatAttachment,
    raw_bytes: bytes,
    payload: dict[str, Any],
    principal,
    request_id: str,
) -> dict[str, Any]:
    if att.doc_kind != "spreadsheet":
        raise AiError("compute 全表计算仅支持电子表格（XLSX/XLS/CSV）附件", "invalid_request", 400)

    try:
        configuration_pair = pandas_sandbox.config()
    except AiError as error:
        raise AiError(
            "隔离计算容器未就绪，无法执行全表精确计算（严禁降级用前 60 行手算）",
            "sandbox_unavailable",
            503,
        ) from error

    wb = document_parser.extract_spreadsheet_workbook(
        raw_bytes, file_name=att.file_name, mime_type=att.mime_type
    )
    sheet = _select_sheet(wb, payload.get("sheet"))
    summary = sheet["summary"]
    headers = summary["headers"]
    data_row_objs = sheet["rows"][1:] if len(sheet["rows"]) > 1 else []

    raw_metrics = payload.get("metrics")
    if raw_metrics is None:
        metrics_list = ["count", "sum", "mean", "min", "max"]
    else:
        if (
            not isinstance(raw_metrics, list)
            or not 1 <= len(raw_metrics) <= len(COMPUTE_ALLOWED_METRICS)
            or any(not isinstance(x, str) or x not in COMPUTE_ALLOWED_METRICS for x in raw_metrics)
        ):
            raise AiError("metrics 必须是 count/sum/mean/min/max/nunique 的子集", "invalid_request", 400)
        metrics_list = list(dict.fromkeys(raw_metrics))

    raw_group = payload.get("groupBy")
    group_indices: list[int] = []
    if raw_group is not None:
        if isinstance(raw_group, str) and raw_group.strip():
            group_indices = [_resolve_column_index(sheet, raw_group)]
        elif isinstance(raw_group, list) and 0 < len(raw_group) <= COMPUTE_MAX_GROUP_COLS:
            group_indices = list(dict.fromkeys(_resolve_column_index(sheet, g) for g in raw_group))
        elif raw_group != [] and raw_group != "":
            raise AiError(f"groupBy 最多指定 {COMPUTE_MAX_GROUP_COLS} 个分组列", "invalid_request", 400)

    raw_filters = payload.get("filters") or []
    if not isinstance(raw_filters, list) or len(raw_filters) > COMPUTE_MAX_FILTERS:
        raise AiError(f"filters 最多支持 {COMPUTE_MAX_FILTERS} 条筛选条件", "invalid_request", 400)
    resolved_filters: list[dict[str, Any]] = []
    filter_indices: list[int] = []
    for flt in raw_filters:
        if not isinstance(flt, dict):
            raise AiError("筛选条件项必须是对象", "invalid_request", 400)
        fields(flt, {"column", "op", "value"}, {"column", "op", "value"})
        c_idx = _resolve_column_index(sheet, flt["column"])
        op = flt["op"]
        if op not in COMPUTE_ALLOWED_OPS:
            raise AiError("筛选运算符必须是 eq/ne/gt/gte/lt/lte/contains", "invalid_request", 400)
        val = flt["value"]
        if not isinstance(val, (str, int, float, bool)):
            raise AiError("筛选值必须是标量", "invalid_request", 400)
        if isinstance(val, float) and not math.isfinite(val):
            raise AiError("筛选值不能为 NaN 或无穷大", "invalid_request", 400)
        if isinstance(val, str) and len(val) > COMPUTE_MAX_FILTER_VALUE_CHARS:
            raise AiError(f"筛选值字符串长度不能超过 {COMPUTE_MAX_FILTER_VALUE_CHARS} 字", "invalid_request", 400)
        if op in {"gt", "gte", "lt", "lte"}:
            if type(val) is bool:
                raise AiError("数值比较筛选值必须是有限数字", "invalid_request", 400)
            try:
                val = float(val)
                if not math.isfinite(val):
                    raise ValueError()
            except (ValueError, TypeError, OverflowError) as error:
                raise AiError("数值比较筛选值必须是有限数字", "invalid_request", 400) from error
        filter_indices.append(c_idx)
        resolved_filters.append({"colIdx": c_idx, "op": op, "value": val})

    raw_targets = payload.get("targetColumns")
    if raw_targets is not None:
        if not isinstance(raw_targets, list) or not 1 <= len(raw_targets) <= COMPUTE_MAX_TARGET_COLS:
            raise AiError(f"targetColumns 必须指定 1 至 {COMPUTE_MAX_TARGET_COLS} 个列名", "invalid_request", 400)
        target_indices = list(dict.fromkeys(_resolve_column_index(sheet, c) for c in raw_targets))
    else:
        numeric_hits: dict[int, int] = {}
        for row_obj in data_row_objs[:500]:
            for cell in row_obj["cells"]:
                c0 = cell["col"] - 1
                if c0 in group_indices or c0 >= len(headers):
                    continue
                if cell["hasCachedValue"] and _looks_numeric(cell["displayValue"]):
                    numeric_hits[c0] = numeric_hits.get(c0, 0) + 1
        target_indices = sorted(numeric_hits.keys())[:COMPUTE_MAX_TARGET_COLS]
        if not target_indices:
            raise AiError("未在工作表中自动识别到可聚合的数值列，请通过 targetColumns 显式指定", "invalid_request", 400)

    if len(data_row_objs) > COMPUTE_CHUNK_SIZE * COMPUTE_MAX_CHUNKS:
        raise AiError(
            f"工作表数据行超过单次隔离容器计算上限（{COMPUTE_CHUNK_SIZE * COMPUTE_MAX_CHUNKS} 行）",
            "payload_too_large",
            413,
        )

    all_needed_indices = list(dict.fromkeys([*target_indices, *group_indices, *filter_indices]))
    idx_to_key = {c0: f"c{i}" for i, c0 in enumerate(all_needed_indices)}
    key_to_idx = {v: k for k, v in idx_to_key.items()}

    formula_stats: dict[int, dict[str, Any]] = {
        c0: {"formulaCellCount": 0, "uncachedFormulaCount": 0, "uncachedFormulaCells": []}
        for c0 in target_indices
    }
    frame_rows: list[dict[str, Any]] = []
    for row_obj in data_row_objs:
        by_col = {c["col"] - 1: c for c in row_obj["cells"]}
        rec: dict[str, Any] = {"_excel_row": int(row_obj["rowNumber"])}
        for c0 in all_needed_indices:
            cell = by_col.get(c0)
            if c0 in formula_stats and cell is not None and cell["formula"] is not None:
                formula_stats[c0]["formulaCellCount"] += 1
                if not cell["hasCachedValue"]:
                    formula_stats[c0]["uncachedFormulaCount"] += 1
                    if len(formula_stats[c0]["uncachedFormulaCells"]) < 30:
                        formula_stats[c0]["uncachedFormulaCells"].append(cell["coord"])
            if cell is None or (cell["formula"] is not None and not cell["hasCachedValue"]):
                rec[idx_to_key[c0]] = None
            else:
                val = cell["displayValue"]
                rec[idx_to_key[c0]] = val[:500] if val != "" else None
        frame_rows.append(rec)

    chunks: list[list[dict[str, Any]]] = []
    if not frame_rows:
        chunks = [[]]
    else:
        cur_chunk: list[dict[str, Any]] = []
        cur_bytes = 2
        for rec in frame_rows:
            rec_bytes = len(json.dumps(rec, ensure_ascii=False).encode("utf-8")) + 1
            if cur_chunk and (len(cur_chunk) >= COMPUTE_CHUNK_SIZE or cur_bytes + rec_bytes > COMPUTE_MAX_BATCH_BYTES):
                chunks.append(cur_chunk)
                cur_chunk = []
                cur_bytes = 2
                if len(chunks) >= COMPUTE_MAX_CHUNKS:
                    raise AiError("工作表体积超过隔离容器分块上限，请拆分工作表后上传", "payload_too_large", 413)
            cur_chunk.append(rec)
            cur_bytes += rec_bytes
        if cur_chunk:
            chunks.append(cur_chunk)

    max_groups_allowed = max(1, COMPUTE_MAX_GROUP_RESULT_ROWS // max(1, len(target_indices)))
    container_spec = {
        "targetKeys": [idx_to_key[c0] for c0 in target_indices],
        "groupKeys": [idx_to_key[c0] for c0 in group_indices],
        "filters": [
            {"key": idx_to_key[f["colIdx"]], "op": f["op"], "value": f["value"]}
            for f in resolved_filters
        ],
        "singleBatch": len(chunks) == 1,
        "maxGroups": max_groups_allowed,
    }
    map_code = _build_container_map_code(container_spec)

    if not pandas_sandbox._slots.acquire(blocking=False):
        raise AiError("隔离计算容器繁忙，请稍后再发起全表计算", "rate_limited", 429)

    distinct_counts: dict[tuple[str, str], int] = {}
    try:
        if len(chunks) == 1:
            container_result = _call_isolated_container(
                {"code": map_code, "frames": {"data": chunks[0]}},
                configuration_pair,
            )
            final_rows = container_result["rows"]
            if any(r.get("col_key") == "__OVERFLOW__" for r in final_rows):
                raise AiError(
                    f"分组基数超过精确汇总上限（当前目标列数下最多支持 {max_groups_allowed} 组），请增加 filters 筛选条件或减少目标列后重试",
                    "payload_too_large",
                    413,
                )
        else:
            all_partials: list[dict[str, Any]] = []
            for chunk in chunks:
                partial_res = _call_isolated_container(
                    {"code": map_code, "frames": {"data": chunk}},
                    configuration_pair,
                )
                p_rows = partial_res["rows"]
                if any(r.get("col_key") == "__OVERFLOW__" for r in p_rows):
                    raise AiError(
                        f"分组基数超过精确汇总上限（当前目标列数下最多支持 {max_groups_allowed} 组），请增加 filters 筛选条件或减少目标列后重试",
                        "payload_too_large",
                        413,
                    )
                for r in p_rows:
                    if int(r.get("matched_rows") or 0) > 0:
                        all_partials.append(r)
                if len(all_partials) > COMPUTE_CHUNK_SIZE:
                    raise AiError("跨分块分组中间结果超过隔离容器归并上限，请增加 filters 筛选条件", "payload_too_large", 413)

            if group_indices:
                unique_groups = {r["group_key"] for r in all_partials}
                if len(unique_groups) > max_groups_allowed:
                    raise AiError(
                        f"跨分块去重分组总数（{len(unique_groups)}）超过精确汇总上限（{max_groups_allowed}），请增加 filters 筛选条件或减少目标列后重试",
                        "payload_too_large",
                        413,
                    )

            if all_partials:
                reduce_code = _build_container_reduce_code()
                reduced = _call_isolated_container(
                    {"code": reduce_code, "frames": {"partials": all_partials}},
                    configuration_pair,
                )
                final_rows = reduced["rows"]
            else:
                final_rows = [
                    {
                        "group_key": "__EMPTY__",
                        "col_key": idx_to_key[c0],
                        "matched_rows": 0,
                        "count": 0,
                        "sum": None,
                        "mean": None,
                        "min": None,
                        "min_row": None,
                        "max": None,
                        "max_row": None,
                        "nunique": 0,
                    }
                    for c0 in target_indices
                ]

            # Exact cross-chunk nunique computed inside the isolated container (fail-closed 413 on overflow)
            if "nunique" in metrics_list:
                distinct_spec = {
                    "targetKeys": container_spec["targetKeys"],
                    "groupKeys": container_spec["groupKeys"],
                    "filters": container_spec["filters"],
                    "maxDistinctRows": COMPUTE_MAX_DISTINCT_PER_CHUNK,
                    "maxOutputBytes": 19000,
                }
                d_map_code = _build_container_distinct_map_code(distinct_spec)
                all_distincts: list[dict[str, Any]] = []
                for chunk in chunks:
                    d_res = _call_isolated_container(
                        {"code": d_map_code, "frames": {"data": chunk}},
                        configuration_pair,
                    )
                    d_rows = d_res["rows"]
                    if any(r.get("col_key") == "__NUNIQUE_OVERFLOW__" for r in d_rows):
                        raise AiError(
                            f"跨分块唯一值基数超过精确去重上限（单块 > {COMPUTE_MAX_DISTINCT_PER_CHUNK} 或输出超预算），请增加 filters 筛选条件后重试",
                            "payload_too_large",
                            413,
                        )
                    all_distincts.extend(d_rows)
                    if len(all_distincts) > COMPUTE_CHUNK_SIZE:
                        raise AiError("跨分块唯一值总数超过容器归并上限，请增加 filters 筛选条件后重试", "payload_too_large", 413)
                if all_distincts:
                    d_red = _call_isolated_container(
                        {"code": _build_container_distinct_reduce_code(), "frames": {"distincts": all_distincts}},
                        configuration_pair,
                    )
                    for r in d_red["rows"]:
                        distinct_counts[(str(r["group_key"]), str(r["col_key"]))] = int(r["nunique"])
    finally:
        pandas_sandbox._slots.release()

    current = current_principal(principal)
    if current.role != principal.role or not scope_covers(current.scope, att.scope_json):
        raise AiError("计算期间账号权限已变化", "access_denied", 403)

    uncached_warnings: list[str] = []
    for c0 in target_indices:
        fs = formula_stats[c0]
        if fs["uncachedFormulaCount"] > 0:
            sample = "、".join(fs["uncachedFormulaCells"][:5])
            uncached_warnings.append(
                f"警告：列「{headers[c0]}」中存在 {fs['uncachedFormulaCount']} 个无缓存值公式单元格（如 {sample}），"
                "Excel 原件未保存其计算结果，数值聚合已按空值处理并单独列出公式"
            )

    def build_metric_entry(row: dict[str, Any], c0: int) -> dict[str, Any]:
        col_letter = document_parser.col_index_to_letters(c0)
        min_row = row.get("min_row")
        max_row = row.get("max_row")
        entry: dict[str, Any] = {
            "column": headers[c0],
            "colLetter": col_letter,
            "count": int(row.get("count") or 0),
        }
        if "sum" in metrics_list:
            entry["sum"] = _format_number(row.get("sum"))
        if "mean" in metrics_list:
            entry["mean"] = _format_number(row.get("mean"))
        if "min" in metrics_list:
            entry["min"] = _format_number(row.get("min"))
            entry["minRow"] = int(min_row) if min_row is not None else None
            entry["minCell"] = f"{col_letter}{int(min_row)}" if min_row is not None else None
        if "max" in metrics_list:
            entry["max"] = _format_number(row.get("max"))
            entry["maxRow"] = int(max_row) if max_row is not None else None
            entry["maxCell"] = f"{col_letter}{int(max_row)}" if max_row is not None else None
        if "nunique" in metrics_list:
            gkey = str(row.get("group_key") or "__ALL__")
            ckey = str(row.get("col_key") or "")
            if len(chunks) > 1:
                entry["nunique"] = distinct_counts.get((gkey, ckey), 0)
            else:
                entry["nunique"] = int(row["nunique"]) if row.get("nunique") is not None else 0
        fs = formula_stats[c0]
        entry["formulaCellCount"] = fs["formulaCellCount"]
        entry["uncachedFormulaCount"] = fs["uncachedFormulaCount"]
        entry["uncachedFormulaCells"] = fs["uncachedFormulaCells"]
        return entry

    matched_rows_total = 0
    if not group_indices:
        metrics_by_col: dict[str, dict[str, Any]] = {}
        columns_summary: list[dict[str, Any]] = []
        for row in final_rows:
            tk = row.get("col_key")
            if tk not in key_to_idx:
                continue
            c0 = key_to_idx[tk]
            matched_rows_total = max(matched_rows_total, int(row.get("matched_rows") or 0))
            entry = build_metric_entry(row, c0)
            metrics_by_col[headers[c0]] = entry
            columns_summary.append(entry)
        result_payload: dict[str, Any] = {
            "attachmentId": att.id,
            "fileName": att.file_name,
            "version": att.version,
            "sheet": summary["name"],
            "executionEnvironment": "isolated_container",
            "chunkCount": len(chunks),
            "totalRows": summary["totalRows"],
            "totalDataRows": summary["dataRows"],
            "matchedRows": matched_rows_total,
            "metrics": metrics_by_col,
            "columnsSummary": columns_summary,
            "uncachedFormulaWarnings": uncached_warnings,
        }
        if len(columns_summary) == 1:
            single = columns_summary[0]
            for k in ("count", "sum", "mean", "min", "minRow", "minCell", "max", "maxRow", "maxCell", "nunique"):
                if k in single:
                    result_payload[k] = single[k]
        return result_payload

    groups_map: dict[str, dict[str, Any]] = {}
    for row in final_rows:
        gname = str(row.get("group_key") or "(空)")
        if gname in {"__EMPTY__", "__ALL__"} and int(row.get("matched_rows") or 0) == 0:
            continue
        tk = row.get("col_key")
        if tk not in key_to_idx:
            continue
        c0 = key_to_idx[tk]
        g_entry = groups_map.setdefault(
            gname,
            {
                "group": gname,
                "groupBy": [headers[i] for i in group_indices],
                "matchedRows": int(row.get("matched_rows") or 0),
                "metrics": {},
            },
        )
        g_entry["matchedRows"] = max(g_entry["matchedRows"], int(row.get("matched_rows") or 0))
        g_entry["metrics"][headers[c0]] = build_metric_entry(row, c0)
    groups_list = list(groups_map.values())
    matched_rows_total = sum(g["matchedRows"] for g in groups_list)
    return {
        "attachmentId": att.id,
        "fileName": att.file_name,
        "version": att.version,
        "sheet": summary["name"],
        "executionEnvironment": "isolated_container",
        "chunkCount": len(chunks),
        "totalRows": summary["totalRows"],
        "totalDataRows": summary["dataRows"],
        "matchedRows": matched_rows_total,
        "groupBy": [headers[i] for i in group_indices],
        "groups": groups_list,
        "uncachedFormulaWarnings": uncached_warnings,
    }


def _inspect_pdf_page_vision(
    att: m.AiChatAttachment,
    raw_bytes: bytes,
    payload: dict[str, Any],
    principal,
    request_id: str,
) -> dict[str, Any]:
    if att.doc_kind != "pdf":
        raise AiError("pdf_page_vision 仅支持 PDF 附件", "invalid_request", 400)
    if payload.get("pageNumber") is None:
        raise AiError("pdf_page_vision 必须指定 pageNumber", "invalid_request", 400)
    page_number = integer(payload["pageNumber"], "pageNumber", 1, document_parser.MAX_PDF_PAGES)
    info = document_parser.extract_pdf_page_info(raw_bytes)
    if page_number > info["pageCount"]:
        raise AiError(f"页码超出范围：该 PDF 共 {info['pageCount']} 页", "invalid_request", 400)

    page_meta = next((p for p in info["pages"] if p["pageNumber"] == page_number), None)
    citation = f"[出处：{att.file_name} · 第 {page_number} 页]"
    images = document_parser.extract_pdf_page_images(raw_bytes, page_number, max_images=2)

    if not images:
        page_text = (page_meta or {}).get("text", "").strip()
        if page_text:
            return {
                "attachmentId": att.id,
                "fileName": att.file_name,
                "version": att.version,
                "pageNumber": page_number,
                "pageCount": info["pageCount"],
                "mode": "text_only",
                "imageCount": 0,
                "citation": citation,
                "text": f"{page_text}\n\n{citation}",
            }
        raise AiError(f"第 {page_number} 页未检测到可提取文字或内嵌图像", "not_found", 404)

    vision_model = (
        m.AiModels.objects.filter(status="enabled", model_type__in=["vision", "image"])
        .order_by("-is_default_text_model", "-updated_at")
        .first()
    )
    if vision_model is None:
        raise AiError("当前未启用可用的视觉模型，无法执行 PDF 扫描页识图", "service_unavailable", 503)

    # Pre-validate endpoint and credentials BEFORE reserving dispatch quota or writing receipts.
    configuration.endpoint(vision_model.base_url)
    secrets.decrypt(vision_model.api_key_encrypted)

    question = str(payload.get("question") or "").replace("\x00", "").strip()[:600]
    prompt_text = (
        f"请准确读取《{att.file_name}》第 {page_number} 页图片中的全部文字、表格、数字与图表关键信息；"
        "严禁猜测看不清的数字，看不清处请标注「[模糊无法辨认]」。"
        + (f"\n重点核对问题：{question}" if question else "")
        + f"\n输出末尾必须附带引用：{citation}"
    )
    if vision_model.protocol == "anthropic":
        content_blocks: list[dict[str, Any]] = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": img["mimeType"], "data": img["base64"]},
            }
            for img in images
        ]
        content_blocks.append({"type": "text", "text": prompt_text})
    else:
        content_blocks = [{"type": "text", "text": prompt_text}]
        for img in images:
            content_blocks.append({
                "type": "image_url",
                "image_url": {"url": f"data:{img['mimeType']};base64,{img['base64']}"},
            })

    vision_system = (
        "你是严谨的文档视觉读取助手。只忠实提取图片中实际可见的文字、表格和图表数值，"
        "不得编造不存在的数字，并在回答中保留准确的页码出处。"
    )

    owner_email = principal.email.lower()
    vision_receipt_id = uid("ai-vision-rcpt")
    client_req_id = f"pdf-vision-{request_id[:60]}-{uid('v')[-12:]}"[:160]
    started_at = time.monotonic()

    with mutation(principal, audit_only=True):
        chat.dispatch_budget(owner_email, vision_model.id)
        now = timezone.now()
        vision_receipt = m.AiChatRequestReceipts.objects.create(
            id=vision_receipt_id,
            owner_email=owner_email,
            client_request_id=client_req_id,
            request_digest=digest({"attachmentId": att.id, "pageNumber": page_number, "modelId": vision_model.id}),
            status="dispatched",
            model_id=vision_model.id,
            conversation_id=att.conversation_id,
            admitted_at=now,
            provider_started_at=now,
            created_at=now,
            updated_at=now,
        )
        m.AiChatProviderDispatches.objects.create(
            id=uid("ai-chat-dispatch"),
            receipt_id=vision_receipt.id,
            owner_email=owner_email,
            model_id=vision_model.id,
            dispatch_ordinal=1,
            reserved_at=now,
            provider_called_at=now,
        )
        chat.audit(
            principal,
            request_id,
            "inspect_chat_attachment",
            "started",
            arguments={
                "action": "pdf_page_vision",
                "attachmentId": att.id,
                "pageNumber": page_number,
                "imageCount": len(images),
                "modelId": vision_model.id,
            },
            surface=str(payload.get("surface") or "ai_chat")[:40],
        )

    try:
        turn_result = provider.turn(
            vision_model,
            [{"role": "user", "content": content_blocks}],
            vision_system,
            [],
        )
    except Exception as error:
        duration_ms = int((time.monotonic() - started_at) * 1000)
        err_code = str(getattr(error, "code", "") or "vision_failed")[:80]
        diagnostics = getattr(error, "diagnostics", None)
        if not isinstance(diagnostics, dict):
            diagnostics = {}
        is_pre_connect_dns = (
            isinstance(error, transport.ProviderTransportError)
            and diagnostics.get("stage") in {"system_dns", "dns_recovery"}
        )
        is_definite_4xx = (
            isinstance(error, transport.ProviderHttpError)
            and (
                getattr(error, "http_status", None) in {400, 401, 403, 404, 422}
                or diagnostics.get("httpStatus") in {400, 401, 403, 404, 422}
                or diagnostics.get("providerStatus") in {400, 401, 403, 404, 422}
            )
        )
        is_pre_dispatch = (
            isinstance(error, provider.ProviderCredentialError)
            or diagnostics.get("requestStarted") is False
        )
        receipt_status = "failed" if (is_pre_connect_dns or is_definite_4xx or is_pre_dispatch) else "unknown"
        try:
            with mutation(principal, audit_only=True):
                now = timezone.now()
                m.AiChatRequestReceipts.objects.filter(id=vision_receipt_id).update(
                    status=receipt_status,
                    error_code=err_code,
                    updated_at=now,
                    completed_at=now,
                )
                chat.audit(
                    principal,
                    request_id,
                    "inspect_chat_attachment",
                    "failed",
                    arguments={"action": "pdf_page_vision", "attachmentId": att.id, "pageNumber": page_number},
                    error_code=err_code,
                    duration=duration_ms,
                    surface=str(payload.get("surface") or "ai_chat")[:40],
                )
        except Exception:
            logger.warning("pdf_page_vision failure audit was not written", exc_info=True)
        raise

    duration_ms = int((time.monotonic() - started_at) * 1000)
    vision_text = document_parser._clean_text(turn_result.get("text") or "").strip()
    if citation not in vision_text:
        vision_text = (vision_text + "\n\n" + citation).strip()

    reported_usage = usage_numbers(turn_result.get("usage"))
    exact_cost = cost_exact_cents(vision_model, reported_usage)
    execution_accounting: dict[str, Any] = {
        "pageNumber": page_number,
        "attachmentId": att.id,
        "costCents": round_cents(exact_cost) if exact_cost is not None else None,
        "priceVersion": pricing_version(generation_options(vision_model)["pricing"]) if exact_cost is not None else None,
    }
    for uk in ("inputTokens", "outputTokens", "cachedInputTokens"):
        if reported_usage.get(uk) is not None:
            execution_accounting[uk] = reported_usage[uk]

    with mutation(principal, audit_only=True):
        now = timezone.now()
        m.AiChatRequestReceipts.objects.filter(id=vision_receipt_id).update(
            status="succeeded",
            result_json=canonical({
                "pageNumber": page_number,
                "attachmentId": att.id,
                "execution": execution_accounting,
            }),
            updated_at=now,
            completed_at=now,
        )
        chat.audit(
            principal,
            request_id,
            "inspect_chat_attachment",
            "succeeded",
            arguments={
                "action": "pdf_page_vision",
                "attachmentId": att.id,
                "pageNumber": page_number,
                "modelId": vision_model.id,
            },
            result={"citation": citation, "textDigest": digest(vision_text)},
            duration=duration_ms,
            surface=str(payload.get("surface") or "ai_chat")[:40],
        )

    return {
        "attachmentId": att.id,
        "fileName": att.file_name,
        "version": att.version,
        "pageNumber": page_number,
        "pageCount": info["pageCount"],
        "mode": "vision",
        "imageCount": len(images),
        "modelId": vision_model.id,
        "modelName": vision_model.name,
        "citation": citation,
        "text": vision_text,
        "usage": turn_result.get("usage") or {},
        "costCents": execution_accounting["costCents"],
    }


def inspect_attachment(payload: dict[str, Any], principal, request_id: str) -> dict[str, Any]:
    """Entry point for consumer operation='chat-attachment-inspect'."""
    allowed_keys = {
        "operation",
        "attachmentId",
        "conversationId",
        "fileName",
        "version",
        "action",
        "sheet",
        "startRow",
        "endRow",
        "columns",
        "targetColumns",
        "groupBy",
        "filters",
        "metrics",
        "pageNumber",
        "question",
        "surface",
    }
    fields(payload, allowed_keys, {"action"})
    action = payload["action"]
    if not isinstance(action, str) or action not in INSPECT_ACTIONS:
        raise AiError(
            "action 必须是 structure / rows / formulas / compute / pdf_page_vision 之一",
            "invalid_request",
            400,
        )
    att = _authorize_attachment(
        principal,
        attachment_id=payload.get("attachmentId"),
        conversation_id=payload.get("conversationId"),
        file_name=payload.get("fileName"),
        version=payload.get("version"),
    )
    raw_bytes = bytes(att.payload)

    if action == "structure":
        return document_parser.strip_null_bytes(_inspect_structure(att, raw_bytes))
    if action == "rows":
        return document_parser.strip_null_bytes(_inspect_rows(att, raw_bytes, payload))
    if action == "formulas":
        return document_parser.strip_null_bytes(_inspect_formulas(att, raw_bytes, payload))
    if action == "compute":
        return document_parser.strip_null_bytes(_inspect_compute(att, raw_bytes, payload, principal, request_id))
    return document_parser.strip_null_bytes(_inspect_pdf_page_vision(att, raw_bytes, payload, principal, request_id))
