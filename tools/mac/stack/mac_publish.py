#!/usr/bin/env python3
"""TERUISI 运营管理系统 macOS 单人简化版一键发布与定时自动发布工具。

设计原则（面向单人 Mac 生产环境）：
- 极简高效：自动识别本次改动范围（仅前端/仅后端/含迁移/含自动化工具/纯文档），只重启必需组件；
- 绝对安全：永不覆盖 .dev.vars、.runtime/、.wrangler/（R2 附件）、node_modules/，
  且保留 backend/workflow/autoimport_rules.json 中每条规则的 Mac 本机 enabled 开关；
- 不中断抓数：5791 自动导入辅助服务忙碌时自动让路退出，不打断正在进行的店铺采集；
- 支持一键手动发布与每天固定时间定时自动发布（macOS LaunchAgent）。

发布语义：只发布发布来源检出（sourceRepo，默认外层开发仓库）当前 HEAD 的已跟踪文件；
定时发布（--scheduled）不拉取远端，来源有未提交改动时整次推迟。路径见 stack_layout.py。

用法：
  python mac_publish.py status
  python mac_publish.py publish [--pull] [--scheduled] [--force] [--include-dirty]
  python mac_publish.py schedule status
  python mac_publish.py schedule enable [--hour 3 --minute 30]
  python mac_publish.py schedule disable
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import uuid
import subprocess
import sys
import time
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mac_verify_stack as stack_script  # noqa: E402
import stack_layout  # noqa: E402
import staff_entry_control  # noqa: E402
from stack_process import (FrontendWorker, django_owned, acquire_lock, is_port_listening, wait_until,  # noqa: E402
                           confirmed_listeners, held_ports, port_released)

os.umask(0o077)

LAYOUT = stack_layout.load()
OUTER_REPO = LAYOUT.source_repo
MIGRATION_BASE = LAYOUT.host_root
INNER_REPO = LAYOUT.app_root
PG_ROOT = LAYOUT.pg_root
PG_PORT = 55432

RUNTIME_DIR = LAYOUT.runtime_dir
VENV_PYTHON = LAYOUT.venv_python
VENV_PIP = RUNTIME_DIR / "venv/bin/pip"
LOGS_DIR = LAYOUT.logs_dir
PUBLISH_LOG = LOGS_DIR / "mac-publish.log"
PUBLISH_LOCK = RUNTIME_DIR / "mac-publish.lock"
PAUSE_FILE = LAYOUT.pause_file
STACK_LOCK = LAYOUT.stack_lock_file
# The supervisor and the desktop app allow one start 420 seconds.
STACK_LOCK_WAIT_SECONDS = 450
PIDS_PATH = RUNTIME_DIR / "services.pids.json"
DJANGO_STOP_SECONDS = 20
WORKER = FrontendWorker(LAYOUT.app_root / "node_modules/vite/bin/vite.js", 3000)
PUBLISHED_RECEIPT = RUNTIME_DIR / "MAC-PUBLISHED.json"
# Present from before the first synced file until the receipt: the scope a failed publish still owes.
UNFINISHED_PUBLISH = RUNTIME_DIR / "mac-publish.unfinished.json"
DINGTALK_ENABLED_FILE = LAYOUT.dingtalk_enabled_file

VERIFY_STACK_SCRIPT = LAYOUT.script("mac_verify_stack.py")
AUTOIMPORT_HELPER_SCRIPT = LAYOUT.script("mac_autoimport_helper.sh")
DINGTALK_SERVICE_SCRIPT = LAYOUT.script("mac_dingtalk_service.py")
WORK_TRACE_INSTALL_SCRIPT = INNER_REPO / "tools/mac/install_work_trace_bridge.py"
WORK_TRACE_LABEL = "com.teruisi.work-trace-bridge"
WORK_TRACE_PLIST = LAYOUT.home / f"Library/LaunchAgents/{WORK_TRACE_LABEL}.plist"

NODE_BIN_DIR = LAYOUT.node_bin_dir
LOCAL_BIN_DIR = LAYOUT.local_bin_dir

SCHEDULE_LABEL = "com.teruisi.mac-auto-publish"
SCHEDULE_PLIST = LAYOUT.home / f"Library/LaunchAgents/{SCHEDULE_LABEL}.plist"

OPENER = build_opener(ProxyHandler({}))

PROTECTED_PREFIXES = (
    ".git/",
    ".runtime/",
    ".wrangler/",
    "node_modules/",
    "本机文件/",
    "tmp/",
    "outputs/",
    "dist/",
    ".next/",
    ".vite-sites-cache/",
)
PROTECTED_EXACT = frozenset({
    ".dev.vars",
    ".env",
    ".env.local",
    "config/dingtalk-replenishment.local.json",
})


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log_line(message: str) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{now_iso()}] {message}"
    print(line, flush=True)
    try:
        with PUBLISH_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def git_output(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def git_paths(repo: Path, *args: str) -> list[str]:
    """`git ls-files` names, verbatim. Without -z git quotes non-ASCII names
    ("\\346\\234..."), no such file exists, and the file was never published."""
    res = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", *args],
                         capture_output=True, encoding="utf-8", check=True)
    return [name for name in res.stdout.split("\0") if name]


def read_receipt() -> dict:
    if PUBLISHED_RECEIPT.is_file():
        try:
            return json.loads(PUBLISHED_RECEIPT.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def read_unfinished() -> dict:
    if not UNFINISHED_PUBLISH.is_file():
        return {}
    return json.loads(UNFINISHED_PUBLISH.read_text(encoding="utf-8"))  # unreadable: stop, a person looks


def is_protected(rel_path: str) -> bool:
    # Only strip a leading "./" or "/": str.lstrip("./") would also eat the dot of
    # ".dev.vars" or ".runtime/" and silently disable those protections.
    norm = rel_path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if norm in PROTECTED_EXACT:
        return True
    return any(norm.startswith(prefix) for prefix in PROTECTED_PREFIXES)


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


DRAIN = RUNTIME_DIR / "run/automation-drain.json"


def set_drain(token: str, phase: str) -> None:
    DRAIN.parent.mkdir(mode=0o700, exist_ok=True)
    record = {"version": "teruisi-automation-drain-v1", "phase": phase,
              "id": token, "runtimeRoot": str(RUNTIME_DIR)}
    temporary = DRAIN.with_name(f".drain-{token}")
    temporary.write_text(json.dumps(record), encoding="utf-8")
    temporary.replace(DRAIN)


def check_helper_idle(token: str = "") -> tuple[bool, str]:
    if not is_port_listening(5791):
        try:
            if confirmed_listeners(5791):
                return False, "5791 监听进程无响应"
        except RuntimeError:
            return False, "5791 状态无法核实"
        pid_file = RUNTIME_DIR / "autoimport-helper.pid"
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                if pid <= 1:
                    return False, "5791 进程记录无效"
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except (ValueError, OSError):
                return False, "5791 进程状态无法确认"
            else:
                return False, "5791 正在启动或无法应答"
        return True, "not_running"
    req = Request("http://127.0.0.1:5791/health", headers={"Accept": "application/json"})
    try:
        with OPENER.open(req, timeout=5) as resp:
            data = json.loads(resp.read(1024 * 1024).decode("utf-8"))
        pid = int((RUNTIME_DIR / "autoimport-helper.pid").read_text().strip())
        if (data.get("ok") is not True or data.get("helperPid") != pid
                or set(confirmed_listeners(5791)) != {pid}):
            return False, "5791 进程身份不明"
        if token and (data.get("drain") or {}).get("id") != token:
            return False, "5791 未确认暂停领取"
        if data.get("busy") is not False or data.get("activeWorkflow") or data.get("storeExecutions") != []:
            return False, "5791 仍有任务，稍后再发布"
        return True, "idle"
    except Exception:
        return False, "5791 状态无法核实"


def list_outer_source_files(include_dirty: bool) -> list[str]:
    files = git_paths(OUTER_REPO)
    if include_dirty:
        files += git_paths(OUTER_REPO, "--others", "--exclude-standard")
    result = []
    seen = set()
    for rel in files:
        if rel in seen or is_protected(rel):
            continue
        seen.add(rel)
        if (OUTER_REPO / rel).is_file():
            result.append(rel)
    return sorted(result)


def merge_autoimport_rules(src_path: Path, dst_path: Path) -> bytes:
    """同步新规则定义，同时严格保留 Mac 本机已配置的每条规则 enabled 状态。"""
    src_data = json.loads(src_path.read_text(encoding="utf-8"))
    if not dst_path.is_file():
        return (json.dumps(src_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    dst_data = json.loads(dst_path.read_text(encoding="utf-8"))
    local_enabled = {
        rule.get("ruleKey"): rule.get("enabled") is True
        for rule in (dst_data.get("rules") or [])
        if isinstance(rule, dict) and rule.get("ruleKey")
    }
    merged_rules = []
    for rule in (src_data.get("rules") or []):
        if isinstance(rule, dict):
            key = rule.get("ruleKey")
            item = dict(rule)
            if key in local_enabled:
                item["enabled"] = local_enabled[key]
            merged_rules.append(item)
    merged = dict(src_data)
    merged["rules"] = merged_rules
    return (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def compute_changes(include_dirty: bool) -> list[str]:
    changed = []
    for rel in list_outer_source_files(include_dirty):
        src = OUTER_REPO / rel
        dst = INNER_REPO / rel
        if rel == "backend/workflow/autoimport_rules.json":
            desired = merge_autoimport_rules(src, dst)
            current = dst.read_bytes() if dst.is_file() else b""
            if desired != current:
                changed.append(rel)
            continue
        if not dst.is_file() or file_sha256(src) != file_sha256(dst):
            changed.append(rel)
    return changed


def classify_scope(changed_files: list[str]) -> dict[str, bool]:
    scope = {
        "frontend": False,
        "backend": False,
        "migrations": False,
        "npmDeps": False,
        "pythonDeps": False,
        "helperTools": False,
        "dwsBridge": False,
        "workTraceBridge": False,
        "skillSync": False,
        "docsOnly": False,
    }
    for rel in changed_files:
        if rel in ("package.json", "package-lock.json"):
            scope["npmDeps"] = True
            scope["frontend"] = True
            scope["helperTools"] = True
        elif rel.startswith("backend/requirements"):
            scope["pythonDeps"] = True
            scope["backend"] = True
        elif rel.startswith("backend/"):
            scope["backend"] = True
            if "/migrations/" in rel and rel.endswith(".py"):
                scope["migrations"] = True
            if rel == "backend/ai_assistant/skill_packages.py":
                scope["skillSync"] = True
        elif rel.startswith(("app/", "worker/", "public/", "build/")) or rel in ("next.config.ts", "vite.config.ts", "postcss.config.mjs", "tsconfig.json"):
            scope["frontend"] = True
        elif rel.startswith(("lib/", "config/")):
            scope["frontend"] = True
            scope["helperTools"] = True
        elif rel == "tools/mac/dws_local_bridge.py":
            scope["dwsBridge"] = True
        elif rel in ("tools/mac/work_trace_local_bridge.py", "tools/mac/install_work_trace_bridge.py"):
            scope["workTraceBridge"] = True
        elif rel.startswith("tools/"):
            scope["helperTools"] = True
        elif rel.startswith(".agents/skills/"):
            scope["skillSync"] = True
    if changed_files and not any(v for k, v in scope.items() if k != "docsOnly"):
        scope["docsOnly"] = True
    return scope


def sync_files(changed_files: list[str]) -> int:
    count = 0
    for rel in changed_files:
        src = OUTER_REPO / rel
        dst = INNER_REPO / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if rel == "backend/workflow/autoimport_rules.json":
            dst.write_bytes(merge_autoimport_rules(src, dst))
        else:
            shutil.copy2(src, dst)
        count += 1
    return count


def run_migrations() -> None:
    admin_secret_path = PG_ROOT / "pg_admin.secret"
    django_secret = (PG_ROOT / "django_secret_key.secret").read_text(encoding="utf-8").strip()
    admin_pw = admin_secret_path.read_text(encoding="utf-8").strip()
    db_url = f"postgresql://postgres:{quote(admin_pw, safe='')}@127.0.0.1:{PG_PORT}/teruisi_sales?sslmode=disable&connect_timeout=5"
    env = {
        "PATH": f"{LOCAL_BIN_DIR}:{NODE_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(LAYOUT.home),
        "LANG": "en_US.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONUTF8": "1",
        "DJANGO_SETTINGS_MODULE": "teruisi_backend.settings",
        "TERUISI_DJANGO_ENVIRONMENT": "production",
        "TERUISI_MAC_RUNTIME": str(RUNTIME_DIR),
        "DJANGO_DEBUG": "false",
        "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost",
        "DJANGO_SECRET_KEY": django_secret,
        "TERUISI_DJANGO_INTERNAL_SECRET": uuid.uuid4().hex + uuid.uuid4().hex,
        "TERUISI_DJANGO_DATABASE_URL": db_url,
        "TERUISI_DJANGO_PROCESS_ROLE": "migration_writer",
        "TERUISI_DJANGO_EXPECT_READ_ONLY": "false",
    }
    log_line("检测到数据库结构迁移文件变动，执行 manage.py migrate ...")
    subprocess.run([str(VENV_PYTHON), "manage.py", "migrate", "--noinput"], cwd=str(INNER_REPO / "backend"), env=env, check=True)


def load_pids() -> dict:
    return json.loads(PIDS_PATH.read_text(encoding="utf-8")) if PIDS_PATH.is_file() else {}


def stop_worker(records: dict) -> None:
    recorded = int((records.get("worker") or {}).get("pid") or 0)
    stopped = WORKER.stop(recorded)
    if stopped and recorded not in stopped:
        log_line(f"记录的网页进程号 {recorded or '（无）'} 不是实际监听者，已停止本运行副本的网页进程 {stopped}。")


def start_stack() -> None:
    subprocess.run([str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "start"], cwd=str(MIGRATION_BASE), check=True)


def restart_worker_only() -> None:
    stop_worker(load_pids())
    start_stack()


def restart_django_and_worker(keep_worker: bool = False) -> None:
    # The check a publish runs before syncing, here for mac_control restart-full as well:
    # nothing is stopped while any service cannot be identified.
    stack_script.repair_django_records(note=log_line)
    records = load_pids()
    if not keep_worker:
        stop_worker(records)  # first: it refuses an unidentified process before any Django is stopped
    # Drain and stop Pi worker / Codex preview before stopping ai.writer:8112 so in-flight sessions
    # are not abruptly severed and the fresh stack starts them on the newly synced backend code.
    subprocess.run([str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "ai-stop-worker"], cwd=str(MIGRATION_BASE), check=False)
    django = [rec for rec in (records.get("django") or {}).values() if int(rec.get("pid", 0) or 0) > 0]
    # All are verified before any is signalled: one that cannot be identified stops none of them.
    owned = [rec for rec in django if django_owned(rec, LAYOUT.backend)]
    for rec in owned:
        try:
            os.kill(int(rec["pid"]), signal.SIGTERM)
        except OSError:
            pass
    # Start keeps a verified listener, so one surviving here would go on running the old code while the
    # publish reports success. Every service port is checked, not only the recorded ones.
    waiting = sorted({int(rec["port"]) for rec in django} | {service[1] for service in stack_script.SERVICES})

    def released() -> bool:
        waiting[:] = held_ports(waiting)
        return not waiting

    if not wait_until(released, DJANGO_STOP_SECONDS):
        raise RuntimeError(f"Django 端口 {waiting} 在 {DJANGO_STOP_SECONDS} 秒内未释放"
                           "（仍有监听者，或查不出监听者）")
    start_stack()


def restart_dws_bridge_only() -> None:
    subprocess.run([str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "dws-restart"], cwd=str(MIGRATION_BASE), check=True)


def _probe_work_trace_health(expected_digest: str) -> tuple[bool, str]:
    req = Request("http://127.0.0.1:5794/health", headers={"Accept": "application/json"})
    try:
        with OPENER.open(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if resp.status != 200 or data.get("ok") is not True:
            return False, f"http={resp.status}"
        got_digest = str(data.get("codeDigest") or "")
        if expected_digest and got_digest != expected_digest:
            return False, f"digest_mismatch:{got_digest[:12]}"
        return True, "verified"
    except Exception as exc:
        return False, type(exc).__name__


def refresh_work_trace_bridge_if_installed() -> tuple[bool, str]:
    """Idempotently verify/install, kickstart 5794 if installed, and verify /health + codeDigest."""
    if not WORK_TRACE_PLIST.is_file():
        log_line("提示：5794 本机工作痕迹桥 LaunchAgent 尚未安装，跳过重启（不阻断主发布）。")
        return False, "not_installed"
    if not WORK_TRACE_INSTALL_SCRIPT.is_file():
        log_line("警告：缺少 install_work_trace_bridge.py，跳过 5794 重启（不阻断主发布）。")
        return False, "install_script_missing"
    try:
        res = subprocess.run(
            [str(VENV_PYTHON), str(WORK_TRACE_INSTALL_SCRIPT), "--install", "--kickstart"],
            cwd=str(MIGRATION_BASE),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        log_line(f"警告：5794 本机工作痕迹桥重启异常（{type(exc).__name__}），不阻断主发布。")
        return False, f"exception:{type(exc).__name__}"
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit={res.returncode}").strip()[-300:]
        log_line(f"警告：5794 本机工作痕迹桥重启未成功（{detail}），不阻断主发布。")
        return False, detail

    wt_script = INNER_REPO / "tools/mac/work_trace_local_bridge.py"
    expected_digest = file_sha256(wt_script) if wt_script.is_file() else ""
    deadline = time.monotonic() + 12.0
    last_reason = "not_ready"
    while time.monotonic() < deadline:
        ok, last_reason = _probe_work_trace_health(expected_digest)
        if ok:
            log_line("已完成 5794 本机工作痕迹桥幂等安装、kickstart 及 /health + codeDigest 核验。")
            return True, "verified"
        time.sleep(0.3)
    log_line(f"警告：5794 重启后 12 秒内未通过 /health + codeDigest 核验（{last_reason}），不阻断主发布。")
    return False, f"health_verify_failed:{last_reason}"


def sync_local_skills_after_ready() -> tuple[bool, str]:
    res = subprocess.run(
        [str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "manage", "sync_local_skills"],
        cwd=str(MIGRATION_BASE),
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0:
        return True, (res.stdout or "").strip().splitlines()[0] if (res.stdout or "").strip() else "ok"
    detail = (res.stderr or res.stdout or "sync_local_skills_failed").strip()[-300:]
    return False, f"exit={res.returncode}: {detail}"


def restart_dingtalk_if_enabled() -> None:
    if not DINGTALK_ENABLED_FILE.is_file() or not DINGTALK_SERVICE_SCRIPT.is_file():
        return
    try:
        if json.loads(DINGTALK_ENABLED_FILE.read_text(encoding="utf-8")).get("enabled") is not True:
            return
    except Exception:
        return
    log_line("重启钉钉定时发布与只读问数进程以加载最新后端代码 ...")
    subprocess.run([str(VENV_PYTHON), str(DINGTALK_SERVICE_SCRIPT), "stop"], cwd=str(MIGRATION_BASE), check=False)
    subprocess.run([str(VENV_PYTHON), str(DINGTALK_SERVICE_SCRIPT), "enable"], cwd=str(MIGRATION_BASE), check=True)


def restart_helper_if_idle(token: str) -> bool:
    """Never issue a successful receipt if the helper did not reload."""
    idle, reason = check_helper_idle(token)
    if not idle:
        raise RuntimeError(f"5791 未重启，须核查运行版本：{reason}")
    log_line("重启 5791 自动导入辅助服务以加载最新工具脚本 ...")
    env = LAYOUT.helper_env()
    subprocess.run(["/bin/bash", str(AUTOIMPORT_HELPER_SCRIPT), "stop"], cwd=str(MIGRATION_BASE), env=env, check=True)
    if not wait_until(lambda: port_released(5791), 20):
        raise RuntimeError("5791 未释放")
    subprocess.run(["/bin/bash", str(AUTOIMPORT_HELPER_SCRIPT), "start"], cwd=str(MIGRATION_BASE), env=env, check=True)
    if not wait_until(lambda: check_helper_idle(token) == (True, "idle"), 45):
        raise RuntimeError("5791 重启后未确认暂停和就绪")
    return True


def do_status() -> None:
    outer_head = git_output(OUTER_REPO, "rev-parse", "HEAD")
    outer_subject = git_output(OUTER_REPO, "log", "-1", "--pretty=%s")
    outer_dirty = bool(git_output(OUTER_REPO, "status", "--porcelain"))
    receipt = read_receipt()
    changed = compute_changes(include_dirty=False)
    scope = classify_scope(changed)
    idle, helper_state = check_helper_idle()
    payload = {
        "outerHead": outer_head,
        "outerSubject": outer_subject,
        "outerDirty": outer_dirty,
        "lastPublishedCommit": receipt.get("commit"),
        "lastPublishedAt": receipt.get("publishedAt"),
        "pendingChangedFilesCount": len(changed),
        "pendingChangedFilesSample": changed[:20],
        "scope": scope,
        "helperIdle": idle,
        "helperState": helper_state,
        "autoPublishSchedule": schedule_status_dict(),
        "unfinishedPublish": read_unfinished(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))


@contextmanager
def maintenance_window(required: bool):
    """Caller owns mac-publish.lock. Keep the gate closed until readiness."""
    stack_lock = None
    activity_locks = []
    token = uuid.uuid4().hex
    draining = False
    if PAUSE_FILE.exists() or PAUSE_FILE.is_symlink() or DRAIN.exists() or DRAIN.is_symlink():
        raise RuntimeError("已有维护标记，须先核对上一次维护现场")
    # Pause first, then wait out a start the supervisor or the desktop app already began. Holding
    # their lock until the receipt is written keeps every other start out of this publish.
    PAUSE_FILE.write_text(now_iso() + "\n", encoding="utf-8")
    try:
        stack_lock = acquire_lock(STACK_LOCK, STACK_LOCK_WAIT_SECONDS)
        deferred = None if stack_lock else f"守护进程或桌面应用的服务启动在 {STACK_LOCK_WAIT_SECONDS} 秒内未结束"
        if not deferred and required:
            set_drain(token, "helpers")
            draining = True
            idle, helper_reason = check_helper_idle(token)
            if not idle:
                deferred = helper_reason
            else:
                # Keep report HTTP calls open until admitted background work finishes.
                for kind in ("background", "activity"):
                    if kind == "activity":
                        set_drain(token, "requests")
                    lease = acquire_lock(DRAIN.parent / f"automation-{kind}.lock", 5)
                    if not lease:
                        deferred = "等待在途请求或后台任务结束"
                        break
                    activity_locks.append(lease)
        yield token, deferred
    finally:
        for lease in activity_locks:
            lease.close()
        if draining and DRAIN.exists() and json.loads(DRAIN.read_text()).get("id") == token:
            DRAIN.unlink()
        PAUSE_FILE.unlink(missing_ok=True)
        if stack_lock:
            stack_lock.close()


def do_publish(pull: bool, scheduled: bool, force: bool, include_dirty: bool) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with PUBLISH_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log_line("已有发布任务正在执行，本次退出。")
            sys.exit(1)

        outer_dirty_lines = git_output(OUTER_REPO, "status", "--porcelain").splitlines()
        if scheduled and outer_dirty_lines:
            log_line(f"定时发布跳过：外层仓库存在 {len(outer_dirty_lines)} 处未提交改动，为避免误发半成品已推迟。")
            return

        if pull:
            if outer_dirty_lines:
                log_line("外层仓库有未提交改动，跳过 git pull。")
            else:
                log_line("正在同步远端 origin/main ...")
                subprocess.run(["git", "-C", str(OUTER_REPO), "fetch", "origin", "main"], check=True)
                subprocess.run(["git", "-C", str(OUTER_REPO), "merge", "--no-edit", "origin/main"], check=True)

        outer_head = git_output(OUTER_REPO, "rev-parse", "HEAD")
        outer_subject = git_output(OUTER_REPO, "log", "-1", "--pretty=%s")
        receipt = read_receipt()
        changed = compute_changes(include_dirty=include_dirty)
        unfinished = read_unfinished()

        if not changed and not unfinished and receipt.get("commit") == outer_head and not force:
            log_line(f"已是最新版本（{outer_head[:8]}：{outer_subject}），无需发布。")
            return

        scope = classify_scope(changed)
        if unfinished:
            # Its files are already synced, so they no longer show as a difference.
            for key, owed in unfinished["scope"].items():
                if owed and key != "docsOnly":
                    scope[key], scope["docsOnly"] = True, False
            log_line(f"上次发布（{unfinished['commit'][:8]}）没有完成，本次连同它的范围一起重启。")
        needs_maintenance = (
            scope["helperTools"]
            or scope["backend"]
            or scope["frontend"]
            or scope["dwsBridge"]
            or scope["workTraceBridge"]
            or scope["skillSync"]
        )
        with maintenance_window(needs_maintenance) as (token, deferred):
            if deferred:
                log_line(f"暂缓发布：{deferred}，待任务结束后再试。")
                if scheduled:
                    return
                sys.exit(2)
            if scope["frontend"] or scope["backend"]:
                WORKER.require_no_stranger()  # refuse before any file is synced
                stack_script.repair_django_records(note=log_line)  # likewise, after correcting stale pids

            log_line(f"开始发布 {outer_head[:8]}（{outer_subject}），差异文件 {len(changed)} 个，范围：{json.dumps(scope, ensure_ascii=False)}")
            if any(owed for key, owed in scope.items() if key != "docsOnly"):
                marker_tmp = UNFINISHED_PUBLISH.with_name(f".unfinished-{token}.tmp")
                marker_tmp.write_text(json.dumps({"commit": outer_head, "scope": scope}) + "\n", encoding="utf-8")
                marker_tmp.replace(UNFINISHED_PUBLISH)
            synced = sync_files(changed)
            log_line(f"已同步 {synced} 个文件到本机运行目录（已保留 .dev.vars / R2 / 运行时数据 / 本机店铺开关）。")

            if scope["npmDeps"]:
                log_line("检测到 package.json / package-lock.json 变动，更新前端依赖 ...")
                env = dict(os.environ, PATH=f"{NODE_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin")
                subprocess.run([str(NODE_BIN_DIR / "npm"), "ci", "--no-audit", "--no-fund"], cwd=str(INNER_REPO), env=env, check=True)

            if scope["pythonDeps"]:
                log_line("检测到 Python 依赖变动，更新虚拟环境依赖 ...")
                subprocess.run([str(VENV_PIP), "install", "-r", "backend/requirements-dingtalk.txt"], cwd=str(INNER_REPO), check=True)

            if scope["migrations"]:
                run_migrations()

            restarted = []
            restart_skipped = []
            if scope["backend"]:
                log_line("重启 23 个 Django 服务" + ("及 3000 前端 Worker" if scope["frontend"] else "（保留 PostgreSQL 与前端）") + " ...")
                restart_django_and_worker(keep_worker=not scope["frontend"])
                restarted.append("django")
                if scope["dwsBridge"]:
                    restarted.append("dws_bridge_5792")
                if scope["frontend"]:
                    restarted.append("worker")
                restart_dingtalk_if_enabled()
                restarted.append("dingtalk_if_enabled")
            elif scope["frontend"]:
                log_line("仅前端变动：热重启 3000 前端 Worker（保留 PostgreSQL 与全部 23 个 Django 服务）...")
                restart_worker_only()
                restarted.append("worker")
                if scope["dwsBridge"]:
                    log_line("检测到 5792 DWS 回环桥变动，重启 dws_local_bridge ...")
                    restart_dws_bridge_only()
                    restarted.append("dws_bridge_5792")
            elif scope["dwsBridge"]:
                log_line("检测到 5792 DWS 回环桥变动，重启 dws_local_bridge ...")
                restart_dws_bridge_only()
                restarted.append("dws_bridge_5792")

            work_trace_bridge_warning = ""
            if scope["workTraceBridge"]:
                wt_ok, wt_detail = refresh_work_trace_bridge_if_installed()
                if wt_ok:
                    restarted.append("work_trace_bridge_5794")
                elif wt_detail != "not_installed":
                    work_trace_bridge_warning = wt_detail

            if scope["helperTools"]:
                if not restart_helper_if_idle(token):
                    raise RuntimeError("5791 未确认重新加载，保留原发布回执")
                restarted.append("helper_5791")

            status_res = subprocess.run(
                [str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "status"],
                cwd=str(MIGRATION_BASE),
                capture_output=True,
                text=True,
                check=True,
            )
            if "PostgreSQL: running" not in status_res.stdout or "Django services ready: 23/23" not in status_res.stdout or "Worker (127.0.0.1:3000): ready" not in status_res.stdout:
                raise RuntimeError(f"发布后健康核验未全绿：\n{status_res.stdout}")

            skill_sync_warning = ""
            if scope["skillSync"]:
                log_line("检测到本地技能包或 skill_packages.py 变动，执行 manage.py sync_local_skills 同步至 PostgreSQL ...")
                synced_ok, sync_msg = sync_local_skills_after_ready()
                if synced_ok:
                    log_line(f"本地技能包同步完成：{sync_msg}")
                    restarted.append("sync_local_skills")
                else:
                    skill_sync_warning = sync_msg
                    log_line(f"警告：manage.py sync_local_skills 未完全成功（{sync_msg}）")

            ai_runtime_degraded = "AI runtime: unavailable" in status_res.stdout
            staff_ok, staff_detail = staff_entry_control.update_after_publish(LAYOUT, outer_head)
            if staff_detail != "disabled" and not staff_ok:
                log_line(f"警告：员工入口更新未成功（{staff_detail}），保留上一版本；主系统发布仍成功。")
            out_receipt = {
                "status": "deployed_and_ready",
                "commit": outer_head,
                "subject": outer_subject,
                "publishedAt": now_iso(),
                "mode": "scheduled" if scheduled else "manual",
                "syncedFilesCount": synced,
                "scope": scope,
                "restarted": restarted,
                "restartSkipped": restart_skipped,
                **({"aiRuntimeStatus": "unavailable"} if ai_runtime_degraded else {}),
                **({"skillSyncWarning": skill_sync_warning} if skill_sync_warning else {}),
                **({"workTraceBridgeWarning": work_trace_bridge_warning} if work_trace_bridge_warning else {}),
                **({"staffEntryStatus": "ok" if staff_ok else staff_detail} if staff_detail != "disabled" else {}),
            }
            receipt_tmp = PUBLISHED_RECEIPT.with_name(f".publish-{token}.tmp")
            receipt_tmp.write_text(json.dumps(out_receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            receipt_tmp.replace(PUBLISHED_RECEIPT)
            UNFINISHED_PUBLISH.unlink(missing_ok=True)
            log_line(f"发布成功：{outer_head[:8]} 已上线并完成全栈就绪核验（重启组件：{restarted or ['无/纯同步']}"
                     + (f"；因忙碌未重启：{restart_skipped}" if restart_skipped else "") + "）。")


def schedule_status_dict() -> dict[str, object]:
    exists = SCHEDULE_PLIST.is_file()
    loaded = False
    if exists:
        probe = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{os.getuid()}/{SCHEDULE_LABEL}"],
            capture_output=True, text=True, check=False,
        )
        loaded = probe.returncode == 0
    return {"label": SCHEDULE_LABEL, "plistExists": exists, "loaded": loaded}


def schedule_plist_content(hour: int, minute: int, script: Path | None = None) -> str:
    """LaunchAgent for the daily scheduled publish of the source checkout's local HEAD."""
    script = Path(script or Path(__file__).resolve())
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{SCHEDULE_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{VENV_PYTHON}</string>
        <string>{script}</string>
        <string>publish</string>
        <string>--scheduled</string>
    </array>
    <key>WorkingDirectory</key>
    <string>{MIGRATION_BASE}</string>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>{hour}</integer>
        <key>Minute</key>
        <integer>{minute}</integer>
    </dict>
    <key>ProcessType</key>
    <string>Standard</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>{LOCAL_BIN_DIR}:{NODE_BIN_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>HOME</key>
        <string>{LAYOUT.home}</string>
        <key>LANG</key>
        <string>en_US.UTF-8</string>
    </dict>
    <key>StandardOutPath</key>
    <string>{LOGS_DIR / "launchd-auto-publish.stdout.log"}</string>
    <key>StandardErrorPath</key>
    <string>{LOGS_DIR / "launchd-auto-publish.stderr.log"}</string>
</dict>
</plist>
"""


def enable_schedule(hour: int, minute: int) -> None:
    plist_content = schedule_plist_content(hour, minute)
    SCHEDULE_PLIST.parent.mkdir(parents=True, exist_ok=True)
    SCHEDULE_PLIST.write_text(plist_content, encoding="utf-8")
    subprocess.run(["/usr/bin/plutil", "-lint", str(SCHEDULE_PLIST)], check=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{SCHEDULE_LABEL}"], capture_output=True, check=False)
    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(SCHEDULE_PLIST)], check=True)
    print(json.dumps({"ok": True, "scheduledDailyAt": f"{hour:02d}:{minute:02d}", **schedule_status_dict()}, ensure_ascii=False, indent=2))


def disable_schedule() -> None:
    domain = f"gui/{os.getuid()}"
    subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{SCHEDULE_LABEL}"], capture_output=True, check=False)
    SCHEDULE_PLIST.unlink(missing_ok=True)
    print(json.dumps({"ok": True, **schedule_status_dict()}, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")

    p_pub = sub.add_parser("publish")
    p_pub.add_argument("--pull", action="store_true")
    p_pub.add_argument("--scheduled", action="store_true")
    p_pub.add_argument("--force", action="store_true")
    p_pub.add_argument("--include-dirty", action="store_true")

    p_sch = sub.add_parser("schedule")
    p_sch.add_argument("action", choices=("status", "enable", "disable"))
    p_sch.add_argument("--hour", type=int, default=3)
    p_sch.add_argument("--minute", type=int, default=30)

    args = parser.parse_args()
    LAYOUT.require_running_copy()
    if args.cmd != "schedule":
        LAYOUT.require_source_repo()
    if args.cmd == "status":
        do_status()
    elif args.cmd == "publish":
        do_publish(pull=args.pull, scheduled=args.scheduled, force=args.force, include_dirty=args.include_dirty)
    elif args.cmd == "schedule":
        if args.action == "status":
            print(json.dumps(schedule_status_dict(), ensure_ascii=False, indent=2))
        elif args.action == "enable":
            enable_schedule(args.hour, args.minute)
        else:
            disable_schedule()


if __name__ == "__main__":
    main()
