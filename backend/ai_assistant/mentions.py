"""Django ai_reader internal '@' mention search across authorized AI-domain tables only.

Strictly adheres to PostgreSQL teruisi_ai_reader least-privilege grants:
- Only queries READ_TABLES (ai_projects, ai_project_files, ai_chat_attachments,
  ai_conversations, ai_conversation_scopes, ai_knowledge_documents, ai_knowledge_chunks).
- Never touches cross-domain tables (erp_product_master, netshop_rows, sales_order_lines);
  shop and cross-domain product aggregation is performed by the Worker route.
"""
from __future__ import annotations

import json
import re
from typing import Any

from django.db.models import Q
from django.utils import timezone

from . import models as m
from .policy import (
    AiError,
    current_principal,
    fields,
    identifier,
    integer,
    scope_covers,
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_ALLOWED_KINDS = frozenset({"all", "project", "file", "product"})


def _clean_str(value: str, limit: int = 120) -> str:
    return _CONTROL_RE.sub(" ", (value or "").replace("\x00", "")).strip()[:limit]


def _parse_limit(raw: Any) -> int:
    if raw is None or raw == "":
        return 12
    if isinstance(raw, str) and re.fullmatch(r"[1-9]\d{0,2}", raw.strip()):
        raw = int(raw.strip())
    return integer(raw, "limit", 1, 30)


def _attachment_subtitle(att: m.AiChatAttachment) -> str:
    try:
        summary = json.loads(att.summary_json or "{}")
    except (ValueError, TypeError):
        summary = {}
    parts = [f"对话附件 · v{att.version}"]
    if isinstance(summary, dict):
        if att.doc_kind == "spreadsheet":
            sheets = summary.get("sheets") or []
            if sheets:
                first = sheets[0]
                parts.append(f"{first.get('totalRows', 0)}行×{first.get('totalCols', 0)}列")
            elif summary.get("rowCount"):
                parts.append(f"共{summary['rowCount']}行")
        elif att.doc_kind == "pdf" and summary.get("pageCount"):
            parts.append(f"{summary['pageCount']}页")
        elif summary.get("summary"):
            parts.append(str(summary["summary"])[:40])
    return _clean_str(" · ".join(parts), 90)


def _merge_balanced_buckets(
    attachments: list[dict[str, Any]],
    projects: list[dict[str, Any]],
    files: list[dict[str, Any]],
    products: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """Allocate balanced quotas across categories while reserving priority slots for active attachments."""
    selected: list[dict[str, Any]] = []
    # Reserve up to 4 priority slots for current-conversation staged attachments
    att_take = min(len(attachments), min(4, limit))
    selected.extend(attachments[:att_take])
    att_rem = attachments[att_take:]

    remaining = limit - len(selected)
    if remaining <= 0:
        return selected[:limit]

    buckets = [b for b in (projects, files, products, att_rem) if b]
    if not buckets:
        return selected[:limit]

    # Balanced initial quota per non-empty bucket
    core_buckets = [b for b in (projects, files, products) if b]
    offsets = {id(b): 0 for b in buckets}
    if core_buckets:
        per_bucket = max(1, remaining // len(core_buckets))
        for b in core_buckets:
            take = min(len(b), per_bucket, limit - len(selected))
            if take > 0:
                selected.extend(b[:take])
                offsets[id(b)] = take

    # Backfill leftover capacity round-robin from remaining items
    while len(selected) < limit:
        progressed = False
        for b in buckets:
            idx = offsets[id(b)]
            if idx < len(b) and len(selected) < limit:
                selected.append(b[idx])
                offsets[id(b)] = idx + 1
                progressed = True
        if not progressed:
            break

    return selected[:limit]


def search_mentions(principal, params: dict[str, Any]) -> dict[str, Any]:
    """Search authorized projects, files/attachment versions, and unscoped KB products."""
    principal = current_principal(principal)
    fields(params, {"q", "kind", "conversationId", "limit"})

    raw_q = params.get("q") or ""
    if not isinstance(raw_q, str):
        raise AiError("搜索关键词必须是字符串", "invalid_request", 400)
    q = _clean_str(raw_q, 80)

    kind = params.get("kind") or "all"
    if not isinstance(kind, str) or kind not in _ALLOWED_KINDS:
        raise AiError("kind 必须是 all / project / file / product 之一", "invalid_request", 400)

    limit = _parse_limit(params.get("limit"))
    raw_conv_id = params.get("conversationId")
    conv_id = identifier(raw_conv_id, "conversationId") if isinstance(raw_conv_id, str) and raw_conv_id.strip() else None

    owner = principal.email.lower()
    is_scoped = principal.scope is not None
    now = timezone.now()

    attachments_bucket: list[dict[str, Any]] = []
    projects_bucket: list[dict[str, Any]] = []
    files_bucket: list[dict[str, Any]] = []
    products_bucket: list[dict[str, Any]] = []

    # 1. Owned active projects
    if kind in {"all", "project"}:
        proj_qs = m.AiProject.objects.filter(owner_email__iexact=owner, status="active")
        if q:
            proj_qs = proj_qs.filter(Q(name__icontains=q) | Q(description__icontains=q))
        for proj in proj_qs.order_by("-updated_at", "-id")[:limit]:
            label = _clean_str(proj.name, 80)
            projects_bucket.append({
                "id": f"project:{proj.id}",
                "kind": "project",
                "label": label,
                "insertText": f"@[项目:{label}] ",
                "subtitle": _clean_str(proj.description or "专题项目空间", 80),
                "refId": proj.id,
            })

    # 2. Files: conversation staged attachments (versioned), owned project files, unscoped KB docs
    if kind in {"all", "file"}:
        if conv_id is not None:
            conv = m.AiConversations.objects.filter(id=conv_id, created_by__iexact=owner).first()
            conv_alive = (
                conv is not None
                and (conv.ephemeral_expires_at is None or conv.ephemeral_expires_at > now)
            )
            conv_scope = (
                m.AiConversationScopes.objects.filter(conversation_id=conv_id).first()
                if conv_alive
                else None
            )
            stored_scope = conv_scope.scope_json if conv_scope is not None else "null"
            if conv_alive and scope_covers(principal.scope, stored_scope):
                att_qs = m.AiChatAttachment.objects.filter(
                    conversation_id=conv.id,
                    owner_email__iexact=owner,
                    expires_at__gt=now,
                )
                if q:
                    att_qs = att_qs.filter(file_name__icontains=q)
                for att in att_qs.order_by("-created_at", "-version", "-id")[:limit]:
                    if not scope_covers(principal.scope, att.scope_json):
                        continue
                    fname = _clean_str(att.file_name, 80)
                    ver = f"v{att.version}"
                    attachments_bucket.append({
                        "id": f"attachment:{att.id}",
                        "kind": "file",
                        "label": f"{fname} ({ver})",
                        "insertText": f"@[附件:{fname}#{ver}] ",
                        "subtitle": _attachment_subtitle(att),
                        "version": ver,
                        "refId": att.id,
                    })

        pf_qs = m.AiProjectFile.objects.select_related("project").filter(
            project__owner_email__iexact=owner,
            project__status="active",
        )
        if q:
            pf_qs = pf_qs.filter(Q(file_name__icontains=q) | Q(project__name__icontains=q))
        project_files = list(pf_qs.order_by("-created_at", "-id")[: limit * 2])
        name_totals: dict[tuple[str, str], int] = {}
        for pf in project_files:
            key = (pf.project_id, pf.file_name)
            name_totals[key] = name_totals.get(key, 0) + 1
        seen_counts: dict[tuple[str, str], int] = {}
        for pf in project_files:
            if len(files_bucket) >= limit:
                break
            key = (pf.project_id, pf.file_name)
            ver_num = name_totals[key] - seen_counts.get(key, 0)
            seen_counts[key] = seen_counts.get(key, 0) + 1
            fname = _clean_str(pf.file_name, 80)
            ver = f"v{max(1, ver_num)}"
            proj_name = _clean_str(pf.project.name, 40)
            summary_part = _clean_str(pf.parsed_summary, 40)
            sub = f"项目《{proj_name}》· {ver}" + (f" · {summary_part}" if summary_part else "")
            files_bucket.append({
                "id": f"project-file:{pf.id}",
                "kind": "file",
                "label": f"{fname} ({ver})",
                "insertText": f"@[项目文件:{fname}#{ver}] ",
                "subtitle": sub,
                "version": ver,
                "refId": pf.id,
            })

        if not is_scoped and len(files_bucket) < limit:
            kb_qs = m.AiKnowledgeDocument.objects.filter(status="active")
            if q:
                kb_qs = kb_qs.filter(
                    Q(title__icontains=q)
                    | Q(file_name__icontains=q)
                    | Q(brand__icontains=q)
                    | Q(category__icontains=q)
                )
            for doc in kb_qs.order_by("-updated_at", "-id")[:limit]:
                if len(files_bucket) >= limit:
                    break
                title = _clean_str(doc.title or doc.file_name, 80)
                ver = _clean_str(doc.version or "1.0", 20)
                ver_tag = ver if ver.lower().startswith("v") else f"v{ver}"
                meta_part = _clean_str(doc.brand or doc.category or doc.doc_kind, 40)
                files_bucket.append({
                    "id": f"kb-doc:{doc.id}",
                    "kind": "file",
                    "label": f"{title} ({ver_tag})",
                    "insertText": f"@[知识库:{title}#{ver_tag}] ",
                    "subtitle": f"产品知识库 · {meta_part} · {ver_tag}",
                    "version": ver_tag,
                    "refId": doc.id,
                })

    # 3. Products from global KB chunks: ONLY for unscoped principals
    if kind in {"all", "product"} and not is_scoped:
        chunk_qs = (
            m.AiKnowledgeChunk.objects.select_related("document")
            .filter(document__status="active")
            .filter(Q(product_code__gt="") | Q(sku_id__gt=""))
        )
        if q:
            chunk_qs = chunk_qs.filter(
                Q(product_code__icontains=q)
                | Q(sku_id__icontains=q)
                | Q(heading_path__icontains=q)
                | Q(brand__icontains=q)
                | Q(category__icontains=q)
            )
        seen_codes: set[str] = set()
        for chunk in chunk_qs.order_by("-updated_at", "-id")[: limit * 4]:
            if len(products_bucket) >= limit:
                break
            code = _clean_str(chunk.product_code or chunk.sku_id, 60)
            if not code:
                continue
            norm_code = code.lower()
            if norm_code in seen_codes:
                continue
            seen_codes.add(norm_code)
            sub_parts = [p for p in (_clean_str(chunk.brand, 30), _clean_str(chunk.category, 30), _clean_str(chunk.heading_path, 40)) if p]
            doc_ver = _clean_str(chunk.document.version or "1.0", 20)
            ver_tag = doc_ver if doc_ver.lower().startswith("v") else f"v{doc_ver}"
            products_bucket.append({
                "id": f"product:{code}",
                "kind": "product",
                "label": code,
                "insertText": f"@[商品:{code}] ",
                "subtitle": " · ".join(sub_parts) or "产品知识库型号",
                "version": ver_tag,
                "refId": chunk.id,
            })

    if kind == "all":
        items = _merge_balanced_buckets(
            attachments_bucket, projects_bucket, files_bucket, products_bucket, limit
        )
    elif kind == "project":
        items = projects_bucket[:limit]
    elif kind == "file":
        items = (attachments_bucket + files_bucket)[:limit]
    else:
        items = products_bucket[:limit]

    return {
        "items": items,
        "scoped": is_scoped,
    }
