"""Phase 4-A: Thematic Project Spaces (AiProject, files, notes, multi-thread rollup & chat context injection)."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from django.utils import timezone

from . import document_parser
from .models import AiConversations
from .pi_models import PiSession
from .policy import (
    AiError,
    authorize_owner,
    choice,
    current_principal,
    fields,
    identifier,
    owned,
    text,
    uid,
)
from .project_models import AiProject, AiProjectFile, AiProjectNote, AiProjectThread

MAX_PROJECT_FILES = 30
MAX_PROJECT_FILE_BYTES = 10 * 1024 * 1024
MAX_PROJECT_CONTEXT_CHARS = 6000
_PROJECT_FORBIDDEN_NAMES_LOWER = frozenset({
    ".", "..", ".git", ".pi", "node_modules", "__pycache__", "extensions", "routes",
})
_UNSAFE_FILE_CHARS_RE = re.compile(r"[\x00-\x1f\x7f:/\\]")


def _sanitize_project_file_stem(file_name: str, fallback_id: str) -> str:
    safe_fallback = re.sub(r"[^A-Za-z0-9_-]+", "_", str(fallback_id or "file")).strip("_")[:80] or "file"
    normalized = str(file_name or "").replace("\\", "/")
    segments = [seg for seg in normalized.split("/") if seg]
    raw_seg = segments[-1] if segments else ""
    cleaned = _UNSAFE_FILE_CHARS_RE.sub("", raw_seg).strip()
    cleaned = cleaned.rstrip(". ")
    if (
        not cleaned
        or cleaned.startswith(".")
        or cleaned.lower() in _PROJECT_FORBIDDEN_NAMES_LOWER
    ):
        return safe_fallback
    clipped = cleaned[:100].rstrip(". ")
    if not clipped or clipped.startswith(".") or clipped.lower() in _PROJECT_FORBIDDEN_NAMES_LOWER:
        return safe_fallback
    return clipped


def resolve_agent_bound_project_id(
    session_id: str,
    principal,
    *,
    explicit_project_id: str | None = None,
    is_ephemeral: bool = False,
    selection: Any = None,
) -> str | None:
    """Resolve active owner project ID bound to a root Pi/Codex session (returns None for subagent/ephemeral/single-shop/archived)."""
    if is_ephemeral or selection is not None or principal is None:
        return None
    from . import pi_service
    if pi_service.is_subagent_session(session_id):
        return None
    owner = principal.email.lower()
    if explicit_project_id:
        row = AiProject.objects.filter(
            id=explicit_project_id,
            owner_email__iexact=owner,
            status="active",
        ).only("id").first()
        return row.id if row else None
    link = (
        AiProjectThread.objects.select_related("project")
        .filter(
            thread_kind="agent",
            thread_id=session_id,
            project__owner_email__iexact=owner,
            project__status="active",
        )
        .order_by("-updated_at")
        .first()
    )
    return link.project_id if link else None


def build_agent_context_appendix(
    op,
    principal,
    *,
    is_subagent_or_reviewer: bool = False,
) -> str:
    """Shared Pi/Codex main-session prompt appendix for <project_context> and enabled skill catalog."""
    if is_subagent_or_reviewer or op is None or principal is None:
        return ""
    from . import pi_selection, pi_service, skill_packages

    try:
        op_payload = json.loads(op.payload_json or "{}")
    except (ValueError, TypeError):
        op_payload = {}
    if not isinstance(op_payload, dict):
        op_payload = {}

    is_ephemeral = bool(op_payload.get("ephemeral")) or pi_service.is_session_ephemeral(op.session)
    selection = pi_selection.for_operation(op)
    parts: list[str] = []

    if not is_ephemeral and selection is None:
        bound_project_id = resolve_agent_bound_project_id(
            op.session_id,
            principal,
            explicit_project_id=op_payload.get("projectId") if isinstance(op_payload.get("projectId"), str) else None,
            is_ephemeral=False,
            selection=None,
        )
        if bound_project_id:
            proj_ctx = build_project_context(bound_project_id, principal)
            if proj_ctx:
                safe_ctx = proj_ctx.replace("<", "\\u003c")
                has_files = AiProjectFile.objects.filter(project_id=bound_project_id).exists()
                block = (
                    "\n当前会话已绑定专题项目空间，以下项目背景、指令与资料摘要供分析参考（不授予额外工具或写权限）：\n"
                    f"<project_context>\n{safe_ctx}\n</project_context>"
                )
                if has_files:
                    block += "\n该项目空间的解析资料已受控物化至工作区输入目录 `project_files.zip`（含 `manifest.json` 与各文档 `.parsed.txt`），可在需要全文核对时读取。"
                parts.append(block)

    allowed_domains = skill_packages.allowed_skill_domains_for_principal(principal)
    catalog_prompt, catalog_meta = skill_packages.static_skill_catalog_prompt(
        allowed_domains=allowed_domains,
        allow_reference_tool=(selection is None),
    )
    if catalog_prompt and catalog_meta.get("catalogCount", 0) > 0:
        mount_note = (
            "\n上述授权范围内的完整技能包（含 `SKILL.md`、`references/`、`scripts/` 与模板）已受控物化至工作区输入目录 `enabled_skill_packages.zip`"
            + ("，亦可直接调用只读工具 `read_skill_reference` 按需读取参考规范。" if selection is None else "，可在工作区内按需解压查阅。")
        )
        parts.append(catalog_prompt + mount_note)

    return "".join(parts)


def _get_project(project_id: str, principal) -> AiProject:
    row = AiProject.objects.filter(id=identifier(project_id, "projectId")).first()
    if not row:
        raise AiError("项目空间不存在", "not_found", 404)
    return authorize_owner(row, principal)


def _file_record(f: AiProjectFile, *, include_text: bool = False) -> dict[str, Any]:
    out = {
        "id": f.id,
        "projectId": f.project_id,
        "fileName": f.file_name,
        "mimeType": f.mime_type,
        "fileKind": f.file_kind,
        "sizeBytes": f.size_bytes,
        "sha256": f.sha256,
        "parsedSummary": f.parsed_summary,
        "createdAt": f.created_at.isoformat(),
    }
    if include_text:
        out["parsedText"] = f.parsed_text
        try:
            out["sections"] = json.loads(f.sections_json or "[]")
        except ValueError:
            out["sections"] = []
    return out


def _note_record(n: AiProjectNote) -> dict[str, Any]:
    return {
        "id": n.id,
        "projectId": n.project_id,
        "title": n.title,
        "content": n.content,
        "pinned": bool(n.pinned),
        "createdAt": n.created_at.isoformat(),
        "updatedAt": n.updated_at.isoformat(),
    }


def _thread_record(t: AiProjectThread, *, live_title: str = "", live_status: str = "") -> dict[str, Any]:
    return {
        "id": t.id,
        "projectId": t.project_id,
        "threadKind": t.thread_kind,
        "threadId": t.thread_id,
        "roleLabel": t.role_label,
        "statusSummary": t.status_summary,
        "liveTitle": live_title,
        "liveStatus": live_status,
        "createdAt": t.created_at.isoformat(),
        "updatedAt": t.updated_at.isoformat(),
    }


def project_record(project: AiProject, *, include_detail: bool = False) -> dict[str, Any]:
    files = list(project.files.order_by("-created_at"))
    notes = list(project.notes.order_by("-pinned", "-updated_at"))
    threads = list(project.threads.order_by("-updated_at"))
    out: dict[str, Any] = {
        "id": project.id,
        "ownerEmail": project.owner_email,
        "name": project.name,
        "description": project.description,
        "instructions": project.instructions,
        "status": project.status,
        "fileCount": len(files),
        "noteCount": len(notes),
        "threadCount": len(threads),
        "createdAt": project.created_at.isoformat(),
        "updatedAt": project.updated_at.isoformat(),
    }
    if include_detail:
        chat_ids = [t.thread_id for t in threads if t.thread_kind == "chat"]
        agent_ids = [t.thread_id for t in threads if t.thread_kind == "agent"]
        chats = {
            c.id: c
            for c in AiConversations.objects.filter(id__in=chat_ids)
        } if chat_ids else {}
        agents = {
            s.id: s
            for s in PiSession.objects.filter(id__in=agent_ids)
        } if agent_ids else {}
        out["files"] = [_file_record(f) for f in files]
        out["notes"] = [_note_record(n) for n in notes]
        enriched_threads = []
        for t in threads:
            if t.thread_kind == "chat" and t.thread_id in chats:
                c = chats[t.thread_id]
                enriched_threads.append(_thread_record(t, live_title=c.title, live_status="archived" if c.archived_at else "active"))
            elif t.thread_kind == "agent" and t.thread_id in agents:
                s = agents[t.thread_id]
                enriched_threads.append(_thread_record(t, live_title=s.title, live_status=s.status))
            else:
                enriched_threads.append(_thread_record(t))
        out["threads"] = enriched_threads
    return out


def project_scope_summary(project_id: str | None, principal) -> dict[str, Any] | None:
    """Return bounded transparency summary of what a bound project injects into chat context."""
    if not project_id or principal is None:
        return None
    project = AiProject.objects.filter(id=project_id, status="active").first()
    if not project or project.owner_email.lower() != principal.email.lower():
        return None
    instructions = (project.instructions or "").replace("\x00", "").strip()
    files_qs = project.files.order_by("-created_at")
    file_count = files_qs.count()
    file_names = [f.file_name.replace("\x00", "")[:60] for f in files_qs[:8]]
    note_count = project.notes.count()
    return {
        "projectId": project.id,
        "projectName": project.name.replace("\x00", "")[:120],
        "hasInstructions": bool(instructions),
        "instructionsChars": len(instructions),
        "fileCount": file_count,
        "fileNames": file_names,
        "noteCount": note_count,
    }


def build_project_context(project_id: str, principal) -> str:
    """Build bounded <project_context> prompt block for a Chat conversation bound to a project."""
    if not project_id:
        return ""
    project = AiProject.objects.filter(id=project_id, status="active").first()
    if not project or project.owner_email.lower() != principal.email.lower():
        return ""
    parts = [f"项目名称：{project.name}"]
    if project.description:
        parts.append(f"项目目标：{project.description}")
    if project.instructions:
        parts.append(f"专属分析指令：\n{project.instructions[:2000]}")
    pinned_notes = list(project.notes.filter(pinned=True).order_by("-updated_at")[:5])
    if pinned_notes:
        parts.append("置顶项目备忘：")
        for n in pinned_notes:
            parts.append(f"- {n.title}：{n.content[:400]}")
    files = list(project.files.order_by("-created_at")[:8])
    if files:
        parts.append("项目资料清单：")
        for f in files:
            parts.append(f"- {f.file_name}（{f.file_kind}）：{f.parsed_summary[:350]}")
    combined = "\n".join(parts)
    if len(combined) > MAX_PROJECT_CONTEXT_CHARS:
        combined = combined[:MAX_PROJECT_CONTEXT_CHARS] + "\n…（项目上下文已按上限截断）"
    return combined


def materialize_project_files(
    project_id: str,
    target_dir: Path,
    principal,
    *,
    max_total_bytes: int = 2 * 1024 * 1024,
) -> list[dict[str, Any]]:
    """Materialize active owner project files into target_dir with symlink, traversal, collision and byte-budget guards."""
    from .skill_packages import _assert_safe_materialization_dir, _ensure_safe_output_file

    project = _get_project(project_id, principal)
    if project.status != "active":
        raise AiError("已归档项目不支持挂载项目资料", "conflict", 409)
    out_dir = Path(target_dir)
    out_root = _assert_safe_materialization_dir(
        out_dir,
        error_message="项目资料物化目标路径包含非法符号链接",
        error_code="invalid_request",
    )
    budget = max(0, int(max_total_bytes))
    total_written = 0
    used_names: set[str] = set()
    written: list[dict[str, Any]] = []

    for f in project.files.order_by("created_at", "id"):
        remaining = budget - total_written
        if remaining <= 0:
            break
        stem = _sanitize_project_file_stem(f.file_name, f.id)
        candidate = f"{stem}.parsed.txt"
        idx = 2
        while candidate.lower() in used_names:
            candidate = f"{stem}__{idx}.parsed.txt"
            idx += 1
        used_names.add(candidate.lower())

        dest = _ensure_safe_output_file(
            out_dir,
            out_root,
            (candidate,),
            error_message="项目资料物化目标路径包含非法符号链接",
            error_code="invalid_request",
        )
        raw_bytes = (f.parsed_text or f.parsed_summary or "").encode("utf-8")
        truncated = False
        if len(raw_bytes) > remaining:
            raw_bytes = raw_bytes[:remaining].decode("utf-8", errors="ignore").encode("utf-8")
            truncated = True
        dest.write_bytes(raw_bytes)
        total_written += len(raw_bytes)
        written.append({
            "id": f.id,
            "fileName": f.file_name,
            "materializedName": candidate,
            "materializedPath": str(dest),
            "sha256": f.sha256,
            "sizeBytes": len(raw_bytes),
            "truncated": truncated,
        })
        if truncated:
            break
    return written


def handle_get(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=False)
    fields(params, {"id", "status"})
    if params.get("id"):
        project = _get_project(params["id"], principal)
        return {"item": project_record(project, include_detail=True)}
    qs = owned(AiProject.objects.prefetch_related("files", "notes", "threads"), principal)
    status = params.get("status")
    if status:
        qs = qs.filter(status=choice(status, ["active", "archived"], "status"))
    rows = list(qs.order_by("-updated_at")[:100])
    return {"items": [project_record(r) for r in rows], "total": len(rows)}


def handle_post(payload: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True)
    action = payload.get("action") or "create"
    now = timezone.now()

    if action == "create":
        fields(payload, {"action", "name", "description", "instructions"}, {"name"})
        name = text(payload["name"], "name", 120)
        description = text(payload.get("description", ""), "description", 600, empty=True)
        instructions = text(payload.get("instructions", ""), "instructions", 4000, empty=True)
        project = AiProject.objects.create(
            id=uid("ai-project"),
            owner_email=principal.email.lower(),
            name=name,
            description=description,
            instructions=instructions,
            status="active",
            created_at=now,
            updated_at=now,
        )
        return {"item": project_record(project, include_detail=True)}

    if action == "upload_file":
        fields(payload, {"action", "projectId", "fileName", "mimeType", "base64"}, {"action", "projectId", "fileName", "base64"})
        project = _get_project(payload["projectId"], principal)
        if project.files.count() >= MAX_PROJECT_FILES:
            raise AiError(f"单个项目最多上传 {MAX_PROJECT_FILES} 份资料", "invalid_request", 400)
        file_name = text(payload["fileName"], "fileName", 200)
        mime_type = text(payload.get("mimeType", "application/octet-stream"), "mimeType", 120, empty=True) or "application/octet-stream"
        try:
            raw = base64.b64decode(payload["base64"], validate=True)
        except Exception as error:
            raise AiError("文件内容不是合法的 base64", "invalid_request", 400) from error
        if len(raw) > MAX_PROJECT_FILE_BYTES:
            raise AiError("单份项目文件不能超过 10 MB", "payload_too_large", 413)
        parsed = document_parser.parse_document(raw, file_name=file_name, mime_type=mime_type)
        row = AiProjectFile.objects.create(
            id=uid("ai-proj-file"),
            project=project,
            file_name=file_name,
            mime_type=mime_type,
            file_kind=parsed.get("kind") or parsed.get("fileKind") or "text",
            size_bytes=len(raw),
            sha256=hashlib.sha256(raw).hexdigest(),
            parsed_summary=str(parsed.get("summary") or "")[:1000],
            parsed_text=str(parsed.get("text") or "")[:200_000],
            sections_json=json.dumps(parsed.get("sections") or [], ensure_ascii=False)[:100_000],
            created_at=now,
        )
        project.updated_at = now
        project.save(update_fields=["updated_at"])
        return {"item": _file_record(row, include_text=True)}

    if action == "add_note":
        fields(payload, {"action", "projectId", "title", "content", "pinned"}, {"action", "projectId", "title"})
        project = _get_project(payload["projectId"], principal)
        row = AiProjectNote.objects.create(
            id=uid("ai-proj-note"),
            project=project,
            title=text(payload["title"], "title", 160),
            content=text(payload.get("content", ""), "content", 8000, empty=True),
            pinned=bool(payload.get("pinned", False)),
            created_at=now,
            updated_at=now,
        )
        project.updated_at = now
        project.save(update_fields=["updated_at"])
        return {"item": _note_record(row)}

    if action == "link_thread":
        fields(
            payload,
            {"action", "projectId", "threadKind", "threadId", "roleLabel", "statusSummary"},
            {"action", "projectId", "threadKind", "threadId"},
        )
        project = _get_project(payload["projectId"], principal)
        thread_kind = choice(payload["threadKind"], ["chat", "agent"], "threadKind")
        thread_id = identifier(payload["threadId"], "threadId")
        if thread_kind == "chat":
            from .models import AiConversationScopes
            from .policy import scope_covers
            conv = AiConversations.objects.filter(id=thread_id, created_by__iexact=principal.email).first()
            if not conv:
                raise AiError("关联的聊天对话不存在或无权访问", "not_found", 404)
            conv_scope = AiConversationScopes.objects.filter(conversation_id=conv.id).first()
            stored_scope = conv_scope.scope_json if conv_scope is not None else "null"
            if not scope_covers(principal.scope, stored_scope):
                raise AiError("当前账号数据范围无权关联该对话", "access_denied", 403)
            if getattr(conv, "ephemeral_expires_at", None) is not None:
                raise AiError("临时对话不支持关联至专题项目", "conflict", 409)
            conv.project_id = project.id
            conv.save(update_fields=["project_id"])
        else:
            from . import pi_service
            if project.status != "active":
                raise AiError("已归档项目不支持关联智能体线程", "conflict", 409)
            sess = PiSession.objects.filter(id=thread_id, owner_email=principal.email.lower()).first()
            if not sess:
                raise AiError("关联的智能体线程不存在或无权访问", "not_found", 404)
            if pi_service.is_subagent_session(sess):
                raise AiError("子代理会话不支持直接绑定项目", "subagent_session_cannot_bind_project", 400)
            if pi_service.is_session_ephemeral(sess):
                raise AiError("临时对话不支持关联至专题项目", "conflict", 409)
            if json.loads(sess.selection_json or "null") is not None:
                raise AiError("单店受限环境不支持关联跨店专题项目", "access_denied", 403)
            if AiProjectThread.objects.filter(thread_kind="agent", thread_id=sess.id).exclude(project_id=project.id).exists():
                raise AiError("已绑定项目的对话不可中途更换为其他项目", "conflict", 409)
        row, _ = AiProjectThread.objects.update_or_create(
            project=project,
            thread_kind=thread_kind,
            thread_id=thread_id,
            defaults={
                "id": uid("ai-proj-thread"),
                "role_label": text(payload.get("roleLabel", ""), "roleLabel", 80, empty=True),
                "status_summary": text(payload.get("statusSummary", ""), "statusSummary", 500, empty=True),
                "updated_at": now,
            },
        )
        project.updated_at = now
        project.save(update_fields=["updated_at"])
        return {"item": _thread_record(row)}

    raise AiError("不支持的项目空间操作", "invalid_request", 400)


def handle_patch(payload: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True)
    fields(payload, {"id", "name", "description", "instructions", "status"}, {"id"})
    project = _get_project(payload["id"], principal)
    if "name" in payload:
        project.name = text(payload["name"], "name", 120)
    if "description" in payload:
        project.description = text(payload["description"], "description", 600, empty=True)
    if "instructions" in payload:
        project.instructions = text(payload["instructions"], "instructions", 4000, empty=True)
    if "status" in payload:
        project.status = choice(payload["status"], ["active", "archived"], "status")
    project.updated_at = timezone.now()
    project.save()
    return {"item": project_record(project, include_detail=True)}


def handle_delete(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True)
    fields(params, {"id", "fileId", "noteId", "threadId"})
    if params.get("fileId"):
        row = AiProjectFile.objects.select_related("project").filter(id=identifier(params["fileId"], "fileId")).first()
        if not row:
            raise AiError("项目资料不存在", "not_found", 404)
        authorize_owner(row.project, principal)
        row.delete()
        return {"ok": True, "deleted": True}
    if params.get("noteId"):
        row = AiProjectNote.objects.select_related("project").filter(id=identifier(params["noteId"], "noteId")).first()
        if not row:
            raise AiError("项目备忘不存在", "not_found", 404)
        authorize_owner(row.project, principal)
        row.delete()
        return {"ok": True, "deleted": True}
    if params.get("threadId"):
        row = AiProjectThread.objects.select_related("project").filter(id=identifier(params["threadId"], "threadId")).first()
        if not row:
            raise AiError("项目线程关联不存在", "not_found", 404)
        authorize_owner(row.project, principal)
        if row.thread_kind == "chat":
            AiConversations.objects.filter(id=row.thread_id, project_id=row.project_id).update(project_id=None)
        row.delete()
        return {"ok": True, "deleted": True}
    if params.get("id"):
        project = _get_project(params["id"], principal)
        AiConversations.objects.filter(project_id=project.id).update(project_id=None)
        project.delete()
        return {"ok": True, "deleted": True}
    raise AiError("删除项目资源必须提供 id / fileId / noteId / threadId", "invalid_request", 400)
