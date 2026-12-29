#!/usr/bin/env python3
"""TERUISI 运营管理系统 macOS 常驻守护与每分钟后台调度器。

职责：
1. 开机登录自动拉起并巡检 PostgreSQL 17.12、23 个 Django 服务与 3000 前端 Worker（全部就绪则零打扰）；
2. 守护 5791 自动导入辅助服务与后台轮询器（TERUISI_AUTOIMPORT_POLLER=on）；
3. 每 60 秒触发一次本地 Worker 定时维护接口（/_teruisi/local/market-annotation-scheduled），
   推进客服会话自动 AI 分析、市场图片缓存、AI 标注队列、网店投影同步及 AI 异步任务；
4. 每 60 秒巡检 AI 隔离层（Lima 虚拟机 teruisi-ai、pandas、Pi Runner、网关隧道、Pi worker），缺失即按序拉起；
5. 若已启用钉钉定时发布（dingtalk-enabled.json），守护 AI 定时任务执行器（dingtalk_schedule）、
   钉钉只读问数接收器（dingtalk_ask），并每 5 分钟检查一次上新周报定时发送窗口；
6. 支持发布/维护暂停锁（supervisor.pause），本机热更新期间不抢占重启。
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stack_layout  # noqa: E402
import staff_entry_control  # noqa: E402

os.umask(0o077)

LAYOUT = stack_layout.load()
BASE = LAYOUT.host_root
REPO = LAYOUT.app_root
RUNTIME_DIR = LAYOUT.runtime_dir
VENV_PYTHON = LAYOUT.venv_python
LOGS_DIR = LAYOUT.logs_dir
SUPERVISOR_LOG = LOGS_DIR / "daemon-supervisor.log"
PAUSE_FILE = LAYOUT.pause_file
DESKTOP_LOCK = LAYOUT.stack_lock_file
DINGTALK_ENABLED_FILE = LAYOUT.dingtalk_enabled_file

VERIFY_STACK_SCRIPT = LAYOUT.script("mac_verify_stack.py")
AUTOIMPORT_HELPER_SCRIPT = LAYOUT.script("mac_autoimport_helper.sh")
DINGTALK_SERVICE_SCRIPT = LAYOUT.script("mac_dingtalk_service.py")

FRONTEND_PORT = 3000
HELPER_PORT = 5791
DWS_BRIDGE_PORT = 5792
AI_BROWSER_PORT = 5793
WORK_TRACE_BRIDGE_PORT = 5794
WORK_TRACE_LABEL = "com.teruisi.work-trace-bridge"
WORK_TRACE_PLIST = LAYOUT.home / f"Library/LaunchAgents/{WORK_TRACE_LABEL}.plist"
PG_PORT = 55432
DJANGO_PORTS = (
    8001, 8002, 8011, 8012, 8021, 8022, 8031, 8032,
    8041, 8042, 8051, 8052, 8061, 8062, 8071, 8072,
    8081, 8091, 8092, 8101, 8102, 8111, 8112,
)

LOCAL_SCHEDULED_URL = f"http://127.0.0.1:{FRONTEND_PORT}/_teruisi/local/market-annotation-scheduled"
LOCAL_READY_URL = f"http://127.0.0.1:{FRONTEND_PORT}/_teruisi/local/health/ready"
BOOT_WARMUP_SECONDS = 20 * 60
PAUSE_MAX_STALE_SECONDS = 15 * 60
MAX_LOG_BYTES = 10 * 1024 * 1024

OPENER = build_opener(ProxyHandler({}))


def log_event(event: str, **fields: object) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        if SUPERVISOR_LOG.is_file() and SUPERVISOR_LOG.stat().st_size > MAX_LOG_BYTES:
            rotated = LOGS_DIR / "daemon-supervisor.prev.log"
            SUPERVISOR_LOG.replace(rotated)
    except OSError:
        pass
    record = {
        "at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "event": event,
        **fields,
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with SUPERVISOR_LOG.open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        sys.stderr.write(line)


def is_port_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def macos_uptime_seconds() -> float | None:
    try:
        res = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        # Output format: "{ sec = 1765371234, usec = 123456 } ..."
        text = res.stdout
        if "sec =" in text:
            sec_part = text.split("sec =", 1)[1].split(",", 1)[0].strip()
            boot_sec = int(sec_part)
            return max(0.0, time.time() - boot_sec)
    except Exception:
        pass
    return None


def is_paused() -> bool:
    if not PAUSE_FILE.is_file():
        return False
    try:
        age = time.time() - PAUSE_FILE.stat().st_mtime
        if age > PAUSE_MAX_STALE_SECONDS:
            PAUSE_FILE.unlink(missing_ok=True)
            log_event("stale_pause_cleared", ageSeconds=round(age, 1))
            return False
        return True
    except OSError:
        return False


def core_stack_healthy() -> tuple[bool, str]:
    if not is_port_listening(PG_PORT):
        return False, "postgres_not_listening"
    for port in DJANGO_PORTS:
        if not is_port_listening(port):
            return False, f"django_port_{port}_not_listening"
    if not is_port_listening(FRONTEND_PORT):
        return False, "worker_3000_not_listening"
    req = Request(LOCAL_READY_URL, headers={"x-teruisi-local-health": "1", "Accept": "application/json"})
    try:
        with OPENER.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if resp.status == 200 and data.get("ok") is True:
            return True, "ready"
        return False, f"worker_degraded:{data.get('code', resp.status)}"
    except Exception as exc:
        return False, f"worker_ready_probe_failed:{type(exc).__name__}"


def ensure_core_stack() -> bool:
    ok, reason = core_stack_healthy()
    if ok:
        return True
    log_event("core_stack_recovering", reason=reason)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with DESKTOP_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # A publish writes the pause file before it waits for this lock: it goes first.
        if is_paused():
            log_event("core_stack_recovery_yielded", reason="paused")
            return False
        ok_after_lock, _ = core_stack_healthy()
        if ok_after_lock:
            return True
        res = subprocess.run(
            [str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "start"],
            cwd=str(BASE),
            capture_output=True,
            text=True,
            timeout=420,
            check=False,
        )
        if res.returncode == 0:
            log_event("core_stack_started")
            return True
        log_event(
            "core_stack_start_failed",
            returncode=res.returncode,
            stderr=(res.stderr or res.stdout or "")[-300:],
        )
        return False


def ensure_autoimport_helper() -> bool:
    if is_port_listening(HELPER_PORT):
        return True
    if not AUTOIMPORT_HELPER_SCRIPT.is_file():
        log_event("autoimport_helper_script_missing")
        return False
    res = subprocess.run(
        ["/bin/bash", str(AUTOIMPORT_HELPER_SCRIPT), "start"],
        cwd=str(BASE),
        env=LAYOUT.helper_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ok = res.returncode == 0 and is_port_listening(HELPER_PORT)
    log_event("autoimport_helper_start", ok=ok, returncode=res.returncode)
    return ok


def ensure_dingtalk_services(run_weekly_check: bool) -> None:
    if not DINGTALK_ENABLED_FILE.is_file() or not DINGTALK_SERVICE_SCRIPT.is_file():
        return
    try:
        cfg = json.loads(DINGTALK_ENABLED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        return
    action = "ensure-and-weekly" if run_weekly_check else "ensure"
    res = subprocess.run(
        [str(VENV_PYTHON), str(DINGTALK_SERVICE_SCRIPT), action],
        cwd=str(BASE),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if res.returncode != 0:
        log_event("dingtalk_ensure_failed", action=action, returncode=res.returncode)


class ScheduledTriggerRunner:
    """后台线程串行执行每 60 秒本地 Worker 维护任务，避免阻塞进程健康巡检。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._last_trigger_at = 0.0
        self._next_interval = 60.0

    def maybe_fire(self) -> None:
        now = time.monotonic()
        if self._running or (now - self._last_trigger_at) < self._next_interval:
            return
        with self._lock:
            if self._running or (time.monotonic() - self._last_trigger_at) < self._next_interval:
                return
            self._running = True
            self._last_trigger_at = time.monotonic()
        t = threading.Thread(target=self._run_once, name="local-scheduled-trigger", daemon=True)
        t.start()

    def _run_once(self) -> None:
        next_interval = 60.0
        try:
            headers = {
                "x-teruisi-local-scheduled": "1",
                "Accept": "application/json",
            }
            uptime = macos_uptime_seconds()
            if uptime is not None and uptime < BOOT_WARMUP_SECONDS:
                headers["x-teruisi-boot-warmup"] = "1"
            req = Request(LOCAL_SCHEDULED_URL, data=b"", headers=headers, method="POST")
            with OPENER.open(req, timeout=150) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                annotations = (payload.get("result") or {}).get("annotations") or {}
                if annotations.get("ok") is True and (annotations.get("result") or {}).get("continueImmediately") is True:
                    next_interval = 2.0
                log_event("local_scheduled_ok", status=resp.status, bootWarmup=("x-teruisi-boot-warmup" in headers))
        except HTTPError as exc:
            next_interval = 15.0
            log_event("local_scheduled_http_error", status=exc.code)
        except (URLError, TimeoutError, OSError, ValueError) as exc:
            next_interval = 15.0
            log_event("local_scheduled_error", error=type(exc).__name__)
        finally:
            with self._lock:
                self._next_interval = next_interval
                self._running = False


AI_ENSURE_INTERVAL_SECONDS = 60.0


def ensure_ai_runtime(previous_ok: bool | None) -> bool:
    """Idempotent: Lima VM, pandas broker, Pi Runner, gateway tunnel and Pi worker.

    Delegated to mac_verify_stack.py ai-ensure (cheap when everything is already
    owned and probing ready). Logged only when the state changes.
    """
    try:
        res = subprocess.run([str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "ai-ensure"], cwd=str(BASE),
                             capture_output=True, text=True, timeout=300, check=False)
        ok = res.returncode == 0
        if ok != previous_ok:
            log_event("ai_runtime_ready" if ok else "ai_runtime_not_ready",
                      detail=(res.stdout or res.stderr or "")[-300:])
        return ok
    except Exception as exc:
        if previous_ok is not False:
            log_event("ai_runtime_check_failed", error=type(exc).__name__)
        return False


def ensure_staff_entry(previous_ok: bool | None) -> bool:
    """Optional staff entry & gateway check. Failure never disrupts the main stack."""
    try:
        ok, detail = staff_entry_control.ensure_running(LAYOUT)
        if detail != "disabled" and ok != previous_ok:
            log_event("staff_entry_ready" if ok else "staff_entry_not_ready", detail=detail)
        return ok
    except Exception as exc:
        if previous_ok is not False:
            log_event("staff_entry_check_failed", error=type(exc).__name__)
        return False


BRIDGE_HEAL_BACKOFF_SECONDS = 300.0
_last_bridges_heal_fail_at = 0.0
_last_wt_heal_fail_at = 0.0


def _probe_bridge_health(port: int) -> bool:
    if not is_port_listening(port):
        return False
    req = Request(f"http://127.0.0.1:{port}/health", headers={"Accept": "application/json"})
    try:
        with OPENER.open(req, timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return resp.status == 200 and data.get("ok") is True
    except Exception:
        return False


def _wait_bridge_ready(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _probe_bridge_health(port):
            return True
        time.sleep(0.25)
    return _probe_bridge_health(port)


def ensure_host_bridges() -> dict[str, bool]:
    """Silently check and self-heal host loopback bridges (5792, 5793, 5794).

    Acquires DESKTOP_LOCK non-blocking and re-checks is_paused() before mutating
    services.pids.json or calling launchctl; applies 5-minute backoff after failures
    and never double-kickstarts 5794.
    """
    global _last_bridges_heal_fail_at, _last_wt_heal_fail_at
    if is_paused():
        return {}
    dws_ok = _probe_bridge_health(DWS_BRIDGE_PORT)
    browser_ok = _probe_bridge_health(AI_BROWSER_PORT)
    wt_installed = WORK_TRACE_PLIST.is_file()
    wt_ok = _probe_bridge_health(WORK_TRACE_BRIDGE_PORT) if wt_installed else False

    now = time.monotonic()
    need_5792_5793 = (not dws_ok or not browser_ok) and (
        _last_bridges_heal_fail_at == 0.0 or (now - _last_bridges_heal_fail_at) >= BRIDGE_HEAL_BACKOFF_SECONDS
    )
    need_5794 = wt_installed and (not wt_ok) and (
        _last_wt_heal_fail_at == 0.0 or (now - _last_wt_heal_fail_at) >= BRIDGE_HEAL_BACKOFF_SECONDS
    )
    if not need_5792_5793 and not need_5794:
        return {"dws": dws_ok, "aiBrowser": browser_ok, "workTrace": wt_ok}

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with DESKTOP_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log_event("host_bridges_heal_yielded", reason="desktop_lock_busy")
            return {"dws": dws_ok, "aiBrowser": browser_ok, "workTrace": wt_ok}
        if is_paused():
            log_event("host_bridges_heal_yielded", reason="paused")
            return {"dws": dws_ok, "aiBrowser": browser_ok, "workTrace": wt_ok}

        if need_5792_5793:
            try:
                res = subprocess.run(
                    [str(VENV_PYTHON), str(VERIFY_STACK_SCRIPT), "bridges-ensure"],
                    cwd=str(BASE),
                    capture_output=True,
                    text=True,
                    timeout=35,
                    check=False,
                )
                dws_ok = _probe_bridge_health(DWS_BRIDGE_PORT)
                browser_ok = _probe_bridge_health(AI_BROWSER_PORT)
                if res.returncode != 0 or not dws_ok or not browser_ok:
                    _last_bridges_heal_fail_at = time.monotonic()
                else:
                    _last_bridges_heal_fail_at = 0.0
                log_event(
                    "host_bridges_healed",
                    dwsOk=dws_ok,
                    aiBrowserOk=browser_ok,
                    returncode=res.returncode,
                )
            except Exception as exc:
                _last_bridges_heal_fail_at = time.monotonic()
                log_event("host_bridges_heal_failed", error=type(exc).__name__)

        if need_5794 and not is_paused():
            domain = f"gui/{os.getuid()}"
            target = f"{domain}/{WORK_TRACE_LABEL}"
            try:
                ks = subprocess.run(
                    ["/bin/launchctl", "kickstart", "-k", target],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if ks.returncode != 0:
                    subprocess.run(
                        ["/bin/launchctl", "bootstrap", domain, str(WORK_TRACE_PLIST)],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                wt_ok = _wait_bridge_ready(WORK_TRACE_BRIDGE_PORT, timeout=5.0)
                if not wt_ok:
                    _last_wt_heal_fail_at = time.monotonic()
                else:
                    _last_wt_heal_fail_at = 0.0
                log_event("work_trace_bridge_healed", ok=wt_ok, returncode=ks.returncode)
            except Exception as exc:
                _last_wt_heal_fail_at = time.monotonic()
                log_event("work_trace_bridge_heal_failed", error=type(exc).__name__)
    return {"dws": dws_ok, "aiBrowser": browser_ok, "workTrace": wt_ok}


def main() -> None:
    LAYOUT.require_running_copy()
    log_event("supervisor_started", pid=os.getpid(), appRoot=str(REPO))
    last_ai_check_at = 0.0
    ai_ok: bool | None = None
    staff_ok: bool | None = None
    trigger_runner = ScheduledTriggerRunner()
    last_weekly_check_at = 0.0

    while True:
        try:
            if is_paused():
                time.sleep(5.0)
                continue

            stack_ok = ensure_core_stack()
            if is_paused():  # a publish began while we were probing or starting
                continue
            helper_ok = ensure_autoimport_helper()

            if stack_ok:
                trigger_runner.maybe_fire()
                now = time.monotonic()
                run_weekly = (now - last_weekly_check_at) >= 300.0
                if run_weekly:
                    last_weekly_check_at = now
                ensure_dingtalk_services(run_weekly_check=run_weekly)
                if now - last_ai_check_at >= AI_ENSURE_INTERVAL_SECONDS:
                    last_ai_check_at = now
                    ai_ok = ensure_ai_runtime(ai_ok)
                    ensure_host_bridges()
                    staff_ok = ensure_staff_entry(staff_ok)
        except KeyboardInterrupt:
            log_event("supervisor_stopped", reason="KeyboardInterrupt")
            return
        except Exception as exc:
            log_event("supervisor_loop_error", error=type(exc).__name__)

        time.sleep(15.0)


if __name__ == "__main__":
    main()
