"""Codex V2. Immutable originals, bounded reads, validation leases and reservations.

All quota admissions run inside policy.mutation's single-domain write lock.
The artifact row is the reservation; sealing never counts the same bytes twice.
Large bytes are never placed in operations, events or command dispatch receipts.
"""
import base64
from collections import Counter
from datetime import timedelta
import hashlib
import json
import os
import re
import time
import tempfile
import unicodedata
from pathlib import Path

from django.conf import settings
from django.db.models import F, Q, Sum
from django.utils import timezone

from sales.auth import Principal
from . import pi_service as service
from .pi_models import CodexArtifact, CodexPart, PiFile, PiSession
from .policy import (AiError, canonical, current_principal, digest, fields, identifier,
                     integer, mutation, scope_covers, text, uid)

MIB = 1 << 20
PART = 512 * 1024
MAX_FILE = 20 * MIB
MAX_ROUND = 50 * MIB
MAX_DERIVED = 10 * MIB
MAX_WAITING_BATCHES = 8
OOXML = "application/vnd.openxmlformats-officedocument."
MIME = {
    "xlsx": OOXML + "spreadsheetml.sheet", "docx": OOXML + "wordprocessingml.document",
    "pptx": OOXML + "presentationml.presentation", "zip": "application/zip",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
    "pdf": "application/pdf", "html": "text/html", "htm": "text/html", "txt": "text/plain",
    "md": "text/markdown", "csv": "text/csv", "tsv": "text/tab-separated-values",
    "json": "application/json",
}
ALIASES = {
    "md": {"text/plain", "text/x-markdown"}, "tsv": {"text/plain"},
    "json": {"text/json"}, "zip": {"application/x-zip-compressed"},
    "csv": {"application/vnd.ms-excel", "text/plain"}, "jpg": {"image/jpg"}, "jpeg": {"image/jpg"},
}


def enabled():
    return os.environ.get("TERUISI_CODEX_ARTIFACT_WRITE") == "true"


def mark_ready(path, image):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(json.dumps([os.getpid(), image]).encode("ascii"))
    os.replace(stream.name, path)


def require_converter():
    # A Mac writer must see its own managed converter. A missing consumer
    # must not silently send new files through the legacy protocol instead.
    path = os.getenv("TERUISI_CODEX_PREVIEW_HEARTBEAT")
    if not path:
        if settings.DJANGO_ENVIRONMENT in {"development", "test"}:
            return
        raise AiError("未配置文件校验服务，已暂停新任务", "codex_artifacts_unavailable", 503)
    try:
        marker = Path(path)
        info = marker.lstat()
        if (not marker.is_symlink() and marker.is_file() and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and info.st_size <= 256
                and 0 <= time.time() - info.st_mtime <= 150):
            pid, image = json.loads(marker.read_bytes())
            if (type(pid) is int and pid > 1 and isinstance(image, str)
                    and re.fullmatch("sha256:[0-9a-f]{64}", image)
                    and image == os.getenv("TERUISI_CODEX_PREVIEW_IMAGE")):
                os.kill(pid, 0)
                return
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    raise AiError("文件校验服务尚未就绪，已暂停新任务。请稍后重试", "codex_artifacts_unavailable", 503)


def _allow_write():
    if not enabled():
        raise AiError("大文件写入未开放", "access_denied", 403)
    require_converter()


def _session(session_id, principal, *, write=False):
    from . import pi_codex, pi_retirement
    session = service.get_session(session_id, principal, lock=write)
    if (pi_codex.engine_for(session) != "codex" or
            session.status == "frozen" and (write or not pi_retirement.viewable(session, principal))):
        raise AiError("文件不在当前环境", "not_found", 404)
    return session


_RECOVERABLE = {"校验进程已超时", "校验排队超过 120 秒", "文件校验队列已满", "转换超时或运行失败"}


def _retryable(row):
    return (row.validation_status == "failed" and row.validation_reason in _RECOVERABLE
            and (row.validation_retries or 0) < 3 and not row.preview_token and not row.preview_size
            and row.mime_type != "application/octet-stream")


def file_record(row):
    data = service.file_record(row)
    if isinstance(row, CodexArtifact):
        # Project the legacy display contract without ever updating manifest_json.
        if row.validation_status == "passed":
            if row.report_template:
                data["manifest"]["reportTemplate"] = True
            if row.preview_count:
                data["manifest"]["previewCount"] = row.preview_count
        if _retryable(row):
            data["retryAttempt"] = row.validation_retries or 0
        data.update(chunked=True, version=row.version, parentId=row.parent_id,
                    validationStatus=row.validation_status, validationReason=row.validation_reason,
                    previewStatus=row.preview_status, previewMime=row.preview_mime,
                    previewSize=row.preview_size, previewSha256=row.preview_sha256)
    return data


def _objects(session, *, v2=True, inputs=False):
    match = dict(session=session, owner_email=session.owner_email, generation=session.generation)
    old = PiFile.objects.defer("payload").filter(**match)
    yield old.filter(direction="input") if inputs else old
    if v2:
        yield CodexArtifact.objects.filter(**match).exclude(validation_status="uploading")


def input_rows(session, scope, ids, *, codex, v2):
    """Use the same authorization and explicit input list for admission,
    transfer, output lineage and read-only comparison. Never read a PiFile blob."""
    if not isinstance(ids, list) or len(ids) > 16:
        raise AiError("附件标识无效")
    keys = [identifier(value) for value in ids]
    if not keys:
        return []
    if codex and len(set(keys)) != len(keys):
        raise AiError("同一附件不能重复添加")
    found = {}
    for items in _objects(session, v2=v2, inputs=not codex):
        found.update(items.in_bulk(keys))
    total = 0
    session_scope = json.loads(session.scope_json) if codex else None
    for key in keys:
        row = found.get(key)
        if (not row or not scope_covers(scope, row.scope_json)
                or (codex and not scope_covers(session_scope, row.scope_json))
                or (isinstance(row, CodexArtifact) and row.scope_json != session.scope_json)
                or row.direction not in (("input", "output", "export") if codex else ("input",))):
            raise AiError("文件不在本轮授权范围", "access_denied", 403)
        if codex and row.direction == "export":
            from .codex_dataset import check_reuse
            check_reuse(row, session)
        if getattr(row, "validation_status", "passed") in {"pending", "processing"}:
            raise AiError("附件正在校验，消息尚未发送。请稍后重发", "conflict", 409)
        if getattr(row, "validation_status", "passed") != "passed":
            raise AiError("附件未通过校验，请移除或重新上传", "conflict", 409)
        total += row.size_bytes
    maximum = MAX_ROUND if v2 else service.MAX_OUTPUT_FILE
    if total > maximum:
        raise AiError(f"本轮附件超过 {maximum // MIB} MiB", "payload_too_large", 413)
    return [found[key] for key in keys]


def check_inputs(session, scope, ids, *, codex, v2):
    if codex and v2:
        require_converter()
    return [row.pk for row in input_rows(session, scope, ids, codex=codex, v2=v2)]


def _quota(session, amount):
    # Both legacy rows and reservations count, including previous generations.
    limits = {"session": 512 * MIB, "owner": 2048 * MIB, "global": 10240 * MIB}
    totals = dict.fromkeys(limits, amount)
    for model, size in ((PiFile, F("size_bytes")), (CodexArtifact, F("size_bytes") + F("preview_size"))):
        usage = model.objects.aggregate(
            per_session=Sum(size, filter=Q(session=session)),
            per_owner=Sum(size, filter=Q(owner_email=session.owner_email)),
            combined=Sum(size))
        totals["session"] += usage["per_session"] or 0
        totals["owner"] += usage["per_owner"] or 0
        totals["global"] += usage["combined"] or 0
    for key, limit in limits.items():
        if totals[key] > limit:
            raise AiError("文件存储额度不足，请联系管理员", "payload_too_large", 413)
    return any(totals[key] * 5 >= limit * 4 for key, limit in limits.items())


def _size(value):
    if type(value) is not int or not 1 <= value <= MAX_FILE:
        raise AiError("文件大小必须在 1 字节至 20 MiB 之间", "payload_too_large", 413)
    return value


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise AiError("文件摘要无效")
    return value


def _metadata(payload, *, output=False):
    name = payload.get("fileName")
    # Preserve the exact name used by the reservation, Runner and version
    # matcher. safe_name() normalizes text, so reject ambiguous names first.
    if (not isinstance(name, str) or name != name.strip()
            or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]", name)):
        raise AiError("文件名包含控制字符或首尾空白")
    source_path = None
    if output:
        if (len(name) > 500 or re.search(r"[\\:]", name)
                or any(p in {"", ".", ".."} or p != p.strip() for p in name.split("/"))):
            raise AiError("产物来源路径无效")
        if "/" in name:
            source_path, name = name, name.rsplit("/", 1)[1]
    manifest = {"sourcePath": source_path, "declaredMimeType": payload.get("mimeType")}
    if output and "outputFolder" in payload:
        folder = payload["outputFolder"]
        if not isinstance(folder, str) or not re.fullmatch(r"codex-[0-9a-f]{32}", folder):
            raise AiError("产物目录无效")
        manifest["outputFolder"] = folder
    mime = payload.get("mimeType")
    if not isinstance(mime, str) or len(mime) > 160 or not re.fullmatch(
            r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime):
        raise AiError("文件 MIME 类型无效")
    name = service.safe_name(name)
    if len(name.encode()) > 255:
        raise AiError("文件名超过 255 字节")
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    expected = MIME.get(ext)
    if not expected or mime.lower() not in {expected, "application/octet-stream", *ALIASES.get(ext, ())}:
        if not output:
            raise AiError("文件格式不支持或声明类型与扩展名不一致")
        expected = "application/octet-stream"  # record the failed item, never validate or deliver it
    return dict(file_name=name, mime_type=expected, size_bytes=_size(payload.get("sizeBytes")),
                sha256=_hash(payload.get("sha256")),
                manifest_json=canonical(manifest))


def _expired():
    return CodexArtifact.objects.filter(validation_status="uploading", direction="input",
                                        expires_at__lte=timezone.now())


def _expire_uploads():
    # Unsealed, expired inputs have no readers. Retain every result including
    # those with unknown completion status. The database enforces this too.
    expired = list(_expired().order_by("expires_at").values_list("pk", flat=True)[:8])
    if expired:
        _expired().filter(pk__in=expired).delete()


def _admit_batch():
    pending = CodexArtifact.objects.filter(validation_status="pending")
    batches = pending.filter(operation_id__isnull=True).count()
    batches += pending.exclude(operation_id=None).values("operation_id").distinct().count()
    if batches >= MAX_WAITING_BATCHES:
        raise AiError("文件校验队列已满，请稍后重试", "rate_limited", 429)


def _receipt(row):
    return {"transferId": row.id, "received": list(CodexPart.objects.filter(
        artifact=row, purpose="original").order_by("ordinal").values_list("ordinal", flat=True)),
        "file": None if row.validation_status == "uploading" else file_record(row)}


def reserve(session_id, payload, principal):
    _allow_write()
    shape = {"clientRequestId", "fileName", "mimeType", "sizeBytes", "sha256"}
    fields(payload, shape, shape)
    key = identifier(payload["clientRequestId"])
    meta = _metadata(payload)
    with mutation(principal):
        session = _session(session_id, principal, write=True)
        binding = digest([meta, session.generation, session.scope_json])
        _expire_uploads()
        row = CodexArtifact.objects.filter(session=session, client_request_id=key).first()
        if row:
            if row.request_digest != binding or row.direction != "input":
                raise AiError("上传请求已绑定其他文件", "conflict", 409)
            return _receipt(row)
        if PiFile.objects.filter(session=session, client_request_id=key).exists():
            raise AiError("上传请求已绑定旧协议文件", "conflict", 409)
        _admit_batch()
        warning = _quota(session, meta["size_bytes"])
        row = CodexArtifact.objects.create(id=uid("codex-art"), client_request_id=key, request_digest=binding,
            session=session, scope_json=session.scope_json, owner_email=session.owner_email,
            generation=session.generation, direction="input", expires_at=timezone.now()+timedelta(hours=24), **meta)
        return {**_receipt(row), "quotaWarning": warning}


def upload_small(session, key, payload, raw, principal):
    """Keep the original 512 KiB POST and response shape, with the same
    seal and validation gate as a chunked transfer. Called inside mutation."""
    if not 0 < len(raw) <= service.MAX_INPUT_FILE:
        raise AiError("附件必须在 1 字节至 512 KiB 之间", "payload_too_large", 413)
    sha = hashlib.sha256(raw).hexdigest()
    reserved = reserve(session.pk, {"clientRequestId": key, "fileName": payload["fileName"],
                       "mimeType": payload["mimeType"], "sizeBytes": len(raw), "sha256": sha}, principal)
    if reserved["file"]:
        return {"file": reserved["file"]}
    transfer_id = reserved["transferId"]
    add_part(transfer_id, 0, {"base64": payload["base64"], "sha256": sha}, principal)
    return seal(transfer_id, principal)


def _authorized(file_id, principal, *, upload=False, lock=False):
    query = CodexArtifact.objects.select_for_update() if lock else CodexArtifact.objects
    row = query.filter(pk=identifier(file_id), owner_email=principal.email.lower()).first()
    if not row or (upload and row.direction != "input") or (
            row.validation_status == "uploading" and (not upload or row.expires_at <= timezone.now())):
        raise AiError("文件不存在或已过期", "not_found", 404)
    session = _session(row.session_id, principal, write=lock)
    if (session.generation != row.generation or row.scope_json != session.scope_json
            or not scope_covers(principal.scope, row.scope_json)):
        raise AiError("文件不在当前授权范围", "not_found", 404)
    return row, session


def status(file_id, principal):
    return _receipt(_authorized(file_id, principal, upload=True)[0])


def _decode(value, size, part):
    if not isinstance(value, str) or len(value) > ((PART+2)//3)*4:
        raise AiError("分片数据过长", "payload_too_large", 413)
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError as exc:
        raise AiError("分片编码无效") from exc
    if not raw or len(raw) != min(PART, size - part * PART):
        raise AiError("分片序号或长度无效")
    return raw


def _piece(row, part, raw, purpose="original"):
    return CodexPart(id=uid("codex-part"), artifact=row, ordinal=part, payload=raw,
                     sha256=hashlib.sha256(raw).hexdigest(), purpose=purpose)


def add_part(file_id, part, payload, principal):
    _allow_write()
    fields(payload, {"base64", "sha256"}, {"base64", "sha256"})
    part = service.number(part, "part", 0, 39)
    with mutation(principal):
        row, _ = _authorized(file_id, principal, upload=True, lock=True)
        piece = _piece(row, part, _decode(payload["base64"], row.size_bytes, part))
        if piece.sha256 != _hash(payload["sha256"]):
            raise AiError("分片摘要不一致", "conflict", 409)
        prior = CodexPart.objects.filter(artifact=row, ordinal=part, purpose="original").values_list("sha256", flat=True).first()
        if prior:
            if prior != piece.sha256:
                raise AiError("分片内容冲突", "conflict", 409)
        elif row.validation_status == "uploading":
            piece.save(force_insert=True)
        else:
            raise AiError("上传已经结束", "conflict", 409)
        return {"transferId": row.id, "part": part, "sha256": piece.sha256}


def _parts(row):
    pieces = CodexPart.objects.filter(artifact=row, purpose="original").order_by("ordinal")
    expected, sha = 0, hashlib.sha256()
    for item in pieces.iterator(chunk_size=1):
        raw = bytes(item.payload)
        if (item.ordinal != expected or len(raw) != min(PART, row.size_bytes - expected * PART)
                or hashlib.sha256(raw).hexdigest() != item.sha256):
            raise AiError("分片校验失败", "conflict", 409)
        sha.update(raw)
        expected += 1
        yield raw
    if expected != (row.size_bytes + PART - 1) // PART or sha.hexdigest() != row.sha256:
        raise AiError("文件不完整或摘要不匹配", "conflict", 409)


def _seal(row, session, *, queue_full=False):
    failed = queue_full or row.mime_type == "application/octet-stream"
    row.validation_status = row.preview_status = "failed" if failed else "pending"
    if failed:
        row.validation_reason = "文件校验队列已满" if queue_full else "格式不支持或扩展名不匹配"
    row.expires_at = None if failed else timezone.now() + timedelta(seconds=120)
    row.save(update_fields=["validation_status", "validation_reason", "preview_status", "expires_at"])
    service.event(session, "artifact_status", {"file": file_record(row)}, row.operation)


def seal(file_id, principal):
    _allow_write()
    row, _ = _authorized(file_id, principal, upload=True)
    if row.validation_status == "uploading":
        for _ in _parts(row):
            pass  # verify the entire immutable sequence outside the authority lock
    with mutation(principal):
        row, session = _authorized(file_id, principal, upload=True, lock=True)
        if row.validation_status == "uploading":
            _admit_batch()
            _seal(row, session)
        return {"file": file_record(row)}


def revalidate(file_id, payload, principal):
    """User-initiated retry of a sealed original. No Runner request, no access to failed bytes."""
    _allow_write()
    fields(payload, {"attempt", "sha256"}, {"attempt", "sha256"})
    attempt = integer(payload["attempt"], "重试序号", 0, 2)
    with mutation(principal):
        row, session = _authorized(file_id, principal, lock=True)
        if payload["sha256"] != row.sha256:
            raise AiError("文件摘要不一致", "conflict", 409)
        retries = row.validation_retries or 0
        if attempt < retries:
            return {"file": file_record(row)}
        if (session.status not in ("idle", "unknown") or attempt != retries or not _retryable(row)
                or CodexPart.objects.filter(artifact=row, purpose="preview").exists()):
            raise AiError("当前状态不支持重新校验", "conflict", 409)
        _admit_batch()
        row.validation_retries = retries + 1
        row.validation_reason = ""
        row.save(update_fields=["validation_retries", "validation_reason"])
        # claim_validation verifies all original parts and their digest again.
        _seal(row, session)
        return {"file": file_record(row)}


def authorized_parts(row, session, principal, *, preview):
    """Recheck the live generation and validation state in every binary SELECT."""
    pieces = CodexPart.objects.filter(artifact=row, purpose="preview" if preview else "original",
        artifact__session=session, artifact__owner_email=principal.email.lower(), artifact__generation=session.generation,
        artifact__scope_json=session.scope_json, artifact__validation_status="passed",
        artifact__session__owner_email=session.owner_email, artifact__session__actor_role=principal.role,
        artifact__session__epoch=session.epoch, artifact__session__generation=row.generation,
        artifact__session__scope_json=session.scope_json)
    if session.status != "frozen":
        pieces = pieces.exclude(artifact__session__status="frozen")
    if preview:
        pieces = pieces.filter(artifact__preview_status="ready", artifact__preview_size=row.preview_size,
                              artifact__preview_mime=row.preview_mime, artifact__preview_sha256=row.preview_sha256)
    return pieces


def download(file_id, principal, content, params):
    fields(params, {"part", "preview"} if content else set())
    row, session = _authorized(file_id, principal)
    if not content:
        return {"file": file_record(row)}
    if row.validation_status != "passed":
        raise AiError("文件尚未通过校验", "conflict", 409)
    part = service.number(params.get("part", 0), "part", 0, 39)
    if "preview" in params and params["preview"] != "1":
        raise AiError("预览参数无效")
    preview = params.get("preview") == "1"
    if preview and row.preview_status != "ready":
        raise AiError("预览未就绪", "not_found", 404)
    piece = authorized_parts(row, session, principal, preview=preview).filter(ordinal=part).first()
    if not piece:
        raise AiError("文件分片不存在", "not_found", 404)
    raw = bytes(piece.payload)
    size = row.preview_size if preview else row.size_bytes
    if (hashlib.sha256(raw).hexdigest() != piece.sha256
            or len(raw) != min(PART, size - part * PART)):
        raise AiError("文件分片完整性核验失败", "service_unavailable", 503)
    name = row.file_name
    if preview:
        extension = {"application/pdf": "pdf", "application/json": "json", "image/jpeg": "jpg",
                     "image/png": "png", "text/plain": "txt"}.get(row.preview_mime)
        if not extension:
            raise AiError("预览格式不支持", "not_found", 404)
        name = name.rsplit(".", 1)[0][:72] + "-预览." + extension
    return {"base64": base64.b64encode(raw).decode(), "partSha256": piece.sha256,
            "chunked": True, "part": part, "sizeBytes": size, "fileName": name,
            "mimeType": row.preview_mime if preview else row.mime_type,
            "sha256": row.preview_sha256 if preview else row.sha256}


def _can_validate(row, session):
    if (session.owner_email != row.owner_email or session.generation != row.generation or
            session.status == "frozen" or session.scope_json != row.scope_json):
        return False
    principal = Principal(row.owner_email, row.owner_email, session.actor_role, json.loads(row.scope_json))
    try:
        current_principal(principal, write=True)
    except AiError:
        return False
    return True


def claim_validation():
    """Claim one file. Decompression/conversion runs outside the write lock."""
    # Most polls are idle. Avoid the AI domain write lock in that case.
    if not (CodexArtifact.objects.filter(validation_status__in=("pending", "processing")).exists()
            or _expired().exists()):
        return None
    with mutation():
        now = timezone.now()
        _expire_uploads()
        active = CodexArtifact.objects.filter(validation_status="processing")
        if active.filter(preview_lease_until__gt=now).exists():
            return None
        # Treat an interrupted converter as failed, never automatically re-run
        # a conversion whose cleanup could not be proven.
        active.update(validation_status="failed", validation_reason="校验进程已超时",
                      preview_status="failed", preview_token="", preview_lease_until=None)
        pending = CodexArtifact.objects.filter(validation_status="pending")
        pending.filter(expires_at__lte=now).update(validation_status="failed", preview_status="failed",
                                                   validation_reason="校验排队超过 120 秒", expires_at=None)
        row = pending.select_for_update().order_by("created_at", "id").first()
        if not row:
            return None
        if not _can_validate(row, row.session):
            row.validation_status, row.validation_reason, row.preview_status = "failed", "文件授权已变化", "failed"
            row.save()
            return None
        # One Runner turn is one waiting batch, validated serially (up to 20
        # outputs). A single upload is its own batch. Only initial wait expires.
        if row.operation_id:
            pending.filter(operation_id=row.operation_id, expires_at__isnull=False).update(expires_at=None)
        row.validation_status, row.expires_at = "processing", None
        row.preview_lease_until, row.preview_token = now + timedelta(minutes=4), uid("lease")
        row.save(update_fields=["preview_token", "preview_lease_until", "validation_status", "expires_at"])
    try:
        raw = b"".join(_parts(row))
    except AiError:
        finish_validation(row.id, row.preview_token, valid=False, preview=None, mime="", reason="分片不完整")
        return None
    return row.id, row.preview_token, row.file_name, raw


def finish_validation(artifact_id, token, *, valid, preview, mime, reason, count=None):
    """A failed, stale or expired validator never publishes bytes."""
    with mutation():
        row = CodexArtifact.objects.select_for_update().filter(
            id=artifact_id, preview_token=token, preview_lease_until__gt=timezone.now(),
            validation_status="processing").first()
        if not row:
            return False
        session = PiSession.objects.select_for_update().get(pk=row.session_id)
        authorized = _can_validate(row, session)
        passed = valid is True and authorized
        row.validation_status = "passed" if passed else "failed"
        row.validation_reason = text(reason or "", "校验提示", 400, empty=True) if authorized else "文件授权已变化"
        row.preview_token, row.preview_lease_until = "", None
        row.preview_status = "none" if passed and not reason else "failed"
        if passed and preview:
            used = 0
            if row.operation_id:
                used = CodexArtifact.objects.filter(operation_id=row.operation_id).aggregate(total=Sum("preview_size"))["total"] or 0
            try:
                if (not isinstance(preview, bytes) or len(preview) + used > MAX_DERIVED
                        or mime not in {"image/png", "image/jpeg", "application/pdf", "text/plain", "application/json"}):
                    raise AiError("预览格式不支持或预览超出容量")
                _quota(session, len(preview))
            except AiError as error:
                row.preview_status, row.validation_reason = "failed", str(error)
            else:
                row.preview_status, row.preview_mime = "ready", mime
                row.preview_size, row.preview_sha256 = len(preview), hashlib.sha256(preview).hexdigest()
                for pos in range(0, row.preview_size, PART):
                    _piece(row, pos // PART, preview[pos:pos+PART], "preview").save(force_insert=True)
        if passed:
            if count == "report" and row.mime_type == "text/html":
                row.report_template = True
            elif type(count) is int and 1 <= count <= 1000:
                row.preview_count = count
        row.save(update_fields=["validation_status", "validation_reason", "preview_token", "preview_lease_until",
                                "preview_status", "preview_mime", "preview_size", "preview_sha256",
                                "preview_count", "report_template"])
        if authorized:
            service.event(session, "file_ready" if passed else "artifact_status",
                          {"file": file_record(row)}, row.operation)
        return True


def _round(session, op, size, count):
    """Explicit inputs and newly generated files count once per operation."""
    keys = json.loads(op.payload_json).get("fileIds", [])
    for items in _objects(session):
        if keys:
            size += items.filter(pk__in=keys).aggregate(n=Sum("size_bytes"))["n"] or 0
        current = items.filter(operation=op)
        count += current.count()
        size += current.aggregate(n=Sum("size_bytes"))["n"] or 0
    if count > 20 or size > MAX_ROUND:
        raise AiError("本轮输入与输出合计超过 50 MiB 或 20 个输出", "payload_too_large", 413)


def admit_legacy(session, operation, size):
    from . import pi_codex, pi_selection
    if (enabled() or pi_selection.codex_datasets_enabled()) and pi_codex.engine_for(session) == "codex":
        if operation:
            _round(session, operation, size, 1)
        _quota(session, size)


def _command(op, payload):
    from .pi_worker import identity
    from . import pi_transport
    return pi_transport.command({**identity(op), "command": "artifact", "payload": payload})


def _check_part(response, part, sha):
    if response.get("part") != part or response.get("sha256") != sha:
        raise AiError("运行器分片回执不匹配", "pi_runner_unknown", 503)


def send_inputs(op, ids):
    """Pass only identifiers to prompt; each part uses a signed short command."""
    service.principal_for_work(op)
    if op.generation != op.session.generation:
        raise AiError("附件不在当前会话", "access_denied", 403)
    check_inputs(op.session, json.loads(op.scope_json), ids, codex=True, v2=True)
    capacity = _command(op, {"action": "quota"}).get("capacity")
    if capacity is False:
        raise AiError("工作区剩余不足，请释放空间或开始新会话", "workspace_capacity", 409)
    if capacity is not True:
        raise AiError("运行器工作区额度回执无效", "pi_runner_unknown", 503)
    files = []
    for file_id in ids:
        principal = service.principal_for_work(op)
        meta = service.download(file_id, principal)["file"]
        summary = {name: meta[name] for name in ("id", "fileName", "sizeBytes", "sha256")}
        if meta.get("chunked"):
            row, _ = _authorized(file_id, principal)
            if row.validation_status != "passed" or row.session_id != op.session_id:
                raise AiError("附件未通过校验", "conflict", 409)
            parts = _parts(row)
        else:
            raw = base64.b64decode(service.download(file_id, principal, content=True, codex_input=True)["base64"], validate=True)
            parts = (raw[i:i+PART] for i in range(0, len(raw), PART))
        for index, data in enumerate(parts):
            service.principal_for_work(op)
            reply = _command(op, {**summary, "action": "write_part", "part": index,
                                  "base64": base64.b64encode(data).decode()})
            _check_part(reply, index, summary["sha256"])
        files.append(summary)
    return files


def _same_name(name):
    # macOS may supply a decomposed Unicode file name. Do not fuzzy-match,
    # fold case, or guess a parent from another turn with the same name.
    return unicodedata.normalize("NFC", name)


def unique_parent(sources, name):
    matches = [row for row in sources if _same_name(row.file_name) == _same_name(name)]
    return matches[0] if len(matches) == 1 else None


def _qualify_name(name, folder, directory):
    # The recipe must still be discoverable beside a duplicated report.
    # Reserve 13 bytes for the prefix and 12 for the optional recipe suffix.
    base = name.removesuffix(".recipe.json")
    suffix = name[len(base):]
    while len(base) > 135 or len(base.encode()) > 230:
        base = base[1:]
    return digest([folder, directory])[:12] + "-" + base + suffix


def stage_outputs(op, files, staging):
    """Read an immutable manifest into a private spool before acquiring the
    global authority lock. Clean up on every return, including cancellation."""
    if len(files) > 20:
        raise AiError("本轮输出文件超过 20 个", "payload_too_large", 413)
    inputs = json.loads(op.payload_json)["fileIds"]
    sources = input_rows(op.session, json.loads(op.scope_json), inputs, codex=True, v2=True)
    metadata = [_metadata(item, output=True) for item in files]
    folders = {item["outputFolder"] for item in files if "outputFolder" in item}
    if len(folders) > 1:
        raise AiError("运行器返回多个本轮产物目录", "pi_runner_unknown", 503)
    basenames = Counter(_same_name(meta["file_name"]) for meta in metadata)
    total = sum(row.size_bytes for row in sources)
    rows = []
    for index, (item, meta) in enumerate(zip(files, metadata)):
        total += meta["size_bytes"]
        if total > MAX_ROUND:
            raise AiError("本轮输入与输出合计超过 50 MiB", "payload_too_large", 413)
        # Only this turn's managed outputs may get a new version link.
        # An old Runner or an unrelated path still produces a standalone file.
        folder, name = item.get("outputFolder"), meta["file_name"]
        base = _same_name(name).removesuffix(".recipe.json")
        manifest = json.loads(meta["manifest_json"])
        if basenames[base] > 1 or basenames[base + ".recipe.json"] > 1:
            manifest["sourcePath"] = item["fileName"]
            meta["file_name"] = _qualify_name(name, folder, item["fileName"].rpartition("/")[0])
        elif folder and (parent := unique_parent(sources, name)) is not None:
            manifest.update(parentSha256=parent.sha256, versionBasis="explicit_input_same_name")
            meta.update(parent_id=parent.id, version=getattr(parent, "version", 1) + 1)
        meta["manifest_json"] = canonical(manifest)
        row = CodexArtifact(id=uid("codex-art"), client_request_id=f"output-{op.id}-{index}",
            request_digest=digest([op.id, index, meta]), session_id=op.session_id, operation=op,
            generation=op.generation, owner_email=op.session.owner_email, scope_json=op.scope_json,
            direction="output", **meta)
        rows.append(row)
    if rows:
        _quota(op.session, total - sum(f.size_bytes for f in sources))
    for item, row in zip(files, rows):
        sha = hashlib.sha256()
        for part in range((row.size_bytes + PART - 1) // PART):
            service.principal_for_work(op)
            reply = _command(op, {"action": "read_part", "fileName": item["fileName"],
                                  "sha256": row.sha256, "part": part})
            _check_part(reply, part, row.sha256)
            raw = _decode(reply.get("base64"), row.size_bytes, part)
            sha.update(raw)
            staging.write(raw)
        if sha.hexdigest() != row.sha256:
            raise AiError("运行器输出完整性核验失败", "pi_runner_unknown", 503)
    staging.seek(0)
    return rows


def publish_outputs(rows, session, staging):
    if not rows:
        return
    total = sum(row.size_bytes for row in rows)
    _round(session, rows[0].operation, total, len(rows))
    _quota(session, total)
    try:
        _admit_batch()
        queue_full = False
    except AiError:
        queue_full = True
    for row in rows:
        row.save(force_insert=True)
        for offset in range(0, row.size_bytes, PART):
            size = min(PART, row.size_bytes - offset)
            data = staging.read(size)
            if len(data) != size:
                raise AiError("文件暂存不完整", "pi_runner_unknown", 503)
            _piece(row, offset // PART, data).save(force_insert=True)
        _seal(row, session, queue_full=queue_full)


def acknowledge(op, manifest):
    if _command(op, {"action": "ack", "files": manifest}).get("ack") is not True:
        raise AiError("文件签收结果未知", "pi_runner_unknown", 503)
