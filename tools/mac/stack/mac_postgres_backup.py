#!/usr/bin/env python3
"""Mac 本机运营管理系统业务数据库备份 operator（Windows django-postgres-maintenance.ps1 的 Mac 对应物）。

动作：
  status                                   只读：数据库、目标目录、空间、现有恢复点
  backup --execute                         一致性快照备份 → 复验 → 发布 → 三份受控轮换
  verify --backup-directory D --approved-manifest-sha256 S   独立复验

规则（对应 docs/运维/备份与存储/backup-retention.md 与 django-postgres-operations.md）：
- 只连接已运行且身份核验通过的 127.0.0.1:55432/teruisi_sales，不启停 PostgreSQL、Django、Worker 或其他服务。
- 复用仓库 tools/postgres-consistent-backup.py 的 collect_evidence（exported snapshot + pg_dump custom）；
  Mac 还原库不执行 no-new-keys 封闭 catalog 文本指纹比对（见 consistent_dump 说明）。
- 每个恢复点只含 teruisi-sales.dump、backup-manifest.json、backup-manifest.json.sha256，先以 .incomplete 生成并复验后原子发布。
- 正式恢复点根目录固定为 ~/运营管理系统业务数据，最多三份；state/protected.json 中的保护项占名额（最多两项）。
  新份复验成功前不淘汰旧份；无效、未知或被篡改的目录不删除，只报告。
- 不输出密码、连接串等敏感信息；结果为一个 JSON 回执。
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import errno
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stack_layout  # noqa: E402

os.umask(0o077)

LAYOUT = stack_layout.load()
BASE = LAYOUT.host_root
REPO = LAYOUT.app_root
EVIDENCE_TOOL = REPO / "tools/postgres-consistent-backup.py"
NO_KEY_MODULE = REPO / "tools/postgres_no_key_backup.py"
VENV_PYTHON = LAYOUT.venv_python
PG_ROOT = LAYOUT.pg_root
PG_BIN = LAYOUT.pg_bin
PG_DATA = LAYOUT.pg_data
PG_ADMIN_SECRET = PG_ROOT / "pg_admin.secret"
PG_PORT = 55432
DATABASE = "teruisi_sales"
SOURCE_ROLE = "postgres"

ARCHIVE_ROOT = LAYOUT.home / "运营管理系统业务数据"
STATE_DIR = LAYOUT.support_dir / "backup-state"
LOCK_PATH = STATE_DIR / "backup.lock"
AUDIT_PATH = STATE_DIR / "audit.jsonl"
PROTECTED_PATH = STATE_DIR / "protected.json"
SECRETS_KEY_PATH = PG_ROOT / "backup_secrets_archive.key"
SECRETS_ARCHIVE_ROOT = STATE_DIR / "runtime-secrets"
SECRETS_ARCHIVE_VERSION = "teruisi-runtime-secrets-archive-mac-v1"
SECRETS_FILE_RE = re.compile(r"^secrets-(daily-\d{8}T\d{6}Z-[0-9a-f]{12})\.enc$")
MAX_SECRET_ITEM_BYTES = 1024 * 1024
MAX_SECRETS_ARCHIVE_BYTES = 32 * 1024 * 1024
OPENSSL_BIN = Path("/usr/bin/openssl")

MAX_RESTORE_POINTS = 3
MAX_PROTECTED = 2
BACKUP_VERSION = "teruisi-postgres-daily-backup-mac-v1"
MAC_SOFTWARE_PLATFORM = "teruisi-mac-local-v1"
DUMP_NAME = "teruisi-sales.dump"
MANIFEST_NAME = "backup-manifest.json"
SIDECAR_NAME = "backup-manifest.json.sha256"
EXPECTED_FILES = {DUMP_NAME, MANIFEST_NAME, SIDECAR_NAME}
BACKUP_ID_RE = re.compile(r"^daily-\d{8}T\d{6}Z-[0-9a-f]{12}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SHANGHAI = ZoneInfo("Asia/Shanghai")
DUMP_TIMEOUT_SECONDS = 3600


class OperatorError(RuntimeError):
    def __init__(self, phase: str, message: str, **extra):
        super().__init__(message)
        self.phase = phase
        self.extra = extra


# ---------------------------------------------------------------- helpers

def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def audit(event: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    event = {"at": now_utc().isoformat(), **event}
    with AUDIT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")


def pg_env() -> dict:
    if not PG_ADMIN_SECRET.is_file():
        raise OperatorError("preflight", "缺少本机 PostgreSQL 管理凭据文件")
    password = PG_ADMIN_SECRET.read_text(encoding="utf-8").splitlines()[0].strip()
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update({
        "PGHOST": "127.0.0.1",
        "PGPORT": str(PG_PORT),
        "PGUSER": SOURCE_ROLE,
        "PGDATABASE": DATABASE,
        "PGPASSWORD": password,
        "PGAPPNAME": "teruisi_daily_backup_mac",
        "PGOPTIONS": f"-c statement_timeout={DUMP_TIMEOUT_SECONDS * 1000} "
                     f"-c idle_in_transaction_session_timeout={(DUMP_TIMEOUT_SECONDS + 60) * 1000}",
        "PGCLIENTENCODING": "UTF8",
    })
    return env


def run_helper(args: list[str], timeout: int) -> dict:
    completed = subprocess.run(
        [str(VENV_PYTHON), str(EVIDENCE_TOOL), *args],
        cwd=str(EVIDENCE_TOOL.parent), env=pg_env(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
    )
    text = (completed.stdout if completed.returncode == 0 else completed.stderr).decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text.splitlines()[-1]) if text else {}
    except json.JSONDecodeError:
        payload = {"status": "failed", "errorType": "UnparsableHelperOutput"}
    if completed.returncode != 0 or payload.get("status") != "completed":
        raise OperatorError("helper_" + args[0], "一致性备份 helper 失败",
                            helper={k: payload.get(k) for k in ("status", "errorType", "errorSha256")})
    return payload


def load_evidence_module():
    """导入仓库 helper（只读复用其 collect_evidence 等函数，不修改仓库代码）。"""
    import importlib.util
    sys.path.insert(0, str(EVIDENCE_TOOL.parent))
    spec = importlib.util.spec_from_file_location("teruisi_pcb", EVIDENCE_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def consistent_dump(output: Path) -> dict:
    """与 helper run_backup(no-new-keys) 相同的 exported snapshot + pg_dump 流程。

    差异：不执行 postgres_no_key_backup.collect 的封闭 catalog 文本指纹比对。
    Mac 库由 dump 还原而来，PostgreSQL 还原时会重写 CHECK 约束的 deparse 文本
    （语义等价），该逐字比对在还原库上必然失败；行数、迁移、revision、
    write authority 与 contentSha256 证据仍由 helper.collect_evidence 采集。
    """
    import psycopg
    helper = load_evidence_module()
    env = pg_env()
    conninfo = dict(host=env["PGHOST"], port=PG_PORT, user=SOURCE_ROLE, dbname=DATABASE,
                    password=env["PGPASSWORD"], application_name=env["PGAPPNAME"],
                    options=env["PGOPTIONS"], client_encoding="UTF8")
    try:
        with psycopg.connect(**conninfo) as connection:
            connection.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_export_snapshot()")
                snapshot = str(cursor.fetchone()[0])
                protected = helper._protected_ai_preflight(cursor)
            evidence = helper.collect_evidence(connection, expected_database=DATABASE, expected_user=SOURCE_ROLE)
            completed = subprocess.run([
                str(PG_BIN / "pg_dump"), "--host=127.0.0.1", f"--port={PG_PORT}",
                f"--username={SOURCE_ROLE}", f"--dbname={DATABASE}", "--format=custom", "--compress=6",
                "--lock-wait-timeout=5000", f"--snapshot={snapshot}", f"--file={output}",
            ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=DUMP_TIMEOUT_SECONDS, env=env, check=False)
            if completed.returncode != 0:
                raise OperatorError("consistent_dump", "pg_dump 失败",
                                    diagnosticSha256=hashlib.sha256(completed.stderr[:65536]).hexdigest())
            if not output.is_file() or output.stat().st_size < 1:
                raise OperatorError("consistent_dump", "pg_dump 生成空归档")
            connection.commit()
    except subprocess.TimeoutExpired:
        raise OperatorError("consistent_dump", "pg_dump 超时") from None
    except OperatorError:
        raise
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        raise OperatorError("consistent_dump", "一致性快照或证据采集失败", errorType=type(exc).__name__,
                            errorSha256=hashlib.sha256(message.encode()).hexdigest()) from None
    return {
        "snapshotIdSha256": hashlib.sha256(snapshot.encode("utf-8")).hexdigest(),
        "evidence": evidence,
        "macProfile": {
            "profile": "mac-restored-catalog-v1",
            "closedCatalogFingerprint": "not_applied_restored_catalog_deparse_drift",
            "protectedAiMigrationsPresent": bool(protected.get("appliedProtectedMigrations")),
            "dumpIncludesOwnersAndPrivileges": True,
        },
    }


def pg_restore_list(dump: Path) -> int:
    completed = subprocess.run([str(PG_BIN / "pg_restore"), "--list", str(dump)],
                               env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800, check=False)
    if completed.returncode != 0:
        raise OperatorError("archive_list", "pg_restore --list 失败")
    return len(completed.stdout.decode("utf-8", "replace").splitlines())


def assert_no_links(path: Path) -> None:
    """路径自身及所有祖先都不能是符号链接（Mac 上的重解析点对应物）。"""
    p = path
    while True:
        if p.is_symlink():
            raise OperatorError("preflight", "检测到不允许的符号链接路径")
        if p.parent == p:
            break
        p = p.parent
    if path.exists() and path.resolve() != path:
        raise OperatorError("preflight", "路径解析结果与固定路径不一致")


# ---------------------------------------------------------------- preflight

def postgres_identity() -> dict:
    ready = subprocess.run([str(PG_BIN / "pg_isready"), "-h", "127.0.0.1", "-p", str(PG_PORT), "-d", DATABASE],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if ready.returncode != 0:
        raise OperatorError("preflight", "PostgreSQL 55432 未就绪（本工具不会启动数据库）")
    lsof = subprocess.run(["lsof", "-nP", f"-iTCP:{PG_PORT}", "-sTCP:LISTEN", "-Fp"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, text=True)
    pids = sorted({int(line[1:]) for line in lsof.stdout.splitlines() if line.startswith("p")})
    if len(pids) != 1:
        raise OperatorError("preflight", "55432 监听进程不唯一或缺失")
    # postmaster.pid：第 1 行 PID、第 2 行数据目录、第 4 行端口（ps 输出会转义中文路径，不用它比对）。
    try:
        lines = (PG_DATA / "postmaster.pid").read_text(encoding="utf-8").splitlines()
        pid_ok = int(lines[0]) == pids[0]
        data_ok = Path(lines[1]) == PG_DATA
        port_ok = int(lines[3]) == PG_PORT
    except (OSError, ValueError, IndexError):
        pid_ok = data_ok = port_ok = False
    if not (pid_ok and data_ok and port_ok):
        raise OperatorError("preflight", "55432 监听进程不是本机受控 PostgreSQL 17 / pgdata")
    return {"listenerPid": pids[0], "port": PG_PORT, "database": DATABASE}


def free_bytes(path: Path) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def preflight() -> dict:
    for tool in (VENV_PYTHON, EVIDENCE_TOOL, NO_KEY_MODULE, PG_BIN / "pg_dump", PG_BIN / "pg_restore"):
        if not tool.is_file():
            raise OperatorError("preflight", f"缺少受控运行工具：{tool.name}")
    assert_no_links(ARCHIVE_ROOT.parent)
    if ARCHIVE_ROOT.exists():
        assert_no_links(ARCHIVE_ROOT)
        if not ARCHIVE_ROOT.is_dir():
            raise OperatorError("preflight", "备份根路径不是目录")
    identity = postgres_identity()
    return identity


# ---------------------------------------------------------------- archive verification

def read_archive(directory: Path, approved_sha: str | None = None, full: bool = True,
                 *, imported: bool = False, root: Path | None = None) -> dict:
    """完整复验一个恢复点；失败抛 OperatorError。root 供夜间备份复验外置盘上的副本。"""
    directory = Path(directory)
    root = root or (LAYOUT.runtime_dir / "backups/postgres-imports" if imported else ARCHIVE_ROOT)
    if directory.parent != root:
        raise OperatorError("verify", "备份目录不是固定根目录的直接子目录")
    assert_no_links(directory)
    if not directory.is_dir() or not BACKUP_ID_RE.match(directory.name):
        raise OperatorError("verify", "备份目录名或类型无效")
    entries = {e.name: e for e in os.scandir(directory)}
    if set(entries) != EXPECTED_FILES:
        raise OperatorError("verify", "备份目录文件集合不是固定三文件")
    for e in entries.values():
        if e.is_symlink() or not e.is_file(follow_symlinks=False):
            raise OperatorError("verify", "备份文件不是普通文件")
    manifest_path = directory / MANIFEST_NAME
    manifest_sha = sha256_file(manifest_path)
    sidecar = (directory / SIDECAR_NAME).read_text(encoding="utf-8").strip()
    if sidecar != manifest_sha:
        raise OperatorError("verify", "manifest sidecar 摘要不一致")
    if approved_sha is not None and approved_sha != manifest_sha:
        raise OperatorError("verify", "manifest 摘要与批准值不一致")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "completed" or manifest.get("backupId") != directory.name:
        raise OperatorError("verify", "manifest 状态或 backupId 不匹配")
    if manifest.get("database", {}).get("name") != DATABASE:
        raise OperatorError("verify", "manifest 数据库身份不匹配")
    dump = manifest.get("dump", {})
    dump_path = directory / DUMP_NAME
    if dump.get("fileName") != DUMP_NAME or dump_path.stat().st_size != dump.get("sizeBytes"):
        raise OperatorError("verify", "dump 大小不匹配")
    result = {"backupDirectory": str(directory), "backupId": directory.name, "manifestSha256": manifest_sha,
              "completedAt": manifest.get("completedAt"), "dumpSizeBytes": dump.get("sizeBytes")}
    if full:
        if sha256_file(dump_path) != dump.get("sha256"):
            raise OperatorError("verify", "dump SHA-256 不匹配")
        count = pg_restore_list(dump_path)
        if count != dump.get("archiveEntryCount"):
            raise OperatorError("verify", "pg_restore --list 条目数不匹配")
        result["archiveEntryCount"] = count
        result["dumpSha256"] = dump.get("sha256")
        result["contentSha256"] = manifest.get("evidence", {}).get("contentSha256")
    return result


def shanghai_date(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        return dt.datetime.fromisoformat(iso).astimezone(SHANGHAI).date().isoformat()
    except ValueError:
        return None


def inventory(full: bool, root: Path | None = None) -> tuple[list[dict], list[dict]]:
    root = root or ARCHIVE_ROOT
    valid, invalid = [], []
    if not root.exists():
        return valid, invalid
    for e in sorted(os.scandir(root), key=lambda x: x.name):
        if e.name.startswith("."):
            continue
        path = root / e.name
        try:
            valid.append(read_archive(path, full=full, root=root))
        except OperatorError as exc:
            invalid.append({"path": str(path), "reason": str(exc)})
        except Exception as exc:  # noqa: BLE001
            invalid.append({"path": str(path), "reason": type(exc).__name__})
    valid.sort(key=lambda r: r.get("completedAt") or "")
    return valid, invalid


def load_protected() -> list[dict]:
    if not PROTECTED_PATH.exists():
        return []
    data = json.loads(PROTECTED_PATH.read_text(encoding="utf-8"))
    items = data.get("protected", [])
    if len(items) > MAX_PROTECTED:
        raise OperatorError("retention", "保护项超过两份上限")
    return items


# ---------------------------------------------------------------- runtime secrets archive

def runtime_secret_slots() -> tuple[tuple[str, Path], ...]:
    """受控运行密钥归档的逻辑槽位映射（外层元数据与审计永不暴露宿主机绝对路径）。"""
    return (
        ("app_dev_vars", REPO / ".dev.vars"),
        ("pg_admin_secret", PG_ROOT / "pg_admin.secret"),
        ("pg_service_roles", PG_ROOT / "service_roles.secret.json"),
        ("django_secret_key", PG_ROOT / "django_secret_key.secret"),
        ("dws_bridge_secret", PG_ROOT / "dws_bridge.secret"),
        ("ai_browser_secret", PG_ROOT / "ai_browser.secret"),
        ("work_trace_bridge_secret", PG_ROOT / "work_trace_bridge.secret"),
        ("dingtalk_bot_credentials", PG_ROOT / "dingtalk-bot.mac.json"),
        ("dingtalk_ask_config", PG_ROOT / "dingtalk-ask.json"),
        ("staff_entry_env", LAYOUT.runtime_dir / "config/staff-entry.env"),
        ("staff_login_env", LAYOUT.runtime_dir / "config/staff-login.env"),
    )


def _read_fd_bounded(fd: int, max_bytes: int, too_large_message: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise OperatorError("secrets_archive", too_large_message)
        chunks.append(chunk)
    return b"".join(chunks)


def _write_fd_0600(fd: int, payload: bytes) -> None:
    with os.fdopen(fd, "wb") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def _read_secrets_master_key(key_path: Path) -> bytes | None:
    try:
        fd = os.open(str(key_path), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OperatorError("secrets_archive", "运行密钥主密钥路径含符号链接") from None
        raise OperatorError("secrets_archive", "无法读取运行密钥主密钥") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OperatorError("secrets_archive", "运行密钥主密钥不是普通文件")
        if st.st_uid != os.getuid():
            raise OperatorError("secrets_archive", "运行密钥主密钥属主不匹配")
        if st.st_size > 4096:
            raise OperatorError("secrets_archive", "运行密钥主密钥文件过大")
        if (st.st_mode & 0o077) != 0:
            os.fchmod(fd, 0o600)
        raw = _read_fd_bounded(fd, 4096, "运行密钥主密钥文件过大")
    finally:
        os.close(fd)
    try:
        hex_text = raw.decode("ascii").strip()
        if len(hex_text) != 64:
            raise ValueError("invalid_key_len")
        return bytes.fromhex(hex_text)
    except ValueError:
        raise OperatorError("secrets_archive", "运行密钥主密钥格式无效") from None


def ensure_secrets_master_key(key_path: Path | None = None) -> bytes:
    """以 0600 + O_NOFOLLOW 原子读取或创建 32 字节 hex 主包装密钥（仅存 PG_ROOT，永不拷入外置盘）。"""
    target = Path(key_path) if key_path is not None else SECRETS_KEY_PATH
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    assert_no_links(target.parent)
    existing = _read_secrets_master_key(target)
    if existing is not None:
        return existing

    val = secrets.token_hex(32)
    tmp = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        _write_fd_0600(fd, (val + "\n").encode("ascii"))
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise

    try:
        try:
            os.link(str(tmp), str(target))
            assert_no_links(target)
            os.chmod(str(target), 0o600)
            return bytes.fromhex(val)
        except FileExistsError:
            raced = _read_secrets_master_key(target)
            if raced is not None:
                return raced
            os.replace(str(tmp), str(target))
            assert_no_links(target)
            os.chmod(str(target), 0o600)
            return bytes.fromhex(val)
    finally:
        tmp.unlink(missing_ok=True)


def _derive_secrets_subkeys(master: bytes) -> tuple[str, bytes]:
    enc_key = hmac.new(master, b"enc-v1", hashlib.sha256).hexdigest()
    mac_key = hmac.new(master, b"mac-v1", hashlib.sha256).digest()
    return enc_key, mac_key


def _secrets_envelope_mac(mac_key: bytes, envelope: dict) -> str:
    canonical = json.dumps(
        {
            "version": envelope["version"],
            "backupId": envelope["backupId"],
            "createdAt": envelope["createdAt"],
            "itemCount": envelope["itemCount"],
            "ciphertextBase64": envelope["ciphertextBase64"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(mac_key, canonical, hashlib.sha256).hexdigest()


def _openssl_crypt(data: bytes, enc_key: str, *, decrypt: bool) -> bytes:
    if not OPENSSL_BIN.is_file():
        raise OperatorError("secrets_archive", "缺少受控加密工具 openssl")
    r_fd, w_fd = os.pipe()
    try:
        with os.fdopen(w_fd, "wb") as w_fh:
            w_fh.write((enc_key + "\n").encode("ascii"))
            w_fh.flush()
        cmd = [
            str(OPENSSL_BIN),
            "enc",
            *(["-d"] if decrypt else []),
            "-aes-256-cbc",
            "-pbkdf2",
            "-iter",
            "200000",
            "-md",
            "sha256",
            "-salt",
            "-pass",
            f"fd:{r_fd}",
        ]
        completed = subprocess.run(
            cmd,
            input=data,
            pass_fds=(r_fd,),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise OperatorError("secrets_archive", "运行密钥加解密超时") from None
    finally:
        os.close(r_fd)
    if completed.returncode != 0:
        raise OperatorError("secrets_archive", "运行密钥解密失败" if decrypt else "运行密钥加密失败")
    return completed.stdout


def _collect_runtime_secret_items() -> dict[str, dict]:
    items: dict[str, dict] = {}
    for slot, path in runtime_secret_slots():
        if path.parent.exists() and path.parent.resolve() != path.parent:
            continue
        try:
            fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        except NotADirectoryError:
            continue
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOENT, errno.ENOTDIR):
                continue
            raise OperatorError("secrets_archive", f"读取运行密钥槽位 {slot} 失败") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                continue
            raw = _read_fd_bounded(fd, MAX_SECRET_ITEM_BYTES, f"运行密钥槽位 {slot} 超过单文件大小上限")
            mode_str = f"{st.st_mode & 0o777:04o}"
        finally:
            os.close(fd)
        items[slot] = {
            "contentBase64": base64.b64encode(raw).decode("ascii"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "sizeBytes": len(raw),
            "mode": mode_str,
        }
    return items


def archive_runtime_secrets(backup_id: str) -> dict:
    """将受控运行密钥打包加密为 STATE_DIR/runtime-secrets/secrets-<backup_id>.enc（0600）。"""
    if not BACKUP_ID_RE.match(backup_id or ""):
        raise OperatorError("secrets_archive", "运行密钥归档 backupId 无效")
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    assert_no_links(STATE_DIR)
    SECRETS_ARCHIVE_ROOT.mkdir(mode=0o700, parents=False, exist_ok=True)
    assert_no_links(SECRETS_ARCHIVE_ROOT)
    os.chmod(SECRETS_ARCHIVE_ROOT, 0o700)

    master = ensure_secrets_master_key()
    enc_key, mac_key = _derive_secrets_subkeys(master)
    items = _collect_runtime_secret_items()
    created_at = now_utc().isoformat()
    plaintext = json.dumps(
        {
            "version": SECRETS_ARCHIVE_VERSION,
            "backupId": backup_id,
            "createdAt": created_at,
            "items": items,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    ciphertext = _openssl_crypt(plaintext, enc_key, decrypt=False)
    envelope = {
        "version": SECRETS_ARCHIVE_VERSION,
        "backupId": backup_id,
        "createdAt": created_at,
        "itemCount": len(items),
        "ciphertextBase64": base64.b64encode(ciphertext).decode("ascii"),
    }
    envelope["hmacSha256"] = _secrets_envelope_mac(mac_key, envelope)
    encoded_envelope = (json.dumps(envelope, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    target = SECRETS_ARCHIVE_ROOT / f"secrets-{backup_id}.enc"
    tmp = SECRETS_ARCHIVE_ROOT / f".secrets-{backup_id}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        _write_fd_0600(fd, encoded_envelope)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        os.replace(str(tmp), str(target))
        assert_no_links(target)
        os.chmod(str(target), 0o600)
    finally:
        tmp.unlink(missing_ok=True)

    archive_sha = sha256_file(target)
    audit({
        "event": "secrets_archive_created",
        "backupId": backup_id,
        "itemCount": len(items),
        "sha256": archive_sha,
    })
    return {"status": "completed", "itemCount": len(items), "sha256": archive_sha}


def decrypt_runtime_secrets_archive(archive_path: Path, key_path: Path | None = None) -> dict:
    """先校验 Encrypt-then-MAC 签名，再使用主包装密钥解密运行密钥归档。"""
    archive_path = Path(archive_path)
    try:
        fd = os.open(str(archive_path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OperatorError("secrets_archive", "运行密钥归档路径含符号链接") from None
        raise OperatorError("secrets_archive", "无法读取运行密钥归档") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OperatorError("secrets_archive", "运行密钥归档不是普通文件")
        raw = _read_fd_bounded(fd, MAX_SECRETS_ARCHIVE_BYTES, "运行密钥归档超过大小上限")
    finally:
        os.close(fd)

    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise OperatorError("secrets_archive", "运行密钥归档格式损坏") from None
    if (
        not isinstance(envelope, dict)
        or envelope.get("version") != SECRETS_ARCHIVE_VERSION
        or not isinstance(envelope.get("backupId"), str)
        or not isinstance(envelope.get("createdAt"), str)
        or type(envelope.get("itemCount")) is not int
        or not isinstance(envelope.get("ciphertextBase64"), str)
        or not isinstance(envelope.get("hmacSha256"), str)
    ):
        raise OperatorError("secrets_archive", "运行密钥归档信封字段不完整")

    target_key_path = Path(key_path) if key_path is not None else SECRETS_KEY_PATH
    master = _read_secrets_master_key(target_key_path)
    if master is None:
        raise OperatorError("secrets_archive", "缺少运行密钥主密钥文件")
    enc_key, mac_key = _derive_secrets_subkeys(master)

    expected_mac = _secrets_envelope_mac(mac_key, envelope)
    if not hmac.compare_digest(expected_mac, envelope["hmacSha256"]):
        raise OperatorError("secrets_archive", "运行密钥归档 HMAC 校验失败")

    try:
        ciphertext = base64.b64decode(envelope["ciphertextBase64"].encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        raise OperatorError("secrets_archive", "运行密钥归档密文编码无效") from None

    plaintext = _openssl_crypt(ciphertext, enc_key, decrypt=True)
    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise OperatorError("secrets_archive", "运行密钥归档明文载荷无效") from None
    if (
        not isinstance(payload, dict)
        or payload.get("version") != SECRETS_ARCHIVE_VERSION
        or payload.get("backupId") != envelope["backupId"]
        or not isinstance(payload.get("items"), dict)
        or len(payload["items"]) != envelope["itemCount"]
    ):
        raise OperatorError("secrets_archive", "运行密钥归档内容校验失败")

    decoded_items: dict[str, bytes] = {}
    for slot, meta in payload["items"].items():
        if not isinstance(slot, str) or not isinstance(meta, dict) or not isinstance(meta.get("contentBase64"), str):
            raise OperatorError("secrets_archive", "运行密钥归档条目结构无效")
        try:
            content = base64.b64decode(meta["contentBase64"].encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            raise OperatorError("secrets_archive", "运行密钥归档条目编码无效") from None
        if hashlib.sha256(content).hexdigest() != meta.get("sha256") or len(content) != meta.get("sizeBytes"):
            raise OperatorError("secrets_archive", "运行密钥归档条目摘要不匹配")
        decoded_items[slot] = content

    return {
        "version": payload["version"],
        "backupId": payload["backupId"],
        "createdAt": payload["createdAt"],
        "items": decoded_items,
    }


def rotate_runtime_secrets_archives(keep_backup_ids: set[str]) -> list[str]:
    """按保留的恢复点 backupId 集合同步清理超额旧 .enc 文件。"""
    if not SECRETS_ARCHIVE_ROOT.exists():
        return []
    assert_no_links(SECRETS_ARCHIVE_ROOT)
    if not SECRETS_ARCHIVE_ROOT.is_dir():
        return []
    removed: list[str] = []
    for entry in sorted(os.scandir(SECRETS_ARCHIVE_ROOT), key=lambda item: item.name):
        match = SECRETS_FILE_RE.match(entry.name)
        if not match or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
        bid = match.group(1)
        if bid in keep_backup_ids:
            continue
        (SECRETS_ARCHIVE_ROOT / entry.name).unlink()
        removed.append(bid)
        audit({"event": "secrets_retention_remove", "backupId": bid})
    return removed


# ---------------------------------------------------------------- actions

def action_status() -> dict:
    identity = preflight()
    valid, invalid = inventory(full=False)
    today = now_utc().astimezone(SHANGHAI).date().isoformat()
    return {
        "status": "completed", "action": "status", "database": identity,
        "archiveRoot": str(ARCHIVE_ROOT), "archiveRootExists": ARCHIVE_ROOT.exists(),
        "freeBytes": free_bytes(ARCHIVE_ROOT if ARCHIVE_ROOT.exists() else ARCHIVE_ROOT.parent),
        "shanghaiToday": today,
        "restorePoints": [{**v, "shanghaiDate": shanghai_date(v.get("completedAt"))} for v in valid],
        "invalidEntries": invalid,
        "protected": load_protected(),
    }


def retention(new_dir: Path) -> dict:
    """受控轮换：保护恢复点（最多 2 份）与日常滚动恢复点（最多 3 份）分开计数。

    先完整复验全部保留项，再删除超额的已验证未保护旧份，并同步轮换运行密钥加密归档。
    """
    protected = load_protected()
    protected_dirs = {p.get("backupDirectory"): p.get("manifestSha256") for p in protected}
    valid, invalid = inventory(full=True)
    by_dir = {v["backupDirectory"]: v for v in valid}
    if str(new_dir) not in by_dir:
        raise OperatorError("retention", "新备份在轮换盘点时未通过复验，不淘汰任何旧份")
    for d, sha in protected_dirs.items():
        if d not in by_dir or by_dir[d]["manifestSha256"] != sha:
            raise OperatorError("retention", "保护项丢失或摘要不符，不淘汰任何旧份")
    keep = set(protected_dirs)
    rolling_kept = 0
    for v in sorted(valid, key=lambda r: (r.get("completedAt") or "", r.get("backupId") or ""), reverse=True):
        d = v["backupDirectory"]
        if d in protected_dirs:
            continue
        if rolling_kept >= MAX_RESTORE_POINTS:
            break
        keep.add(d)
        rolling_kept += 1
    removed = []
    for v in valid:
        d = v["backupDirectory"]
        if d in keep:
            continue
        again = read_archive(Path(d), approved_sha=v["manifestSha256"], full=False)
        shutil.rmtree(d)
        removed.append({"backupDirectory": d, "manifestSha256": again["manifestSha256"]})
        audit({"event": "retention_remove", **removed[-1]})
    removed_secrets = rotate_runtime_secrets_archives({Path(d).name for d in keep})
    return {"status": "completed", "kept": sorted(keep), "removed": removed,
            "removedSecrets": removed_secrets,
            "invalidEntriesNotTouched": invalid}


def action_backup(execute: bool) -> dict:
    # A backup must not straddle a release. Never read the migration checkout's Git HEAD.
    with (LAYOUT.runtime_dir / "mac-publish.lock").open("a") as publish:
        try:
            fcntl.flock(publish, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperatorError("lock", "正在发布，请稍后备份") from None
        return _backup_locked(execute)


def _backup_locked(execute: bool) -> dict:
    if not execute:
        raise OperatorError("request", "backup 需要 --execute")
    identity = preflight()
    ARCHIVE_ROOT.mkdir(mode=0o700, parents=False, exist_ok=True)
    assert_no_links(ARCHIVE_ROOT)

    capacity = run_helper(["capacity", "--expected-database", DATABASE, "--expected-user", SOURCE_ROLE,
                           "--port", str(PG_PORT)], timeout=120)
    required = int(capacity["databaseBytes"]) * 2 + (1 << 30)
    available = free_bytes(ARCHIVE_ROOT)
    if available < required:
        raise OperatorError("capacity", "磁盘空间不足", requiredBytes=required, availableBytes=available,
                            shortfallBytes=required - available)

    started = now_utc()
    backup_id = f"daily-{started.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"
    working = ARCHIVE_ROOT / f".{backup_id}.incomplete"
    final = ARCHIVE_ROOT / backup_id
    published = False
    audit({"event": "backup_start", "backupId": backup_id})
    try:
        working.mkdir(mode=0o700)
        dump_path = working / DUMP_NAME
        payload = consistent_dump(dump_path)
        entries = pg_restore_list(dump_path)
        if entries < 10:
            raise OperatorError("archive_list", "归档条目过少")
        receipt = LAYOUT.runtime_dir / "MAC-PUBLISHED.json"
        repo_head = None
        try:
            deployment = json.loads(receipt.read_text(encoding="utf-8"))
            if (isinstance(deployment, dict) and deployment.get("status") == "deployed_and_ready"
                    and re.fullmatch("[0-9a-f]{40}", str(deployment.get("commit", "")))):
                repo_head = deployment["commit"]
        except (OSError, ValueError):
            pass  # Missing release evidence must never prevent a database backup.
        manifest = {
            "version": BACKUP_VERSION,
            "status": "completed",
            "backupId": backup_id,
            "createdAt": started.isoformat(),
            "completedAt": now_utc().isoformat(),
            "database": {"name": DATABASE, "host": "127.0.0.1", "port": PG_PORT,
                         "sourceRole": SOURCE_ROLE, "consistency": "exported-snapshot"},
            "dump": {"fileName": DUMP_NAME, "sizeBytes": dump_path.stat().st_size,
                     "sha256": sha256_file(dump_path), "archiveEntryCount": entries,
                     "snapshotIdSha256": payload["snapshotIdSha256"]},
            "evidence": payload["evidence"],
            "software": {"platform": MAC_SOFTWARE_PLATFORM, "sourceRepoCommit": repo_head,
                         "versionSource": "lastSuccessfulPublish" if repo_head else "unknown",
                         "operatorScriptSha256": sha256_file(Path(__file__).resolve()),
                         "evidenceToolSha256": sha256_file(EVIDENCE_TOOL),
                         "noKeyModuleSha256": sha256_file(NO_KEY_MODULE),
                         "pgDumpSha256": sha256_file(PG_BIN / "pg_dump"),
                         "pgRestoreSha256": sha256_file(PG_BIN / "pg_restore")},
            "macProfile": payload["macProfile"],
        }
        manifest_path = working / MANIFEST_NAME
        tmp = working / (MANIFEST_NAME + ".tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, manifest_path)
        (working / SIDECAR_NAME).write_text(sha256_file(manifest_path) + "\n", encoding="utf-8")
        os.rename(working, final)
        published = True
        verified = read_archive(final, full=True)
        audit({"event": "backup_published", "backupId": backup_id, "manifestSha256": verified["manifestSha256"]})
    except BaseException:
        if not published and working.exists() and working.parent == ARCHIVE_ROOT \
                and working.name == f".{backup_id}.incomplete":
            shutil.rmtree(working)
        audit({"event": "backup_failed", "backupId": backup_id, "published": published})
        raise

    try:
        secrets_archive = archive_runtime_secrets(backup_id)
    except OperatorError as exc:
        secrets_archive = {"status": "failed", "phase": exc.phase, "reason": str(exc)}
        audit({"event": "secrets_archive_failed", "backupId": backup_id, "phase": exc.phase, "reason": str(exc)})
    except Exception as exc:  # noqa: BLE001
        secrets_archive = {"status": "failed", "phase": "secrets_archive", "reason": type(exc).__name__}
        audit({"event": "secrets_archive_failed", "backupId": backup_id, "errorType": type(exc).__name__})

    try:
        rotation = retention(final)
    except OperatorError as exc:
        rotation = {"status": "blocked", "phase": exc.phase, "reason": str(exc)}
    audit({"event": "retention", "status": rotation["status"]})
    return {
        "status": "completed", "action": "backup", "database": identity,
        "backupId": backup_id, "backupDirectory": str(final),
        "manifestSha256": verified["manifestSha256"], "dumpSha256": verified["dumpSha256"],
        "contentSha256": verified["contentSha256"], "dumpSizeBytes": verified["dumpSizeBytes"],
        "archiveEntryCount": verified["archiveEntryCount"], "completedAt": verified["completedAt"],
        "serviceStateChanged": False, "secretsArchive": secrets_archive, "retention": rotation,
        "releaseRetention": {"status": "not_applicable", "reason": "Mac 本机无 Worker 发布包保留链"},
    }


def action_verify(directory: str, approved: str) -> dict:
    if not SHA_RE.match(approved or ""):
        raise OperatorError("request", "verify 需要 64 位小写 --approved-manifest-sha256")
    preflight()
    result = read_archive(Path(directory), approved_sha=approved, full=True)
    return {"status": "completed", "action": "verify", **result}


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status")
    b = sub.add_parser("backup")
    b.add_argument("--execute", action="store_true")
    v = sub.add_parser("verify")
    v.add_argument("--backup-directory", required=True)
    v.add_argument("--approved-manifest-sha256", required=True)
    args = parser.parse_args()
    LAYOUT.require_running_copy()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if args.action == "status":
            result = action_status()
        else:
            with LOCK_PATH.open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise OperatorError("lock", "另一个备份/复验正在运行") from None
                if args.action == "backup":
                    result = action_backup(args.execute)
                else:
                    result = action_verify(args.backup_directory, args.approved_manifest_sha256)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except OperatorError as exc:
        print(json.dumps({"status": "failed", "action": args.action, "phase": exc.phase,
                          "reason": str(exc), **exc.extra}, ensure_ascii=False, indent=2))
        return 1
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        if "://" in message or "password" in message.lower():
            message = "redacted"
        print(json.dumps({"status": "failed", "action": args.action, "phase": "unexpected",
                          "errorType": type(exc).__name__, "reason": message[:300]}, ensure_ascii=False, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
