"""Full Agent Skill package management, .zip import/export, .agents/skills sync and container materialization."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from django.db import transaction
from django.utils import timezone

from .candidate_models import AiSkillCandidate
from .policy import AiError, canonical, current_principal, fields, identifier, text, uid
from .skill_package_models import AiSkillPackage, AiSkillPackageFile

MAX_PACKAGE_FILES = 120
MAX_PACKAGE_TOTAL_BYTES = 12 * 1024 * 1024
MAX_SINGLE_FILE_BYTES = 2 * 1024 * 1024
FORBIDDEN_PATH_PARTS = frozenset({".git", ".pi", "node_modules", "__pycache__", "extensions", "routes"})
ALLOWED_SUFFIX_ROLE = {
    ".md": "reference",
    ".txt": "reference",
    ".pdf": "reference",
    ".py": "script",
    ".sh": "script",
    ".mjs": "script",
    ".js": "script",
    ".json": "data",
    ".csv": "data",
    ".tsv": "data",
    ".yaml": "data",
    ".yml": "data",
    ".xml": "data",
    ".xsd": "data",
    ".xlsx": "template",
    ".docx": "template",
    ".pptx": "template",
    ".html": "template",
    ".png": "asset",
    ".jpg": "asset",
    ".jpeg": "asset",
    ".webp": "asset",
    ".svg": "asset",
}
SPECIAL_FILENAME_ROLE = {
    "NOTICE": "reference",
    "LICENSE": "reference",
}
TEXT_SUFFIXES = frozenset({
    ".md", ".txt", ".py", ".sh", ".mjs", ".js", ".json", ".csv", ".tsv", ".yaml", ".yml", ".xml", ".xsd", ".html", ".svg",
})
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
REPO_ROOT = Path(__file__).resolve().parents[2]


def parse_skill_frontmatter(md_text: str) -> tuple[dict[str, Any], str]:
    """Parse standard Agent Skills YAML frontmatter (supports multi-line folded/literal descriptions)."""
    cleaned = (md_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not cleaned.startswith("---\n"):
        return {}, cleaned
    end_idx = cleaned.find("\n---", 4)
    if end_idx == -1:
        return {}, cleaned
    header_block = cleaned[4:end_idx]
    body = cleaned[end_idx + 4 :].lstrip("\n")
    meta: dict[str, Any] = {}
    lines = header_block.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">", "|", ">-", "|-"):
            block_lines: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t") or not lines[i].strip()):
                block_lines.append(lines[i].strip())
                i += 1
            joiner = "\n" if val.startswith("|") else " "
            meta[key] = joiner.join(ln for ln in block_lines if ln).strip()
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        meta[key] = val
        i += 1
    return meta, body


def _normalize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", (raw or "").strip().lower()).strip("-_")
    if not SLUG_RE.fullmatch(slug):
        raise AiError("技能包标识 slug 须为 2–64 位小写字母、数字、连字符或下划线")
    return slug


def _validate_rel_path(rel: str) -> tuple[str, str, bool]:
    norm = rel.replace("\\", "/").strip("/")
    if not norm or norm.startswith("/") or ".." in Path(norm).parts:
        raise AiError(f"技能包包含不安全路径：{rel}", "invalid_skill_package", 400)
    parts = Path(norm).parts
    if any(p in FORBIDDEN_PATH_PARTS or p.startswith(".") for p in parts):
        raise AiError(f"技能包包含禁止目录或隐藏文件：{norm}", "invalid_skill_package", 400)
    suffix = Path(norm).suffix.lower()
    if not suffix and Path(norm).name in SPECIAL_FILENAME_ROLE:
        return norm, SPECIAL_FILENAME_ROLE[Path(norm).name], True
    if suffix not in ALLOWED_SUFFIX_ROLE:
        raise AiError(f"技能包包含不受支持的文件类型：{norm}", "invalid_skill_package", 400)
    role = "instructions" if norm == "SKILL.md" else ALLOWED_SUFFIX_ROLE[suffix]
    return norm, role, suffix in TEXT_SUFFIXES


def _compute_package_digest(entries: list[dict[str, Any]]) -> str:
    ordered = sorted(
        [{"path": e["relativePath"], "sha256": e["sha256"], "sizeBytes": e["sizeBytes"]} for e in entries],
        key=lambda item: item["path"],
    )
    return hashlib.sha256(canonical(ordered).encode("utf-8")).hexdigest()


def _extract_entries_from_zip(zip_bytes: bytes) -> dict[str, Any]:
    if not zip_bytes or not zip_bytes.startswith(b"PK\x03\x04"):
        raise AiError("上传文件不是有效的 .zip 技能包", "invalid_skill_package", 400)
    if len(zip_bytes) > MAX_PACKAGE_TOTAL_BYTES:
        raise AiError("技能包体积超过 12 MiB 上限", "payload_too_large", 413)
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as error:
        raise AiError("技能包 ZIP 损坏", "invalid_skill_package", 400) from error

    with zf:
        raw_members = [
            info for info in zf.infolist()
            if not info.is_dir() and not info.filename.startswith("__MACOSX/") and not Path(info.filename).name.startswith("._")
        ]
        if not raw_members:
            raise AiError("技能包为空", "invalid_skill_package", 400)
        if len(raw_members) > MAX_PACKAGE_FILES:
            raise AiError(f"技能包文件数超过上限（{MAX_PACKAGE_FILES}）", "payload_too_large", 413)

        # Strip optional single top-level folder prefix (e.g. my-skill/SKILL.md -> SKILL.md)
        top_dirs = {Path(info.filename).parts[0] for info in raw_members if len(Path(info.filename).parts) > 1}
        all_nested = all(len(Path(info.filename).parts) > 1 for info in raw_members)
        strip_prefix = next(iter(top_dirs)) + "/" if (all_nested and len(top_dirs) == 1) else ""

        entries: list[dict[str, Any]] = []
        total_bytes = 0
        for info in raw_members:
            rel_raw = info.filename[len(strip_prefix):] if strip_prefix and info.filename.startswith(strip_prefix) else info.filename
            rel_path, role, is_text = _validate_rel_path(rel_raw)
            if info.file_size > MAX_SINGLE_FILE_BYTES:
                raise AiError(f"单文件超过 2 MiB 上限：{rel_path}", "payload_too_large", 413)
            data = zf.read(info)
            total_bytes += len(data)
            if total_bytes > MAX_PACKAGE_TOTAL_BYTES:
                raise AiError("技能包解压总大小超过 12 MiB 上限", "payload_too_large", 413)
            mime = mimetypes.guess_type(rel_path)[0] or ("text/plain" if is_text else "application/octet-stream")
            entries.append({
                "relativePath": rel_path,
                "fileRole": role,
                "mimeType": mime,
                "isText": is_text,
                "contentText": data.decode("utf-8", errors="replace") if is_text else "",
                "contentBytesB64": "" if is_text else base64.b64encode(data).decode("ascii"),
                "sizeBytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })

    skill_md = next((e for e in entries if e["relativePath"] == "SKILL.md"), None)
    if skill_md is None:
        raise AiError("技能包根目录必须包含 SKILL.md", "invalid_skill_package", 400)
    meta, _ = parse_skill_frontmatter(skill_md["contentText"])
    slug_guess = meta.get("name") or strip_prefix.strip("/") or "custom-skill"
    slug = _normalize_slug(slug_guess)
    name = str(meta.get("name") or slug)[:160]
    description = str(meta.get("description") or "")[:2000]
    return {
        "slug": slug,
        "name": name,
        "description": description,
        "frontmatter": meta,
        "contentSha256": _compute_package_digest(entries),
        "totalBytes": total_bytes,
        "entries": entries,
    }


def preview_zip_import(zip_bytes: bytes) -> dict[str, Any]:
    parsed = _extract_entries_from_zip(zip_bytes)
    existing = AiSkillPackage.objects.filter(slug=parsed["slug"]).first()
    return {
        "slug": parsed["slug"],
        "name": parsed["name"],
        "description": parsed["description"],
        "frontmatter": parsed["frontmatter"],
        "contentSha256": parsed["contentSha256"],
        "totalBytes": parsed["totalBytes"],
        "fileCount": len(parsed["entries"]),
        "files": [
            {"relativePath": e["relativePath"], "fileRole": e["fileRole"], "sizeBytes": e["sizeBytes"], "sha256": e["sha256"]}
            for e in parsed["entries"]
        ],
        "conflict": bool(existing),
        "existingVersion": existing.version if existing else None,
        "unchanged": bool(existing and existing.content_sha256 == parsed["contentSha256"]),
    }


@transaction.atomic
def _upsert_package(parsed: dict[str, Any], *, source_kind: str, source_path: str, actor_email: str, overwrite: bool = True) -> tuple[AiSkillPackage, str]:
    now = timezone.now()
    existing = AiSkillPackage.objects.select_for_update().filter(slug=parsed["slug"]).first()
    if existing:
        if not overwrite:
            raise AiError(f"技能包 {parsed['slug']} 已存在，请确认覆盖导入", "conflict", 409)
        if existing.content_sha256 == parsed["contentSha256"] and existing.source_kind == source_kind:
            return existing, "unchanged"
        existing.name = parsed["name"]
        existing.description = parsed["description"]
        existing.version += 1
        existing.source_kind = source_kind
        existing.source_path = source_path
        existing.frontmatter_json = canonical(parsed["frontmatter"])
        existing.content_sha256 = parsed["contentSha256"]
        existing.updated_at = now
        existing.save()
        pkg = existing
        pkg.files.all().delete()
        outcome = "updated"
    else:
        pkg = AiSkillPackage.objects.create(
            id=uid("ai-skill-pkg"),
            slug=parsed["slug"],
            name=parsed["name"],
            description=parsed["description"],
            version=1,
            source_kind=source_kind,
            source_path=source_path,
            frontmatter_json=canonical(parsed["frontmatter"]),
            enabled=True,
            content_sha256=parsed["contentSha256"],
            created_by=actor_email,
            created_at=now,
            updated_at=now,
        )
        outcome = "created"

    AiSkillPackageFile.objects.bulk_create([
        AiSkillPackageFile(
            id=uid("ai-skill-file"),
            package=pkg,
            relative_path=e["relativePath"],
            file_role=e["fileRole"],
            mime_type=e["mimeType"],
            content_text=e["contentText"],
            content_bytes_b64=e["contentBytesB64"],
            size_bytes=e["sizeBytes"],
            sha256=e["sha256"],
            updated_at=now,
        )
        for e in parsed["entries"]
    ])
    return pkg, outcome


def commit_zip_import(zip_bytes: bytes, principal, *, overwrite: bool = False) -> dict[str, Any]:
    current_principal(principal, write=True, admin=True)
    parsed = _extract_entries_from_zip(zip_bytes)
    pkg, outcome = _upsert_package(
        parsed,
        source_kind="zip_import",
        source_path="web:zip_upload",
        actor_email=principal.email.lower(),
        overwrite=overwrite,
    )
    return {"outcome": outcome, "item": package_record(pkg, include_files=True)}


def export_skill_zip(pkg_id_or_slug: str) -> tuple[str, bytes]:
    pkg = (
        AiSkillPackage.objects.filter(id=pkg_id_or_slug).first()
        or AiSkillPackage.objects.filter(slug=pkg_id_or_slug).first()
    )
    if not pkg:
        raise AiError("技能包不存在", "not_found", 404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in pkg.files.order_by("relative_path"):
            raw = base64.b64decode(f.content_bytes_b64) if f.content_bytes_b64 else f.content_text.encode("utf-8")
            zf.writestr(f"{pkg.slug}/{f.relative_path}", raw)
    return f"{pkg.slug}-v{pkg.version}.zip", buf.getvalue()


def _read_local_skill_dir(skill_dir: Path, *, strict: bool = False) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    total_bytes = 0
    for path in sorted(skill_dir.rglob("*"), key=lambda p: p.relative_to(skill_dir).as_posix()):
        if path.is_dir() or path.is_symlink():
            continue
        rel_str = path.relative_to(skill_dir).as_posix()
        rel_parts = Path(rel_str).parts
        if any(p in FORBIDDEN_PATH_PARTS or p.startswith(".") for p in rel_parts):
            continue
        try:
            rel_path, role, is_text = _validate_rel_path(rel_str)
        except AiError:
            if strict:
                raise
            continue
        data = path.read_bytes()
        if len(data) > MAX_SINGLE_FILE_BYTES:
            if strict:
                raise AiError(f"单文件超过 2 MiB 上限：{skill_dir.name}/{rel_path}", "payload_too_large", 413)
            continue
        if len(entries) >= MAX_PACKAGE_FILES:
            if strict:
                raise AiError(f"技能包文件数超过上限（{MAX_PACKAGE_FILES}）：{skill_dir.name}", "payload_too_large", 413)
            break
        total_bytes += len(data)
        if total_bytes > MAX_PACKAGE_TOTAL_BYTES:
            if strict:
                raise AiError(f"技能包总大小超过 12 MiB 上限：{skill_dir.name}", "payload_too_large", 413)
            break
        mime = mimetypes.guess_type(rel_path)[0] or ("text/plain" if is_text else "application/octet-stream")
        entries.append({
            "relativePath": rel_path,
            "fileRole": role,
            "mimeType": mime,
            "isText": is_text,
            "contentText": data.decode("utf-8", errors="replace") if is_text else "",
            "contentBytesB64": "" if is_text else base64.b64encode(data).decode("ascii"),
            "sizeBytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    skill_md = next((e for e in entries if e["relativePath"] == "SKILL.md"), None)
    if not skill_md:
        raise AiError(f"本地技能目录缺少 SKILL.md：{skill_dir.name}", "invalid_skill_package", 400)
    meta, _ = parse_skill_frontmatter(skill_md["contentText"])
    slug = _normalize_slug(skill_dir.name)
    return {
        "slug": slug,
        "name": str(meta.get("name") or slug)[:160],
        "description": str(meta.get("description") or "")[:2000],
        "frontmatter": meta,
        "contentSha256": _compute_package_digest(entries),
        "totalBytes": total_bytes,
        "entries": entries,
    }


def discover_local_skill_packages(
    repo_root: Path | None = None,
    *,
    strict: bool = True,
) -> list[dict[str, Any]]:
    """Discover and validate all repository .agents/skills/* packages."""
    root = (repo_root or REPO_ROOT) / ".agents" / "skills"
    if not root.is_dir():
        return []
    packages: list[dict[str, Any]] = []
    for directory in sorted(root.iterdir(), key=lambda p: p.name):
        if not directory.is_dir() or directory.name.startswith(".") or not (directory / "SKILL.md").is_file():
            continue
        parsed = _read_local_skill_dir(directory, strict=strict)
        parsed["sourceDirName"] = directory.name
        packages.append(parsed)
    return packages


def sync_local_skills(
    *,
    repo_root: Path | None = None,
    actor_email: str = "system@local-sync",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Single-source sync of repository .agents/skills/* into AiSkillPackage."""
    root = (repo_root or REPO_ROOT) / ".agents" / "skills"
    if not root.is_dir():
        return {"root": str(root), "found": 0, "created": 0, "updated": 0, "unchanged": 0, "items": []}
    results = []
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    for parsed in discover_local_skill_packages(repo_root=repo_root, strict=True):
        dir_name = str(parsed.get("sourceDirName") or parsed["slug"])
        if dry_run:
            existing = AiSkillPackage.objects.filter(slug=parsed["slug"]).first()
            outcome = (
                "unchanged"
                if existing and existing.content_sha256 == parsed["contentSha256"]
                else ("updated" if existing else "created")
            )
            counts[outcome] += 1
            results.append({"slug": parsed["slug"], "name": parsed["name"], "files": len(parsed["entries"]), "outcome": outcome})
        else:
            pkg, outcome = _upsert_package(
                parsed,
                source_kind="local_sync",
                source_path=f".agents/skills/{dir_name}",
                actor_email=actor_email,
                overwrite=True,
            )
            counts[outcome] += 1
            results.append({"id": pkg.id, "slug": pkg.slug, "name": pkg.name, "version": pkg.version, "files": len(parsed["entries"]), "outcome": outcome})
    return {
        "root": str(root),
        "dryRun": dry_run,
        "found": len(results),
        **counts,
        "items": results,
    }


_MACOS_ROOT_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})
logger = logging.getLogger(__name__)


def _system_temp_ancestors() -> set[Path]:
    sys_tmp = Path(tempfile.gettempdir())
    return {sys_tmp, *sys_tmp.parents}


def _assert_safe_materialization_dir(
    target_dir: Path,
    *,
    error_message: str = "技能物化目标路径包含非法符号链接",
    error_code: str = "invalid_skill_package",
) -> Path:
    target = Path(target_dir)
    if target.is_symlink():
        raise AiError(error_message, error_code, 400)
    allowed_ancestors = _system_temp_ancestors()
    for anc in target.parents:
        if str(anc) in _MACOS_ROOT_SYMLINKS or anc in allowed_ancestors:
            continue
        if anc.is_symlink():
            raise AiError(error_message, error_code, 400)
    if target.exists():
        if not target.is_dir():
            raise AiError(error_message, error_code, 400)
        for cur_root, dirs, files in os.walk(target, followlinks=False):
            root_path = Path(cur_root)
            for name in (*dirs, *files):
                if (root_path / name).is_symlink():
                    raise AiError(error_message, error_code, 400)
    target.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or not target.is_dir():
        raise AiError(error_message, error_code, 400)
    return target.resolve()


def _ensure_safe_output_file(
    base_dir: Path,
    base_root: Path,
    rel_parts: tuple[str, ...],
    *,
    error_message: str = "技能物化目标路径包含非法符号链接",
    error_code: str = "invalid_skill_package",
) -> Path:
    if not rel_parts:
        raise AiError("技能包文件路径为空", error_code, 400)
    cur = base_dir
    for part in rel_parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise AiError(error_message, error_code, 400)
        if cur.exists() and not cur.is_dir():
            raise AiError(error_message, error_code, 400)
        cur.mkdir(exist_ok=True)
        if cur.is_symlink() or not cur.resolve().is_relative_to(base_root):
            raise AiError(error_message, error_code, 400)
    dest = cur / rel_parts[-1]
    if dest.is_symlink() or (dest.exists() and dest.is_dir()):
        raise AiError(error_message, error_code, 400)
    if not dest.resolve().is_relative_to(base_root):
        raise AiError("技能包输出路径越界", error_code, 400)
    return dest


def build_deterministic_zip(root_dir: Path) -> bytes:
    """Pack a verified local directory into a deterministic ZIP_DEFLATED archive."""
    root = Path(root_dir).resolve()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
            if path.is_symlink() or path.is_dir():
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(root):
                continue
            rel = path.relative_to(root).as_posix()
            info = zipfile.ZipInfo(filename=rel, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, path.read_bytes())
    return buf.getvalue()


def materialize_enabled_packages(
    target_dir: Path,
    *,
    allowed_domains: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    max_total_bytes: int = 6 * 1024 * 1024,
) -> dict[str, Any]:
    """Write enabled AiSkillPackage rows into target_dir with domain filtering, symlink/path guards and byte budget."""
    target = Path(target_dir)
    target_root = _assert_safe_materialization_dir(
        target,
        error_message="技能物化目标路径包含非法符号链接",
        error_code="invalid_skill_package",
    )
    allowed_set = set(allowed_domains) if allowed_domains is not None else None
    budget = max(0, int(max_total_bytes))
    total_written = 0
    truncated = False
    manifest_skills: list[dict[str, Any]] = []

    for pkg in AiSkillPackage.objects.filter(enabled=True).prefetch_related("files").order_by("slug"):
        if allowed_set is not None and not _is_domain_permitted(infer_skill_domain(pkg), allowed_set):
            continue
        pkg_dir: Path | None = None
        pkg_root: Path | None = None
        pkg_created_dir = False
        pkg_written_bytes = 0
        pkg_truncated = False
        pkg_written_files: list[Path] = []
        pkg_created_subdirs: list[Path] = []
        try:
            if not isinstance(pkg.slug, str) or not SLUG_RE.fullmatch(pkg.slug):
                raise AiError(f"技能包标识不合法：{pkg.slug}", "invalid_skill_package", 400)
            pkg_dir = target / pkg.slug
            if pkg_dir.is_symlink():
                raise AiError("技能物化目标路径包含非法符号链接", "invalid_skill_package", 400)
            if pkg_dir.exists() and not pkg_dir.is_dir():
                raise AiError("技能物化目标路径包含非法文件", "invalid_skill_package", 400)

            resources: list[dict[str, Any]] = []
            for f in pkg.files.order_by("relative_path"):
                norm_rel, _, _ = _validate_rel_path(f.relative_path)
                raw = (
                    base64.b64decode(f.content_bytes_b64, validate=True)
                    if f.content_bytes_b64
                    else f.content_text.encode("utf-8")
                )
                if total_written + pkg_written_bytes + len(raw) > budget:
                    pkg_truncated = True
                    continue
                if pkg_root is None:
                    existed_before = pkg_dir.exists()
                    pkg_dir.mkdir(parents=True, exist_ok=True)
                    if pkg_dir.is_symlink() or not pkg_dir.resolve().is_relative_to(target_root):
                        raise AiError("技能物化目标路径包含非法符号链接", "invalid_skill_package", 400)
                    pkg_root = pkg_dir.resolve()
                    pkg_created_dir = not existed_before
                rel_parts = Path(norm_rel).parts
                cur_sub = pkg_dir
                for part in rel_parts[:-1]:
                    cur_sub = cur_sub / part
                    if not cur_sub.exists():
                        pkg_created_subdirs.append(cur_sub)
                out_file = _ensure_safe_output_file(
                    pkg_dir,
                    pkg_root,
                    rel_parts,
                    error_message="技能物化目标路径包含非法符号链接",
                    error_code="invalid_skill_package",
                )
                out_file.write_bytes(raw)
                pkg_written_files.append(out_file)
                pkg_written_bytes += len(raw)
                resources.append({
                    "path": norm_rel,
                    "type": f.file_role,
                    "sha256": f.sha256,
                    "sizeBytes": len(raw),
                })
        except (AiError, ValueError, binascii.Error) as exc:
            logger.warning(
                "materialize_enabled_packages skipping invalid or corrupted package %r: %s",
                getattr(pkg, "slug", ""),
                exc,
            )
            if (
                pkg_created_dir
                and pkg_dir is not None
                and not pkg_dir.is_symlink()
                and pkg_dir.exists()
                and pkg_dir.resolve().is_relative_to(target_root)
            ):
                shutil.rmtree(pkg_dir, ignore_errors=True)
            else:
                for written_file in reversed(pkg_written_files):
                    try:
                        if not written_file.is_symlink() and written_file.resolve().is_relative_to(target_root):
                            written_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                for created_sub in sorted(set(pkg_created_subdirs), key=lambda p: len(p.parts), reverse=True):
                    try:
                        if created_sub.exists() and not created_sub.is_symlink() and created_sub.resolve().is_relative_to(target_root):
                            created_sub.rmdir()
                    except OSError:
                        pass
            continue

        total_written += pkg_written_bytes
        if pkg_truncated:
            truncated = True
        if resources:
            manifest_skills.append({
                "id": pkg.slug,
                "name": pkg.name,
                "version": pkg.version,
                "sourceKind": pkg.source_kind,
                "sha256": pkg.content_sha256,
                "resources": resources,
            })

    manifest = {
        "schemaVersion": 2,
        "packageCount": len(manifest_skills),
        "totalBytes": total_written,
        "truncated": truncated,
        "skills": manifest_skills,
    }
    manifest_file = _ensure_safe_output_file(
        target,
        target_root,
        ("manifest.json",),
        error_message="技能物化目标路径包含非法符号链接",
        error_code="invalid_skill_package",
    )
    manifest_file.write_text(canonical(manifest), encoding="utf-8")
    return manifest


def publish_candidate_to_package(candidate_id: str, principal, *, slug: str = "") -> dict[str, Any]:
    """Phase 3-C (Distillation 2.0): publish an approved AiSkillCandidate + its scripts/references to AiSkillPackage."""
    current_principal(principal, write=True, admin=True)
    cand = AiSkillCandidate.objects.filter(id=identifier(candidate_id, "candidateId")).first()
    if not cand:
        raise AiError("技能候选不存在", "not_found", 404)
    if cand.status != "approved":
        raise AiError("仅已审核批准（approved）的技能候选可发布为技能包", "conflict", 409)
    try:
        content = json.loads(cand.content_json)
        attached = json.loads(cand.attached_files_json or "[]")
    except ValueError as error:
        raise AiError("技能候选内容损坏", "invalid_skill_package", 400) from error

    title = str(content.get("name") or content.get("title") or f"distilled-{cand.id[-8:]}")[:120]
    description = str(content.get("summary") or content.get("description") or "由已审核任务提炼生成的技能包")[:500]
    resolved_slug = _normalize_slug(slug or content.get("slug") or f"distilled-{cand.id[-8:]}")
    body_md = str(content.get("instructions") or content.get("body") or json.dumps(content, ensure_ascii=False, indent=2))
    skill_md_text = f"---\nname: {resolved_slug}\ndescription: >\n  {description}\n---\n\n# {title}\n\n{body_md}\n"
    entries: list[dict[str, Any]] = [{
        "relativePath": "SKILL.md",
        "fileRole": "instructions",
        "mimeType": "text/markdown",
        "isText": True,
        "contentText": skill_md_text,
        "contentBytesB64": "",
        "sizeBytes": len(skill_md_text.encode("utf-8")),
        "sha256": hashlib.sha256(skill_md_text.encode("utf-8")).hexdigest(),
    }]
    if isinstance(attached, list):
        for item in attached[:20]:
            if not isinstance(item, dict) or not isinstance(item.get("relativePath"), str) or not isinstance(item.get("content"), str):
                continue
            rel_path, role, is_text = _validate_rel_path(item["relativePath"])
            if not is_text or rel_path == "SKILL.md":
                continue
            raw_b = item["content"].encode("utf-8")
            entries.append({
                "relativePath": rel_path,
                "fileRole": role,
                "mimeType": mimetypes.guess_type(rel_path)[0] or "text/plain",
                "isText": True,
                "contentText": item["content"],
                "contentBytesB64": "",
                "sizeBytes": len(raw_b),
                "sha256": hashlib.sha256(raw_b).hexdigest(),
            })
    parsed = {
        "slug": resolved_slug,
        "name": title,
        "description": description,
        "frontmatter": {"name": resolved_slug, "description": description, "candidateId": cand.id},
        "contentSha256": _compute_package_digest(entries),
        "totalBytes": sum(e["sizeBytes"] for e in entries),
        "entries": entries,
    }
    pkg, outcome = _upsert_package(
        parsed,
        source_kind="distilled",
        source_path=f"candidate:{cand.id}",
        actor_email=principal.email.lower(),
        overwrite=True,
    )
    return {"outcome": outcome, "item": package_record(pkg, include_files=True)}


def _file_record(
    f: AiSkillPackageFile,
    *,
    include_content: bool = False,
) -> dict[str, Any]:
    is_text = bool(f.content_text or not f.content_bytes_b64)
    has_text = bool(f.content_text)
    return {
        "id": f.id,
        "relativePath": f.relative_path,
        "fileRole": f.file_role,
        "mimeType": f.mime_type,
        "sizeBytes": f.size_bytes,
        "sha256": f.sha256,
        "isText": is_text,
        "contentOmitted": bool(has_text and not include_content),
        "contentText": (f.content_text if f.content_text else None) if include_content else None,
    }


def package_record(
    pkg: AiSkillPackage,
    *,
    include_files: bool = False,
    inline_only_skill_md: bool = True,
) -> dict[str, Any]:
    files = list(pkg.files.order_by("relative_path"))
    out = {
        "id": pkg.id,
        "slug": pkg.slug,
        "name": pkg.name,
        "description": pkg.description,
        "version": pkg.version,
        "sourceKind": pkg.source_kind,
        "sourcePath": pkg.source_path,
        "enabled": pkg.enabled,
        "contentSha256": pkg.content_sha256,
        "fileCount": len(files),
        "scriptCount": sum(1 for f in files if f.file_role == "script"),
        "createdBy": pkg.created_by,
        "createdAt": pkg.created_at.isoformat(),
        "updatedAt": pkg.updated_at.isoformat(),
    }
    if include_files:
        # Avoid returning >1MB XSD / vendor JS blobs when opening package details:
        # inline only SKILL.md by default; callers can fetch any individual file via fileId/filePath.
        out["files"] = [
            _file_record(
                f,
                include_content=(f.relative_path == "SKILL.md") if inline_only_skill_md else True,
            )
            for f in files
        ]
    return out


_SKILL_PROMPT_STOPWORDS = frozenset({
    "什么", "怎么", "如何", "一下", "分析", "数据", "情况", "帮我", "查看", "查询",
    "最近", "本月", "上月", "昨天", "今天", "系统", "这个", "那个", "我们", "进行",
    "需要", "可以", "多少", "哪些", "为什么", "报告", "总结", "汇总", "明细",
})

# Canonical deduplication map with report_library.py (structured report workflows).
REPORT_LIBRARY_SKILL_OVERLAPS: dict[str, str] = {
    "promotion-diagnosis": "promotion-diagnosis",
    "inventory-diagnosis": "inventory-replenishment-analysis",
    "shop-diagnosis": "sales-category-analysis",
}
_OVERLAP_WORKFLOW_BY_PKG_SLUG: dict[str, str] = {
    pkg_slug: lib_id for lib_id, pkg_slug in REPORT_LIBRARY_SKILL_OVERLAPS.items()
}

# Business domain ownership for skill packages; "general" skills are available to all domains,
# while "admin_ops" is strictly restricted to unrestricted admin principals.
SKILL_DOMAIN_MAP: dict[str, str] = {
    "sales-category-analysis": "sales",
    "weekly-report-table-fill": "sales",
    "inventory-replenishment-analysis": "inventory",
    "jd-selfop-restock": "inventory",
    "promotion-diagnosis": "netshop",
    "jd-sku-search-adviser": "netshop",
    "sku-compare-report": "netshop",
    "spu-color-naming": "netshop",
    "jd-negative-review-collection": "netshop",
    "jd-batch-publish": "admin_ops",
    "jd-shop-sku-export": "admin_ops",
    "jdsz-product-detail-sku-daily": "admin_ops",
    "jdsz-product-detail-spu-daily-import": "admin_ops",
    "jd-multi-store-pipeline-review": "admin_ops",
    "jd-multi-store-switch": "admin_ops",
    "tmall-n8n-daily-operations": "admin_ops",
    "market-industry-competitor-analysis": "market",
    "douyin-competitor-analysis": "market",
    "finance-expense-analysis": "finance",
    "cs-inquiry-conversion": "customer_service",
    "deep-research": "general",
    "deliverable-spec": "general",
    "planning-report": "general",
    "docx": "general",
    "pdf": "general",
    "pptx": "general",
    "xlsx": "general",
}

_ALL_BUSINESS_DOMAINS = frozenset({
    "sales", "inventory", "netshop", "market", "finance", "customer_service", "general",
})
_ADMIN_OPS_DOMAIN = "admin_ops"

_PAGE_TO_DOMAINS: dict[str, set[str]] = {
    "store-panorama": {"sales", "netshop", "inventory"},
    "sales-category": {"sales"},
    "product-performance": {"netshop"},
    "promotion": {"netshop"},
    "cs-manager": {"customer_service"},
    "inventory": {"inventory"},
    "market": {"market"},
    "finance": {"finance"},
}

MAX_READ_SKILL_REFERENCE_CHARS = 16_000
STATIC_CATALOG_DEFAULT_MAX_CHARS = 2_600


def infer_skill_domain(pkg: AiSkillPackage) -> str:
    """Resolve deterministic business domain for an AiSkillPackage."""
    slug_low = (pkg.slug or "").lower()
    # Hardcoded admin_ops classification cannot be downgraded by untrusted frontmatter.
    if SKILL_DOMAIN_MAP.get(slug_low) == _ADMIN_OPS_DOMAIN:
        return _ADMIN_OPS_DOMAIN
    try:
        fm = json.loads(pkg.frontmatter_json or "{}")
    except (ValueError, TypeError):
        fm = {}
    if isinstance(fm, dict):
        raw_domain = fm.get("domain")
        if isinstance(raw_domain, str) and raw_domain.strip().lower() in (
            _ALL_BUSINESS_DOMAINS | {_ADMIN_OPS_DOMAIN}
        ):
            return raw_domain.strip().lower()
    if slug_low in SKILL_DOMAIN_MAP:
        return SKILL_DOMAIN_MAP[slug_low]
    if any(k in slug_low for k in ("finance", "expense", "profit")):
        return "finance"
    if any(k in slug_low for k in ("inventory", "restock", "stock", "warehouse")):
        return "inventory"
    if any(k in slug_low for k in ("market", "competitor", "douyin")):
        return "market"
    if any(k in slug_low for k in ("cs-", "customer-service", "inquiry")):
        return "customer_service"
    if any(k in slug_low for k in ("promotion", "sku", "spu", "jd-", "jdsz", "tmall", "netshop")):
        return "netshop"
    if any(k in slug_low for k in ("sales", "category")):
        return "sales"
    return "general"


def allowed_skill_domains_for_principal(principal) -> set[str] | None:
    """Return allowed skill domains for principal, or None only for unrestricted admins."""
    if principal is None:
        return {"general"}
    role = getattr(principal, "role", "viewer")
    scope = getattr(principal, "scope", None)
    if role == "admin" and scope is None:
        return None
    if scope is None:
        if role in {"operator", "analyst"}:
            # Unrestricted analyst/operator can read business domains, never admin_ops.
            return set(_ALL_BUSINESS_DOMAINS)
        # Low-privilege viewer gets only general + explicitly granted pages (never finance/admin_ops by default).
        allowed: set[str] = {"general"}
        pages = getattr(principal, "pages", None) or ()
        for p in pages:
            allowed |= _PAGE_TO_DOMAINS.get(str(p), set())
        return allowed
    allowed = {"general"}
    pages = getattr(principal, "pages", None) or ()
    for p in pages:
        allowed |= _PAGE_TO_DOMAINS.get(str(p), set())
    if isinstance(scope, dict):
        if scope.get("warehouses"):
            allowed.add("inventory")
        if scope.get("channels") or scope.get("platforms"):
            allowed |= {"sales", "netshop"}
    allowed.discard(_ADMIN_OPS_DOMAIN)
    return allowed


def _is_domain_permitted(domain: str, allowed_domains: set[str] | frozenset[str] | None) -> bool:
    if allowed_domains is None:
        return True
    if domain == _ADMIN_OPS_DOMAIN:
        return _ADMIN_OPS_DOMAIN in allowed_domains
    return domain == "general" or domain in allowed_domains


def _strip_null(value: str) -> str:
    return (value or "").replace("\x00", "")


def static_skill_catalog_prompt(
    *,
    allowed_domains: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    max_total_chars: int = STATIC_CATALOG_DEFAULT_MAX_CHARS,
    allow_reference_tool: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Build a deterministic, question-independent thin skill catalog for Prefix Cache stability.

    Sorted strictly by slug so consecutive turns in the same conversation produce
    byte-identical system prompts regardless of what the user asks.
    """
    enabled_pkgs = list(
        AiSkillPackage.objects.filter(enabled=True)
        .only("id", "slug", "name", "description", "version", "frontmatter_json")
        .order_by("slug")[:100]
    )
    if not enabled_pkgs:
        return "", {"enabledCount": 0, "catalogCount": 0, "slugs": []}

    allowed_set = set(allowed_domains) if allowed_domains is not None else None
    visible_pkgs: list[tuple[AiSkillPackage, str]] = []
    for pkg in enabled_pkgs:
        domain = infer_skill_domain(pkg)
        if _is_domain_permitted(domain, allowed_set):
            visible_pkgs.append((pkg, domain))

    if not visible_pkgs:
        return "", {"enabledCount": len(enabled_pkgs), "catalogCount": 0, "slugs": []}

    if allow_reference_tool:
        header = (
            "\n已启用技能包静态索引（只读分析方法与口径统一入口，不授予任何额外工具、脚本执行或写操作权限；"
            "普通对话统一以本目录与系统权威业务口径为准，不重复叠加结构化报告工作流模板；"
            "需要某技能完整步骤、口径细则或 references/ 参考表时，请调用只读工具 read_skill_reference 按需读取）：\n"
        )
    else:
        header = (
            "\n已启用技能包静态索引（只读分析方法与口径统一入口，不授予任何额外工具、脚本执行或写操作权限；"
            "普通对话统一以本目录与系统权威业务口径为准，不重复叠加结构化报告工作流模板；"
            "当前会话已挂载上述授权技能指引目录，请按适用规范执行）：\n"
        )
    budget = max(800, int(max_total_chars))

    def _render_lines(desc_limit: int) -> str:
        lines: list[str] = []
        for pkg, domain in visible_pkgs:
            clean_name = _strip_null(pkg.name).replace("\n", " ").strip()[:48]
            raw_desc = re.sub(r"\s+", " ", _strip_null(pkg.description)).strip()
            overlap_wf = _OVERLAP_WORKFLOW_BY_PKG_SLUG.get(pkg.slug)
            if desc_limit <= 0:
                line = f"- {pkg.slug} [{domain}] {clean_name}"
            else:
                short_desc = raw_desc[:desc_limit] + ("…" if len(raw_desc) > desc_limit else "")
                suffix = f"（统一口径入口，报告流对应 {overlap_wf}）" if (overlap_wf and desc_limit >= 28) else ""
                line = f"- {pkg.slug} [{domain}] {clean_name}：{short_desc}{suffix}"
            lines.append(line)
        return "\n".join(lines).replace("<", "\\u003c")

    body = ""
    for limit in (44, 28, 16, 0):
        candidate = _render_lines(limit)
        if len(candidate) <= budget:
            body = candidate
            break
    if not body:
        body = _render_lines(0)[:budget]

    prompt_block = f"{header}<enabled_skill_packages>\n{body}\n</enabled_skill_packages>"
    meta = {
        "enabledCount": len(enabled_pkgs),
        "catalogCount": len(visible_pkgs),
        "slugs": [pkg.slug for pkg, _ in visible_pkgs],
    }
    return prompt_block, meta


def match_enabled_skill_packages(
    question: str,
    context: dict[str, Any] | None = None,
    *,
    allowed_domains: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    max_packages: int = 2,
) -> dict[str, Any]:
    """Compute per-turn matched skill metadata for execution audit without mutating system prompt."""
    enabled_pkgs = list(
        AiSkillPackage.objects.filter(enabled=True)
        .only("id", "slug", "name", "description", "version", "frontmatter_json")
        .order_by("slug")[:100]
    )
    if not enabled_pkgs:
        return {}

    allowed_set = set(allowed_domains) if allowed_domains is not None else None
    visible_pkgs = [p for p in enabled_pkgs if _is_domain_permitted(infer_skill_domain(p), allowed_set)]

    ctx_parts = []
    if isinstance(context, dict):
        for key in ("module", "view"):
            val = context.get(key)
            if isinstance(val, str) and val.strip():
                ctx_parts.append(val.strip())
    query_text = f"{question or ''} {' '.join(ctx_parts)}".strip()
    query_lower = query_text.lower()
    ascii_tokens = {
        tok
        for tok in re.findall(r"[a-z0-9]{2,}", query_lower)
        if tok not in {"the", "and", "for", "with", "from"}
    }
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", query_text)

    scored: list[tuple[int, AiSkillPackage]] = []
    for pkg in visible_pkgs:
        sc = _score_skill_package_for_query(pkg, query_lower, ascii_tokens, cjk_runs)
        if sc >= 4:
            scored.append((sc, pkg))
    scored.sort(key=lambda item: (-item[0], item[1].slug))
    matched_pkgs = [pkg for _, pkg in scored[: max(0, int(max_packages))]]
    return {
        "enabledCount": len(enabled_pkgs),
        "matched": [{"slug": p.slug, "name": p.name} for p in matched_pkgs],
    }


def _validate_reference_path(raw_path: Any) -> str:
    if raw_path is None or raw_path == "":
        return "SKILL.md"
    if not isinstance(raw_path, str):
        raise AiError("referencePath 必须是字符串", "invalid_request", 400)
    # Fail closed BEFORE any normalization: reject NUL, control chars, backslashes, double slashes.
    if (
        "\x00" in raw_path
        or "\\" in raw_path
        or "//" in raw_path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
    ):
        raise AiError("技能参考路径包含非法字符", "invalid_request", 400)
    cleaned = raw_path.strip()
    if not cleaned or len(cleaned) > 200 or cleaned.startswith("/") or cleaned.endswith("/"):
        raise AiError("技能参考路径格式无效", "invalid_request", 400)
    parts = cleaned.split("/")
    if not parts or any(
        not p
        or p in {".", ".."}
        or p.lower() in FORBIDDEN_PATH_PARTS
        or p.startswith(".")
        for p in parts
    ):
        raise AiError("技能参考路径包含非法目录段", "invalid_request", 400)
    return "/".join(parts)


def _is_allowed_reference_file(f: AiSkillPackageFile) -> bool:
    """Only SKILL.md and references/* reference docs may be read via read_skill_reference."""
    if not (f.content_text or not f.content_bytes_b64):
        return False
    if f.relative_path == "SKILL.md":
        return True
    return f.relative_path.startswith("references/") and f.file_role in {"instructions", "reference"}


def read_skill_reference(payload: dict[str, Any], principal) -> dict[str, Any]:
    """On-demand read of an enabled skill package's SKILL.md or references/* file with domain auth."""
    edge_pages = tuple(getattr(principal, "pages", ()) or ())
    principal = current_principal(principal)
    if edge_pages and not getattr(principal, "pages", ()):
        from sales.auth import Principal as SalesPrincipal
        principal = SalesPrincipal(
            principal.email,
            principal.display_name,
            principal.role,
            principal.scope,
            pages=edge_pages,
            can_view_cost=bool(getattr(principal, "can_view_cost", True)),
        )
    fields(payload, {"operation", "slug", "referencePath"}, {"slug"})
    raw_slug = payload.get("slug")
    if not isinstance(raw_slug, str) or not SLUG_RE.fullmatch(raw_slug.strip().lower()):
        raise AiError("技能标识 slug 格式无效", "invalid_request", 400)
    slug = raw_slug.strip().lower()
    ref_path = _validate_reference_path(payload.get("referencePath"))

    pkg = (
        AiSkillPackage.objects.prefetch_related("files")
        .filter(slug=slug, enabled=True)
        .first()
    )
    if pkg is None:
        raise AiError(f"技能包不存在或未启用：{slug}", "not_found", 404)

    domain = infer_skill_domain(pkg)
    allowed = allowed_skill_domains_for_principal(principal)
    if not _is_domain_permitted(domain, allowed):
        raise AiError("当前账号无权读取该业务域的技能说明", "access_denied", 403)

    all_files = sorted(pkg.files.all(), key=lambda f: f.relative_path)
    allowed_ref_files = [f for f in all_files if _is_allowed_reference_file(f)]
    available_refs = [f.relative_path for f in allowed_ref_files][:40]

    target = next((f for f in allowed_ref_files if f.relative_path == ref_path), None)
    if target is None:
        exists_non_ref = any(f.relative_path == ref_path for f in all_files)
        if exists_non_ref or ref_path != "SKILL.md" and not ref_path.startswith("references/"):
            raise AiError(
                f"仅允许读取 SKILL.md 与 references/ 目录下的参考文档，禁止读取：{ref_path}",
                "access_denied",
                403,
            )
        raise AiError(
            f"技能包 {slug} 中不存在参考文件：{ref_path}",
            "not_found",
            404,
        )

    clean_text = _strip_null(target.content_text)
    truncated = len(clean_text) > MAX_READ_SKILL_REFERENCE_CHARS
    if truncated:
        clean_text = clean_text[:MAX_READ_SKILL_REFERENCE_CHARS].rstrip() + "\n...[已按单次读取上限截断]"

    return {
        "slug": pkg.slug,
        "name": _strip_null(pkg.name),
        "domain": domain,
        "version": pkg.version,
        "referencePath": target.relative_path,
        "truncated": truncated,
        "content": clean_text,
        "availableReferences": available_refs,
    }


def _score_skill_package_for_query(pkg: AiSkillPackage, query_lower: str, ascii_tokens: set[str], cjk_runs: list[str]) -> int:
    score = 0
    slug_low = (pkg.slug or "").lower()
    name_low = (pkg.name or "").lower()
    desc_low = (pkg.description or "").lower()
    haystack = f"{name_low} {desc_low}"

    if slug_low and slug_low in query_lower:
        score += 30
    if name_low and len(name_low) >= 2 and name_low in query_lower:
        score += 24

    slug_parts = {p for p in re.split(r"[-_]+", slug_low) if len(p) >= 2}
    for tok in ascii_tokens:
        if tok in slug_parts or tok == slug_low:
            score += 8
        elif tok in haystack:
            score += 4

    seen_grams: set[str] = set()
    for run in cjk_runs:
        n = len(run)
        for width, pts_name, pts_desc in ((3, 8, 4), (2, 5, 2)):
            if n < width:
                continue
            for idx in range(n - width + 1):
                gram = run[idx : idx + width]
                if gram in seen_grams or gram in _SKILL_PROMPT_STOPWORDS:
                    continue
                seen_grams.add(gram)
                if gram in name_low:
                    score += pts_name
                elif gram in desc_low:
                    score += pts_desc
    return score


def skill_packages_prompt_context(
    question: str,
    context: dict[str, Any] | None = None,
    *,
    max_packages: int = 2,
    max_body_chars: int = 3200,
    max_total_chars: int = 7200,
) -> tuple[str, dict[str, Any]]:
    """Build bounded read-only system prompt context from enabled AiSkillPackage rows."""
    enabled_pkgs = list(
        AiSkillPackage.objects.filter(enabled=True)
        .only("id", "slug", "name", "description", "version")
        .order_by("slug")[:100]
    )
    if not enabled_pkgs:
        return "", {}

    ctx_parts = []
    if isinstance(context, dict):
        for key in ("module", "view"):
            val = context.get(key)
            if isinstance(val, str) and val.strip():
                ctx_parts.append(val.strip())
    query_text = f"{question or ''} {' '.join(ctx_parts)}".strip()
    query_lower = query_text.lower()
    ascii_tokens = {
        tok
        for tok in re.findall(r"[a-z0-9]{2,}", query_lower)
        if tok not in {"the", "and", "for", "with", "from"}
    }
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", query_text)

    scored: list[tuple[int, AiSkillPackage]] = []
    for pkg in enabled_pkgs:
        sc = _score_skill_package_for_query(pkg, query_lower, ascii_tokens, cjk_runs)
        if sc >= 4:
            scored.append((sc, pkg))
    scored.sort(key=lambda item: (-item[0], item[1].slug))
    matched_pkgs = [pkg for _, pkg in scored[: max(0, int(max_packages))]]

    skill_md_by_pkg_id: dict[str, str] = {}
    if matched_pkgs:
        for row in AiSkillPackageFile.objects.filter(
            package_id__in=[p.id for p in matched_pkgs],
            relative_path="SKILL.md",
        ).only("package_id", "content_text"):
            skill_md_by_pkg_id[row.package_id] = row.content_text or ""

    catalog_items = [
        {
            "slug": p.slug,
            "name": p.name,
            "summary": (p.description or "")[:56] + ("…" if len(p.description or "") > 56 else ""),
        }
        for p in enabled_pkgs[:40]
    ]
    matched_guides = []
    for p in matched_pkgs:
        raw_md = skill_md_by_pkg_id.get(p.id, "")
        _, body = parse_skill_frontmatter(raw_md)
        cleaned_body = (body or raw_md).strip()
        if not cleaned_body:
            continue
        truncated = len(cleaned_body) > max_body_chars
        if truncated:
            cleaned_body = cleaned_body[:max_body_chars].rstrip() + "\n...[已按上下文预算截断]"
        matched_guides.append({
            "slug": p.slug,
            "name": p.name,
            "version": p.version,
            "truncated": truncated,
            "instructions": cleaned_body,
        })

    payload: dict[str, Any] = {
        "enabledCount": len(enabled_pkgs),
        "catalog": catalog_items,
        "matchedSkills": matched_guides,
    }
    serialized = canonical(payload).replace("<", "\\u003c")
    if len(serialized) > max_total_chars and matched_guides:
        # Shrink or drop catalog summary first so matched SKILL.md guidance fits cleanly.
        payload["catalog"] = [{"slug": p.slug, "name": p.name} for p in enabled_pkgs[:40]]
        serialized = canonical(payload).replace("<", "\\u003c")
    if len(serialized) > max_total_chars:
        serialized = serialized[:max_total_chars] + "...[truncated]"

    prompt_block = (
        "\n已启用技能包参考（只读分析方法与口径指导，不授予任何额外工具、脚本执行或写操作权限；"
        "凡与当前账号权限、可用工具列表或系统权威业务口径冲突时，一律以系统硬性规则为准）：\n"
        f"<enabled_skill_packages>{serialized}</enabled_skill_packages>"
    )
    evidence = {
        "enabledCount": len(enabled_pkgs),
        "matched": [{"slug": p.slug, "name": p.name} for p in matched_pkgs],
    }
    return prompt_block, evidence


def handle_get(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=False, admin=True)
    fields(params, {"id", "export", "fileId", "filePath"})
    if params.get("export") == "zip":
        if not params.get("id"):
            raise AiError("导出技能包必须提供 id")
        file_name, raw = export_skill_zip(identifier(params["id"], "id"))
        return {"fileName": file_name, "mimeType": "application/zip", "base64": base64.b64encode(raw).decode("ascii")}
    if params.get("id"):
        pkg = AiSkillPackage.objects.prefetch_related("files").filter(id=identifier(params["id"], "id")).first()
        if not pkg:
            raise AiError("技能包不存在", "not_found", 404)
        if params.get("fileId") or params.get("filePath"):
            target_file = None
            if params.get("fileId"):
                fid = identifier(params["fileId"], "fileId")
                target_file = next((f for f in pkg.files.all() if f.id == fid), None)
            else:
                rel = text(str(params["filePath"]), "filePath", 260).replace("\\", "/").strip("/")
                target_file = next((f for f in pkg.files.all() if f.relative_path == rel), None)
            if target_file is None:
                raise AiError("技能包文件不存在", "not_found", 404)
            return {
                "item": package_record(pkg, include_files=False),
                "file": _file_record(target_file, include_content=True),
            }
        return {"item": package_record(pkg, include_files=True)}
    rows = AiSkillPackage.objects.prefetch_related("files").order_by("-enabled", "slug")[:200]
    return {"items": [package_record(r) for r in rows], "total": len(rows)}


def handle_post(payload: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True, admin=True)
    action = payload.get("action")
    if action == "preview_zip":
        fields(payload, {"action", "base64"}, {"action", "base64"})
        return preview_zip_import(base64.b64decode(payload["base64"], validate=True))
    if action == "import_zip":
        fields(payload, {"action", "base64", "overwrite"}, {"action", "base64"})
        return commit_zip_import(base64.b64decode(payload["base64"], validate=True), principal, overwrite=bool(payload.get("overwrite")))
    if action == "sync_local":
        fields(payload, {"action", "dryRun"}, {"action"})
        return sync_local_skills(actor_email=principal.email.lower(), dry_run=bool(payload.get("dryRun")))
    if action == "toggle":
        fields(payload, {"action", "id", "enabled"}, {"action", "id", "enabled"})
        pkg = AiSkillPackage.objects.filter(id=identifier(payload["id"], "id")).first()
        if not pkg:
            raise AiError("技能包不存在", "not_found", 404)
        pkg.enabled = bool(payload["enabled"])
        pkg.updated_at = timezone.now()
        pkg.save(update_fields=["enabled", "updated_at"])
        return {"item": package_record(pkg)}
    if action == "publish_candidate":
        fields(payload, {"action", "candidateId", "slug"}, {"action", "candidateId"})
        return publish_candidate_to_package(payload["candidateId"], principal, slug=str(payload.get("slug") or ""))
    raise AiError("不支持的技能包操作", "invalid_request", 400)


def handle_delete(params: dict[str, Any], principal) -> dict[str, Any]:
    current_principal(principal, write=True, admin=True)
    fields(params, {"id"}, {"id"})
    deleted, _ = AiSkillPackage.objects.filter(id=identifier(params["id"], "id")).delete()
    if not deleted:
        raise AiError("技能包不存在", "not_found", 404)
    return {"ok": True, "deleted": True}
