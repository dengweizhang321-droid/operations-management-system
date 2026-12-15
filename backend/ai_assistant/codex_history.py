"""Bounded metadata-only history for files from the current Codex session generation."""
import re
from datetime import datetime

from django.core import signing
from django.db.models import Q

from . import pi_codex, pi_retirement, pi_service
from .pi_models import CodexArtifact, PiFile
from .policy import AiError, digest, fields, scope_filter, text


def listing(session_id, params, principal):
    session = pi_service.get_session(session_id, principal)
    if (pi_codex.engine_for(session) != "codex" or
            session.status == "frozen" and not pi_retirement.viewable(session, principal)):
        raise AiError("文件不在当前环境", "not_found", 404)
    return page(session, principal, params)


def page(session, principal, params):
    """Both the authorized detail view and the file search use this window."""
    from .codex_artifacts import file_record
    fields(params, {"q", "format", "cursor", "limit", "operationId"})
    operation = text(params.get("operationId", ""), "轮次编号", 128, empty=True)
    limit = pi_service.number(params.get("limit", 50), "limit", 1, 100)
    search = text(params.get("q", ""), "搜索词", 160, empty=True)
    suffix = text(params.get("format", ""), "格式", 16, empty=True).lower()
    if suffix and not re.fullmatch(r"\.?[a-z0-9]+", suffix):
        raise AiError("文件格式应为单个扩展名")
    suffix = suffix.removeprefix(".")

    # Bind the seek position to the authorized view. Reapplying scope_filter
    # below is mandatory even with a valid cursor. No raw search/identity in URLs.
    salt = "codex.file-history.v1." + digest([
        session.pk, session.generation, session.owner_email, principal.role, principal.scope, search, suffix, operation,
    ])
    cursor = params.get("cursor", "")
    if not isinstance(cursor, str) or len(cursor) > 512 or not cursor.isascii():
        raise AiError("文件游标格式无效")
    position = Q()
    if cursor:
        try:
            timestamp, key = signing.loads(cursor, salt=salt)
            before = datetime.fromisoformat(timestamp)
        except (signing.BadSignature, ValueError, TypeError) as exc:
            raise AiError("文件游标无效，请重新查询", "conflict", 409) from exc
        position = Q(created_at__lt=before) | Q(created_at=before, pk__lt=key)

    # Check live session identity and scope in both queries. Bound each source
    # separately so neither a long history nor a large binary increases memory.
    window = []
    sealed = CodexArtifact.objects.filter(scope_json=session.scope_json).exclude(validation_status="uploading")
    for rows in (PiFile.objects.defer("payload"), sealed):
        rows = rows.filter(position, session=session, owner_email=session.owner_email, generation=session.generation,
            session__generation=session.generation, session__owner_email=session.owner_email,
            session__actor_role=principal.role, session__scope_json=session.scope_json)
        if session.status != "frozen":
            rows = rows.exclude(session__status="frozen")
        rows = scope_filter(rows, principal)
        if operation:
            rows = rows.filter(operation_id=operation)
        if search:
            rows = rows.filter(file_name__icontains=search)
        if suffix:
            rows = rows.filter(file_name__iendswith="." + suffix)
        window.extend(rows.order_by("-created_at", "-pk")[:limit + 1])
    window.sort(key=lambda row: (row.created_at, row.pk), reverse=True)
    page = window[:limit]
    next_cursor = None
    if len(window) > limit:
        last = page[-1]
        next_cursor = signing.dumps([last.created_at.isoformat(), last.pk], salt=salt)
    return {"items": [file_record(row) for row in page], "nextCursor": next_cursor}
