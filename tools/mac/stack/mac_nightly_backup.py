#!/usr/bin/env python3
"""Mac 夜间备份：数据库恢复点、附件快照、外置盘副本，由 macOS LaunchAgent 触发，不依赖任何桌面应用。

动作：
  run                                 补齐最近一班（每天 22:15）缺少的备份；已齐全时不做任何事
  status                              只读：调度、最近一班、恢复点、附件快照、外置盘
  verify-attachments --directory D    逐个文件复验一份附件快照
  mirror set --directory D | clear    指定或取消外置盘目录（clear 不删除盘上文件）
  schedule status | enable | disable  LaunchAgent（每小时 15 分检查一次）

规则（docs/运维/备份与存储/backup-retention.md「Mac 夜间备份」）：
- 按“班次”判断：最近一个 22:15 之后没有完成的备份就补做。因此漏掉的一班在开机或唤醒后一小时内补上，
  而补做的那份早于下一个 22:15，不会让下一晚被跳过。
- 数据库备份直接调用 mac_postgres_backup.py，沿用它的备份锁、发布互斥、复验与三份轮换。
- 附件快照先取元数据库的一致副本，再按其中的清单逐个取文件并核对大小与 MD5；本机用 APFS 克隆，几乎不占空间。
- 三步互不阻断；外置盘未接入不影响本机备份。只删除本工具生成、名称与清单均有效的旧份。
- 只读业务数据，不启停任何服务，不联网；连续两次检查仍未完成时弹一次 macOS 本机通知。
"""

from __future__ import annotations

import argparse
from contextlib import closing
import ctypes
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mac_postgres_backup as op  # noqa: E402  (sets umask 077)

LAYOUT = op.LAYOUT
OperatorError = op.OperatorError
R2_ROOT = LAYOUT.app_root / ".wrangler/state/v3/r2"
ATTACHMENT_ROOT = LAYOUT.home / "运营管理系统附件备份"
STATE_PATH = op.STATE_DIR / "nightly.json"
MIRROR_CONFIG = op.STATE_DIR / "mirror.json"
MARKER_NAME = ".teruisi-backup-target.json"
SCHEDULE_LABEL = "com.teruisi.mac-nightly-backup"
SCHEDULE_PLIST = LAYOUT.home / f"Library/LaunchAgents/{SCHEDULE_LABEL}.plist"

NIGHT_HOUR, NIGHT_MINUTE = 22, 15
KEEP = op.MAX_RESTORE_POINTS
SPARE_BYTES = 1 << 30
MAX_RUN_SECONDS = 4 * 3600
ALERT_AFTER_CHECKS = 2
MIRROR_ALERT_DAYS = 3
SNAPSHOT_VERSION = "teruisi-attachment-snapshot-mac-v1"
SNAPSHOT_RE = re.compile(r"^attachments-\d{8}T\d{6}Z-[0-9a-f]{12}$")
STALE_RE = re.compile(r"^\.(attachments|daily)-\d{8}T\d{6}Z-[0-9a-f]{12}\.incomplete$")
MD5_RE = re.compile(r"^[0-9a-f]{32}$")
LIBC = ctypes.CDLL(None, use_errno=True)


class RunTimeout(BaseException):
    """Not an Exception, so no step can swallow it; every cleanup handler still runs."""


# ---------------------------------------------------------------- helpers

def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as f:
        f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        f.flush()
        os.fsync(f.fileno())
    temporary.replace(path)


def new_id(prefix: str) -> str:
    return f"{prefix}-{op.now_utc().strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"


def latest_slot(now: dt.datetime) -> dt.datetime:
    """The most recent 22:15 Shanghai time that has already passed."""
    local = now.astimezone(op.SHANGHAI)
    slot = local.replace(hour=NIGHT_HOUR, minute=NIGHT_MINUTE, second=0, microsecond=0)
    return slot if local >= slot else slot - dt.timedelta(days=1)


def newest_since(entries: list[dict], slot: dt.datetime) -> dict | None:
    if entries and dt.datetime.fromisoformat(entries[-1]["completedAt"]) >= slot:
        return entries[-1]
    return None


def require_space(path: Path, needed: int) -> None:
    available = op.free_bytes(path)
    if available < needed + SPARE_BYTES:
        raise OperatorError("capacity", "磁盘空间不足", requiredBytes=needed + SPARE_BYTES, availableBytes=available)


def place(source: Path, target: Path, previous: Path | None = None) -> bool:
    """Put one immutable file in a backup. Returns True when it is a hard link to the previous copy.

    On the same APFS volume a clone costs no space; on another disk an unchanged file is linked
    to the previous copy there, otherwise its bytes are copied."""
    if previous is not None and previous.is_file() and previous.stat().st_size == source.stat().st_size:
        os.link(previous, target)
        return True
    if LIBC.clonefile(os.fsencode(source), os.fsencode(target), 0) == 0:
        return False
    code = ctypes.get_errno()
    if code not in (errno.ENOTSUP, errno.EXDEV):
        raise OSError(code, os.strerror(code), str(source))
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer, 8 * 1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())
    return False


def md5_file(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)  # the checksum the store itself recorded
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remove_backup(directory: Path, root: Path, event: str) -> None:
    """Only a direct, real child directory that carries one of this tool's own names."""
    named = SNAPSHOT_RE.match(directory.name) or op.BACKUP_ID_RE.match(directory.name) or STALE_RE.match(directory.name)
    if directory.parent != root or not named or directory.is_symlink() or not directory.is_dir():
        raise OperatorError("retention", "拒绝删除非本工具生成的目录")
    shutil.rmtree(directory)
    op.audit({"event": event, "directory": str(directory)})


def clear_stale(root: Path) -> None:
    """Leftovers of a killed run. The caller holds the backup lock, so nothing is writing them."""
    if root.is_dir():
        for entry in list(os.scandir(root)):
            if STALE_RE.match(entry.name) and entry.is_dir(follow_symlinks=False):
                remove_backup(root / entry.name, root, "nightly_stale_remove")


# ---------------------------------------------------------------- attachments

def open_read_only(database: Path, frozen: bool) -> sqlite3.Connection:
    # A finished copy is opened as immutable so that reading it never adds files next to it.
    return sqlite3.connect(f"file:{quote(str(database))}?mode=ro" + ("&immutable=1" if frozen else ""),
                           uri=True, timeout=30)


def copy_database(source: Path, target: Path) -> None:
    """SQLite online backup: one consistent state while the Worker keeps writing."""
    target.unlink(missing_ok=True)
    with closing(open_read_only(source, frozen=False)) as live, closing(sqlite3.connect(target)) as copy:
        live.backup(copy)
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise OperatorError("attachments", "附件元数据库副本未通过检查")


def referenced_blobs(tree: Path) -> dict[str, tuple[int, str]]:
    """blob id -> (size, checksum) for every object the copied metadata refers to."""
    blobs: dict[str, tuple[int, str]] = {}
    stores = 0
    for database in sorted(tree.glob("*/*.sqlite")):
        with closing(open_read_only(database, frozen=True)) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='_mf_objects'").fetchone():
                continue
            stores += 1
            for blob, size, checksum in connection.execute(
                    "SELECT blob_id, size, etag FROM _mf_objects WHERE blob_id IS NOT NULL "
                    "UNION ALL SELECT blob_id, size, checksum_md5 FROM _mf_multipart_parts"):
                if not isinstance(blob, str) or not blob or "/" in blob or blob.startswith("."):
                    raise OperatorError("attachments", "附件元数据含无效文件名")
                blobs[blob] = (int(size), str(checksum or ""))
    if not stores:
        raise OperatorError("attachments", "没有找到附件清单，存储结构可能已变化")
    return blobs


def blob_files(tree: Path) -> dict[str, Path]:
    return {entry.name: Path(entry.path) for folder in tree.glob("*/blobs") for entry in os.scandir(folder)
            if entry.is_file(follow_symlinks=False)}


def blob_problems(tree: Path, blobs: dict[str, tuple[int, str]], linked: set[str] | None = None) -> list[str]:
    """Blobs that are missing or differ from the metadata. Hard links to an already verified copy
    only have their size checked."""
    files = blob_files(tree)
    bad = []
    for blob, (size, checksum) in blobs.items():
        path = files.get(blob)
        if path is None or path.stat().st_size != size or (
                blob not in (linked or ()) and MD5_RE.match(checksum) and md5_file(path) != checksum):
            bad.append(blob)
    return sorted(bad)


def read_snapshot(directory: Path, root: Path, full: bool = False, linked: set[str] | None = None) -> dict:
    if directory.parent != root or directory.is_symlink() or not SNAPSHOT_RE.match(directory.name):
        raise OperatorError("verify", "附件快照目录无效")
    manifest = read_json(directory / "manifest.json")
    if (manifest.get("version") != SNAPSHOT_VERSION or manifest.get("status") != "completed"
            or manifest.get("backupId") != directory.name or not isinstance(manifest.get("databases"), dict)
            or not isinstance(manifest.get("problemBlobs"), list)):
        raise OperatorError("verify", "附件快照清单无效")
    dt.datetime.fromisoformat(manifest["completedAt"])
    if full:
        tree = directory / "r2"
        found = {str(p.relative_to(tree)): op.sha256_file(p) for p in tree.glob("*/*.sqlite")}
        if found != manifest["databases"]:
            raise OperatorError("verify", "附件元数据库与清单不一致")
        blobs = referenced_blobs(tree)
        if len(blobs) != manifest["objectCount"]:
            raise OperatorError("verify", "附件数量与清单不一致")
        bad = set(blob_problems(tree, blobs, linked)) - set(manifest["problemBlobs"])
        if bad:
            raise OperatorError("verify", "附件文件缺失或内容不符", problemCount=len(bad))
    return {"directory": str(directory), **{k: manifest[k] for k in (
        "backupId", "completedAt", "objectCount", "totalBytes", "problemBlobs")}}


def snapshots(root: Path) -> list[dict]:
    """Valid snapshots, oldest first. Anything else in the folder is left alone."""
    valid = []
    if root.is_dir():
        for entry in os.scandir(root):
            try:
                valid.append(read_snapshot(root / entry.name, root))
            except (OperatorError, KeyError, TypeError, ValueError):
                continue
    return sorted(valid, key=lambda item: dt.datetime.fromisoformat(item["completedAt"]))


def kept_snapshots(items: list[dict]) -> set[str]:
    """The newest three, plus the newest one without any missing or damaged attachment.
    Backup ids start with their UTC time, so their order is chronological."""
    ordered = sorted(items, key=lambda item: item["backupId"])
    return {item["backupId"] for item in ordered[-KEEP:] + [v for v in ordered if not v["problemBlobs"]][-1:]}


def kept_restore_points(names: set[str]) -> set[str]:
    """The same rule as the local rotation: protected ones first, then the newest, three in all."""
    keep = {Path(p["backupDirectory"]).name for p in op.load_protected()} & names
    for name in sorted(names, reverse=True):
        if len(keep) >= KEEP:
            break
        keep.add(name)
    return keep


def remove_all_but(keep: set[str], names: set[str], root: Path, event: str) -> list[str]:
    removed = sorted(names - keep)
    for name in removed:
        remove_backup(root / name, root, event)
    return removed


def snapshot_attachments() -> dict:
    databases = sorted(R2_ROOT.glob("*/*.sqlite"))
    if not databases:
        raise OperatorError("attachments", "没有找到附件存储")
    op.assert_no_links(ATTACHMENT_ROOT)
    ATTACHMENT_ROOT.mkdir(mode=0o700, exist_ok=True)
    clear_stale(ATTACHMENT_ROOT)
    started = op.now_utc()
    backup_id = new_id("attachments")
    working, final = ATTACHMENT_ROOT / f".{backup_id}.incomplete", ATTACHMENT_ROOT / backup_id
    tree = working / "r2"
    problems: list[str] = []
    try:
        working.mkdir(mode=0o700)
        # An attachment deleted between the two reads looks missing: read the metadata again before believing it.
        for _ in range(3):
            for database in databases:
                target = tree / database.relative_to(R2_ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_database(database, target)
            blobs = referenced_blobs(tree)
            require_space(ATTACHMENT_ROOT, sum(size for size, _ in blobs.values()))
            live, placed = blob_files(R2_ROOT), blob_files(tree)
            for blob in set(problems) & placed.keys():
                placed.pop(blob).unlink()
            for blob in blobs.keys() - placed.keys():
                if blob in live:
                    target = tree / live[blob].relative_to(R2_ROOT)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        place(live[blob], target)
                    except FileNotFoundError:
                        pass
            problems = blob_problems(tree, blobs)
            if not problems:
                break
        for blob, path in blob_files(tree).items():
            if blob not in blobs:
                path.unlink()
        write_json(working / "manifest.json", {
            "version": SNAPSHOT_VERSION, "status": "completed", "backupId": backup_id,
            "createdAt": started.isoformat(), "completedAt": op.now_utc().isoformat(),
            "objectCount": len(blobs), "totalBytes": sum(size for size, _ in blobs.values()),
            "databases": {str(p.relative_to(tree)): op.sha256_file(p) for p in sorted(tree.glob("*/*.sqlite"))},
            "problemBlobs": problems,
        })
        working.rename(final)
    except BaseException:
        if working.is_dir():
            shutil.rmtree(working)
        raise
    result = read_snapshot(final, ATTACHMENT_ROOT)
    op.audit({"event": "attachment_snapshot", "backupId": backup_id, "objectCount": result["objectCount"],
              "problemCount": len(problems)})
    valid = snapshots(ATTACHMENT_ROOT)
    removed = remove_all_but(kept_snapshots(valid), {item["backupId"] for item in valid}, ATTACHMENT_ROOT,
                             "attachment_retention_remove")
    return {"status": "completed", "backupId": backup_id, "objectCount": result["objectCount"],
            "totalBytes": result["totalBytes"], "removed": removed,
            **({"warning": f"附件库中有 {len(problems)} 个文件缺失或损坏"} if problems else {})}


# ---------------------------------------------------------------- copy on another disk

def volume(path: Path) -> dict:
    """diskutil's description of the volume that holds an existing path."""
    listing = subprocess.run(["/bin/df", "-P", str(path)], capture_output=True, text=True, timeout=30, check=True)
    device = listing.stdout.splitlines()[1].split()[0]
    if not device.startswith("/dev/disk"):
        raise OperatorError("mirror", "目标不是直接连接的磁盘")
    info = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", device], capture_output=True, timeout=60, check=True)
    return plistlib.loads(info.stdout)


def physical_disks(info: dict) -> set[str]:
    stores = [s["APFSPhysicalStore"] for s in info.get("APFSPhysicalStores") or []] or [info["DeviceIdentifier"]]
    return {re.match(r"disk\d+", store).group() for store in stores}


def set_mirror(directory: Path) -> dict:
    if not directory.is_absolute() or not directory.parent.is_dir():
        raise OperatorError("mirror", "请给出外置盘上的绝对路径，且上一级目录已存在")
    op.assert_no_links(directory)
    info = volume(directory.parent)
    if info.get("BusProtocol") == "Disk Image" or physical_disks(info) & physical_disks(volume(LAYOUT.home)):
        raise OperatorError("mirror", "目标与数据库在同一块物理磁盘上，或是磁盘映像，不能防止硬盘损坏")
    if info.get("FilesystemType") not in ("apfs", "hfs") or not info.get("VolumeUUID"):
        raise OperatorError("mirror", "目标盘须为 APFS（建议加密）或 Mac OS 扩展格式")
    marker = read_json(directory / MARKER_NAME)
    if directory.exists() and not marker.get("targetId") and any(directory.iterdir()):
        raise OperatorError("mirror", "目标目录已有其他内容，请换一个空目录")
    directory.mkdir(mode=0o700, exist_ok=True)
    target_id = marker.get("targetId") or secrets.token_hex(16)
    write_json(directory / MARKER_NAME, {"targetId": target_id})
    write_json(MIRROR_CONFIG, {"directory": str(directory), "volumeUuid": info["VolumeUUID"], "targetId": target_id,
                               "configuredAt": op.now_utc().isoformat()})
    return {"status": "completed", "directory": str(directory),
            "encrypted": bool(info.get("Encryption") or info.get("FileVault"))}


def mirror_directory(config: dict) -> Path | None:
    """The configured folder, or None while that disk is not connected."""
    directory = Path(config["directory"])
    if not directory.is_dir() or volume(directory).get("VolumeUUID") != config["volumeUuid"]:
        return None
    op.assert_no_links(directory)
    if read_json(directory / MARKER_NAME).get("targetId") != config["targetId"]:
        raise OperatorError("mirror", "外置盘目录标识不符，未写入")
    return directory


def install(root: Path, name: str, fill, verify) -> None:
    """Write one copy under a temporary name, rename it, verify it; a copy that fails is removed."""
    working, final = root / f".{name}.incomplete", root / name
    if final.exists():  # listed as missing, so this copy failed its check; the local original did not
        remove_backup(final, root, "mirror_invalid_replace")
    try:
        working.mkdir(mode=0o700)
        fill(working)
        working.rename(final)
        verify(final)
    except BaseException:
        for leftover in (working, final):
            if leftover.is_dir():
                shutil.rmtree(leftover)
        raise
    op.audit({"event": "mirror_copy", "backupId": name})


def copy_restore_point(point: dict, root: Path) -> None:
    source = Path(point["backupDirectory"])
    require_space(root, point["dumpSizeBytes"])

    def fill(working: Path) -> None:
        for name in sorted(op.EXPECTED_FILES):
            place(source / name, working / name)
    install(root, source.name, fill, lambda final: op.read_archive(
        final, approved_sha=point["manifestSha256"], full=True, root=root))


def copy_snapshot(item: dict, root: Path) -> None:
    source = Path(item["directory"])
    before = snapshots(root)
    old = blob_files(Path(before[-1]["directory"]) / "r2") if before else {}
    for blob in before[-1]["problemBlobs"] if before else ():
        old.pop(blob, None)
    files = blob_files(source / "r2")
    require_space(root, sum(path.stat().st_size for blob, path in files.items() if blob not in old))
    linked: set[str] = set()

    def fill(working: Path) -> None:
        for path in [*files.values(), *sorted((source / "r2").glob("*/*.sqlite"))]:
            target = working / path.relative_to(source)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if place(path, target, old.get(path.name)):
                linked.add(path.name)
        place(source / "manifest.json", working / "manifest.json")
    install(root, source.name, fill, lambda final: read_snapshot(final, root, full=True, linked=linked))


def sync_mirror() -> dict:
    config = read_json(MIRROR_CONFIG)
    if not config:
        return {"status": "not_configured"}
    directory = mirror_directory(config)
    if directory is None:
        return {"status": "unavailable", "reason": "外置盘未接入"}
    points_root, files_root = directory / "数据库", directory / "附件"
    for root in (points_root, files_root):
        root.mkdir(mode=0o700, exist_ok=True)
        op.assert_no_links(root)
        clear_stale(root)
    # Decide what stays over both disks together: nothing is copied only to be removed again, and
    # an empty local folder never empties the other disk.
    points, copied_points = (op.inventory(full=False, root=root)[0] for root in (op.ARCHIVE_ROOT, points_root))
    files, copied_files = snapshots(ATTACHMENT_ROOT), snapshots(files_root)
    have_points, have_files = ({item["backupId"] for item in items} for items in (copied_points, copied_files))
    keep_points = kept_restore_points({item["backupId"] for item in points} | have_points)
    keep_files = kept_snapshots(list({item["backupId"]: item for item in files + copied_files}.values()))
    new_points = [item for item in points if item["backupId"] in keep_points - have_points]
    new_files = [item for item in files if item["backupId"] in keep_files - have_files]
    for item in new_points:
        copy_restore_point(item, points_root)
    for item in new_files:
        copy_snapshot(item, files_root)
    removed = (remove_all_but(keep_points, have_points, points_root, "mirror_retention_remove")
               + remove_all_but(keep_files, have_files, files_root, "mirror_retention_remove"))
    copied = [item["backupId"] for item in new_points + new_files]
    return {"status": "completed", "copied": copied, "removed": removed} if copied or removed else {"status": "current"}


# ---------------------------------------------------------------- nightly run

def database_step(slot: dt.datetime) -> dict:
    done = newest_since(op.inventory(full=False)[0], slot)
    if done:
        return {"status": "current", "backupId": done["backupId"]}
    result = op.action_backup(True)
    blocked = result["retention"]["status"] != "completed"
    return {"status": "completed", "backupId": result["backupId"], "dumpSizeBytes": result["dumpSizeBytes"],
            **({"warning": f"旧备份未轮换：{result['retention'].get('reason', '')}"} if blocked else {})}


def attachment_step(slot: dt.datetime) -> dict:
    done = newest_since(snapshots(ATTACHMENT_ROOT), slot)
    return {"status": "current", "backupId": done["backupId"]} if done else snapshot_attachments()


STEPS = (("database", "数据库备份", database_step), ("attachments", "附件备份", attachment_step),
         ("mirror", "外置盘复制", lambda slot: sync_mirror()))


def run_steps(slot: dt.datetime) -> dict[str, dict]:
    """The steps do not depend on each other: a failed one never stops the next."""
    results: dict[str, dict] = {}
    for name, _, step in STEPS:
        try:
            results[name] = step(slot)
        except RunTimeout:
            results[name] = {"status": "failed", "phase": "timeout", "reason": f"超过 {MAX_RUN_SECONDS // 3600} 小时未完成"}
            break
        except OperatorError as exc:
            results[name] = {"status": "failed", "phase": exc.phase, "reason": str(exc), **exc.extra}
        except Exception as exc:  # noqa: BLE001  (messages may carry paths or connection details)
            results[name] = {"status": "failed", "phase": "unexpected", "reason": type(exc).__name__}
    return results


def update_state(state: dict, slot: dt.datetime, results: dict[str, dict], now: dt.datetime) -> tuple[dict, str | None]:
    """Next state, and the text to show the user: each problem at most once per night."""
    key = slot.isoformat()
    same = state.get("slot") == key
    failed = [name for name, _, _ in STEPS if results.get(name, {}).get("status") == "failed"]
    checks = (state.get("incompleteChecks", 0) if same else 0) + 1 if failed else 0
    mirror = results.get("mirror", {}).get("status")
    mirrored = now.isoformat() if mirror in ("current", "completed") else state.get("lastMirrorAt")
    since = mirrored or read_json(MIRROR_CONFIG).get("configuredAt")
    problems = [f"{label}：{results[name]['warning']}" for name, label, _ in STEPS if results.get(name, {}).get("warning")]
    if checks >= ALERT_AFTER_CHECKS:
        problems += [f"{label}未完成：{results[name]['reason']}" for name, label, _ in STEPS if name in failed]
    if mirror == "unavailable" and since and now - dt.datetime.fromisoformat(since) > dt.timedelta(days=MIRROR_ALERT_DAYS):
        problems.append(f"外置盘已超过 {MIRROR_ALERT_DAYS} 天没有接入")
    told = state.get("notified", []) if same else []
    fresh = [problem for problem in problems if problem not in told]
    return {"slot": key, "checkedAt": now.isoformat(), "incompleteChecks": checks, "notified": told + fresh,
            "lastMirrorAt": mirrored, "steps": results}, "；".join(fresh) or None


def notify(text: str) -> None:
    script = ("on run argv", "display notification (item 1 of argv) with title (item 2 of argv)", "end run")
    subprocess.run(["/usr/bin/osascript", *[part for line in script for part in ("-e", line)], text, "智能管理系统 · 夜间备份"],
                   capture_output=True, timeout=30, check=False)


def on_timeout(*_: object) -> None:
    raise RunTimeout


def action_run() -> dict:
    now = op.now_utc()
    slot = latest_slot(now)
    op.STATE_DIR.mkdir(parents=True, exist_ok=True)
    with op.LOCK_PATH.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            results = {"database": {"status": "failed", "phase": "lock", "reason": "另一个备份或复验一直在运行"}}
        else:
            # Holds off idle sleep while copying; ends with this process.
            subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            signal.signal(signal.SIGALRM, on_timeout)
            signal.alarm(MAX_RUN_SECONDS)
            try:
                results = run_steps(slot)
            finally:
                signal.alarm(0)
        state, text = update_state(read_json(STATE_PATH), slot, results, op.now_utc())
        write_json(STATE_PATH, state)
    if text:
        notify(text)
    return {"status": "failed" if state["incompleteChecks"] else "completed", "action": "run", "slot": state["slot"],
            "steps": results}


def action_status() -> dict:
    points, invalid = op.inventory(full=False)
    config = read_json(MIRROR_CONFIG)
    return {"status": "completed", "action": "status", "schedule": schedule_status(),
            "latestSlot": latest_slot(op.now_utc()).isoformat(), "lastRun": read_json(STATE_PATH),
            "restorePoints": [{k: p[k] for k in ("backupId", "completedAt", "dumpSizeBytes")} for p in points],
            "invalidEntries": invalid,
            "attachmentSnapshots": [{**s, "problemBlobs": len(s["problemBlobs"])} for s in snapshots(ATTACHMENT_ROOT)],
            "mirror": {"directory": config["directory"], "connected": mirror_directory(config) is not None}
            if config else {"status": "not_configured"}}


# ---------------------------------------------------------------- LaunchAgent

def schedule_status() -> dict:
    probe = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{SCHEDULE_LABEL}"],
                           capture_output=True, check=False)
    return {"label": SCHEDULE_LABEL, "plistExists": SCHEDULE_PLIST.is_file(), "loaded": probe.returncode == 0}


def schedule_plist() -> bytes:
    """Hourly at :15. launchd fires a slot missed while asleep on wake; after a shutdown the next hour does it."""
    return plistlib.dumps({
        "Label": SCHEDULE_LABEL,
        "ProgramArguments": [str(LAYOUT.venv_python), str(Path(__file__).resolve()), "run"],
        "WorkingDirectory": str(LAYOUT.host_root),
        "StartCalendarInterval": {"Minute": NIGHT_MINUTE},
        "ProcessType": "Standard",
        "EnvironmentVariables": {"HOME": str(LAYOUT.home), "LANG": "en_US.UTF-8",
                                 "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        "StandardOutPath": str(LAYOUT.logs_dir / "launchd-nightly-backup.stdout.log"),
        "StandardErrorPath": str(LAYOUT.logs_dir / "launchd-nightly-backup.stderr.log"),
    })


def set_schedule(enabled: bool) -> dict:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{SCHEDULE_LABEL}"], capture_output=True, check=False)
    if enabled:
        SCHEDULE_PLIST.parent.mkdir(parents=True, exist_ok=True)
        SCHEDULE_PLIST.write_bytes(schedule_plist())
        subprocess.run(["/bin/launchctl", "bootstrap", domain, str(SCHEDULE_PLIST)], capture_output=True, check=True)
    else:
        SCHEDULE_PLIST.unlink(missing_ok=True)
    return {"status": "completed", **schedule_status()}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    sub.add_parser("verify-attachments").add_argument("--directory", required=True)
    mirror = sub.add_parser("mirror").add_subparsers(dest="change", required=True)
    mirror.add_parser("set").add_argument("--directory", required=True)
    mirror.add_parser("clear")
    sub.add_parser("schedule").add_argument("change", choices=("status", "enable", "disable"))
    args = parser.parse_args()
    LAYOUT.require_running_copy()
    try:
        if args.action == "run":
            result = action_run()
        elif args.action == "status":
            result = action_status()
        elif args.action == "verify-attachments":
            directory = Path(args.directory)
            checked = read_snapshot(directory, directory.parent, full=True)
            result = {"status": "completed", "action": args.action, **checked, "problemBlobs": len(checked["problemBlobs"])}
        elif args.action == "mirror" and args.change == "set":
            result = set_mirror(Path(args.directory))
        elif args.action == "mirror":
            MIRROR_CONFIG.unlink(missing_ok=True)
            result = {"status": "completed", "mirror": "not_configured"}
        elif args.change == "status":
            result = schedule_status()
        else:
            result = set_schedule(args.change == "enable")
    except OperatorError as exc:
        result = {"status": "failed", "action": args.action, "phase": exc.phase, "reason": str(exc), **exc.extra}
    except Exception as exc:  # noqa: BLE001
        result = {"status": "failed", "action": args.action, "phase": "unexpected", "reason": type(exc).__name__}
    print(json.dumps({"at": op.now_utc().astimezone(op.SHANGHAI).isoformat(timespec="seconds"), **result},
                     ensure_ascii=False, indent=None if args.action == "run" else 2), flush=True)
    return 1 if result.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
