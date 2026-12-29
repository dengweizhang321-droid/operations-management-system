#!/usr/bin/env python3
"""TERUISI 运营管理系统 macOS 钉钉定时发布、只读问数与上新周报服务控制器。

支持命令：
- status             查看 dws 登录态、机器人钥匙串凭据、AI 定时执行器、问数接收器与周报状态
- provision          通过已登录的 dws 自动校验组织/群/机器人并生成 macOS 钥匙串加密凭据（不发消息）
- setup-popup        弹出 macOS 原生密文输入框录入志高助手 AppSecret 并校验（dws 无开发者权限时备用）
- enable             启动 AI 定时任务（dingtalk_schedule）+ 问数接收器（dingtalk_ask）并开启守护自愈
- ensure             由守护进程调用：确保两类钉钉常驻进程存活
- ensure-and-weekly  由守护进程每 5 分钟调用：确保常驻进程存活，并检查上新周报发送时间窗
- weekly-dry-run     执行上新周报只读预检（核验群、机器人及 Chrome PNG 表格渲染，不上传不发送）
- stop               停止两类钉钉常驻进程（保留启用标记）
- disable            关闭守护自愈并停止两类钉钉常驻进程
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stack_layout  # noqa: E402

os.umask(0o077)

LAYOUT = stack_layout.load()
BASE = LAYOUT.host_root
REPO = LAYOUT.app_root
BACKEND = LAYOUT.backend
PG_ROOT = LAYOUT.pg_root
PG_SOCK = LAYOUT.pg_sock
PG_PORT = 55432

RUNTIME_DIR = LAYOUT.runtime_dir
VENV_PYTHON = LAYOUT.venv_python
LOGS_DIR = LAYOUT.logs_dir
DINGTALK_PIDS_PATH = RUNTIME_DIR / "dingtalk.pids.json"
DINGTALK_ENABLED_PATH = LAYOUT.dingtalk_enabled_file

CONFIG_SOURCE = BASE / "运营系统迁移到Mac/03-本机运行配置(不含密钥)/dingtalk-ask.json"
DINGTALK_CONFIG_PATH = PG_ROOT / "dingtalk-ask.json"
BOT_CREDENTIALS_PATH = PG_ROOT / "dingtalk-bot.mac.json"
SCREENSHOT_PROFILE_DIR = LAYOUT.support_dir / "screenshot-chrome-profile"
MAC_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

ROLES_SECRET_PATH = PG_ROOT / "service_roles.secret.json"
DJANGO_SECRET_KEY_PATH = PG_ROOT / "django_secret_key.secret"
WORK_TRACE_BRIDGE_SECRET_PATH = PG_ROOT / "work_trace_bridge.secret"
WORK_TRACE_BRIDGE_PORT = 5794
NODE_BIN_DIR = LAYOUT.node_bin_dir
LOCAL_BIN_DIR = LAYOUT.local_bin_dir


def ensure_work_trace_bridge_secret() -> str:
    """Idempotently create or read PG_ROOT/work_trace_bridge.secret via shared race-free helper."""
    return stack_layout.ensure_work_trace_bridge_secret(PG_ROOT)


def parse_dev_vars() -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in (REPO / ".dev.vars").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def load_authority(table: str) -> tuple[str, str]:
    import psycopg  # only the venv has it; imported here so the module loads offline

    with psycopg.connect(host=str(PG_SOCK), port=PG_PORT, dbname="teruisi_sales", user="postgres") as conn:
        row = conn.execute(f"SELECT authority_epoch::text, cutover_id FROM public.{table} WHERE id=1").fetchone()
        if not row or not row[0] or not row[1]:
            raise RuntimeError(f"Missing authority metadata in {table}")
        return str(row[0]), str(row[1])


def ensure_dingtalk_config() -> Path:
    if not DINGTALK_CONFIG_PATH.is_file():
        if not CONFIG_SOURCE.is_file():
            raise RuntimeError(f"缺少钉钉配置文件：{CONFIG_SOURCE}")
        raw = CONFIG_SOURCE.read_bytes()
        fd = os.open(str(DINGTALK_CONFIG_PATH), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
    return DINGTALK_CONFIG_PATH


def ensure_screenshot_profile() -> Path:
    SCREENSHOT_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SCREENSHOT_PROFILE_DIR, 0o700)
    return SCREENSHOT_PROFILE_DIR


def build_django_env(process_role: str) -> dict[str, str]:
    dev_vars = parse_dev_vars()
    internal_secret = dev_vars.get("TERUISI_DJANGO_INTERNAL_SECRET", "")
    ai_encryption_key = dev_vars.get("AI_SECRET_ENCRYPTION_KEY", "")
    django_secret = DJANGO_SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
    role_passwords = json.loads(ROLES_SECRET_PATH.read_text(encoding="utf-8"))

    if process_role == "ai_writer":
        db_role = "teruisi_ai_writer"
    elif process_role == "workflow_writer":
        db_role = "teruisi_workflow_writer"
    else:
        raise ValueError(f"Unsupported role: {process_role}")

    pw = quote(role_passwords[db_role], safe="")
    app_name = quote(f"teruisi_mac_dingtalk_{process_role}", safe="")
    db_url = f"postgresql://{quote(db_role, safe='')}:{pw}@127.0.0.1:{PG_PORT}/teruisi_sales?sslmode=disable&application_name={app_name}&connect_timeout=5"

    env = {
        "PATH": f"{LOCAL_BIN_DIR}:{NODE_BIN_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(LAYOUT.home),
        "LANG": "en_US.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "DJANGO_SETTINGS_MODULE": "teruisi_backend.settings",
        "TERUISI_MAC_RUNTIME": str(RUNTIME_DIR),
        # The receiver reads the needs-human alert records kept there.
        "TERUISI_MAC_SUPPORT_DIR": str(LAYOUT.support_dir),
        "TERUISI_DJANGO_ENVIRONMENT": "production",
        "TERUISI_DINGTALK_ALLOWED_GROUPS": LAYOUT.approved_groups(process_role),
        "DJANGO_DEBUG": "false",
        "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost",
        "DJANGO_SECRET_KEY": django_secret,
        "TERUISI_DJANGO_INTERNAL_SECRET": internal_secret,
        "TERUISI_DJANGO_DATABASE_URL": db_url,
        "TERUISI_DJANGO_PROCESS_ROLE": process_role,
        "TERUISI_DJANGO_EXPECT_READ_ONLY": "false",
        "TERUISI_DJANGO_LOG_LEVEL": "INFO",
        "TERUISI_DINGTALK_CHROME": MAC_CHROME_BIN,
        "TERUISI_WEEKLY_REPORT_CHROME": MAC_CHROME_BIN,
    }
    if process_role == "ai_writer":
        epoch, cutover = load_authority("ai_write_authority")
        env["TERUISI_DJANGO_AI_AUTHORITY_EPOCH"] = epoch
        env["TERUISI_DJANGO_AI_CUTOVER_ID"] = cutover
        env["TERUISI_DJANGO_AI_EDGE_BASE_URL"] = "http://127.0.0.1:3000"
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_MARKET_READER_BASE_URL"] = "http://127.0.0.1:8031"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"] = "http://127.0.0.1:8061"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
        env["TERUISI_DJANGO_WORKFLOW_WRITER_BASE_URL"] = "http://127.0.0.1:8062"
        env["TERUISI_DJANGO_FINANCE_WRITER_BASE_URL"] = "http://127.0.0.1:8012"
        env["TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL"] = "http://127.0.0.1:8052"
        env["TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL"] = "http://127.0.0.1:8022"
        for fin_key in ("TERUISI_FINANCE_DRIVE_FOLDER_ID", "TERUISI_FINANCE_DRIVE_QUERY"):
            if dev_vars.get(fin_key):
                env[fin_key] = dev_vars[fin_key]
        env["TERUISI_DINGTALK_CONFIG_PATH"] = str(DINGTALK_CONFIG_PATH)
        env["AI_SECRET_ENCRYPTION_KEY"] = ai_encryption_key
        dws_secret_path = PG_ROOT / "dws_bridge.secret"
        if dws_secret_path.is_file():
            env["TERUISI_DWS_BRIDGE_URL"] = "http://127.0.0.1:5792"
            env["TERUISI_DWS_BRIDGE_SECRET"] = dws_secret_path.read_text(encoding="utf-8").strip()
        wt_secret = ensure_work_trace_bridge_secret()
        env["TERUISI_WORK_TRACE_BRIDGE_URL"] = f"http://127.0.0.1:{WORK_TRACE_BRIDGE_PORT}"
        env["TERUISI_WORK_TRACE_BRIDGE_SECRET"] = wt_secret
        env["TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE"] = str(WORK_TRACE_BRIDGE_SECRET_PATH)
        try:
            mac_tools = str(REPO / "tools/mac")
            if mac_tools not in sys.path:
                sys.path.insert(0, mac_tools)
            import ai_runtime  # noqa: E402
            # DingTalk workers only need AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST; use ai_reader
            # so Pi/Pandas HMAC keys are not exposed or coupled to DingTalk startup.
            env.update(ai_runtime.django_env("ai_reader"))
        except Exception as exc:
            print(f"钉钉服务读取 AI 运行时配置失败，保持基础白名单：{type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    elif process_role == "workflow_writer":
        wf_epoch, wf_cutover = load_authority("workflow_write_authority")
        op_epoch, op_cutover = load_authority("workflow_operations_write_authority")
        env["TERUISI_DJANGO_WORKFLOW_AUTHORITY_EPOCH"] = wf_epoch
        env["TERUISI_DJANGO_WORKFLOW_CUTOVER_ID"] = wf_cutover
        env["TERUISI_DJANGO_WORKFLOW_OPERATIONS_AUTHORITY_EPOCH"] = op_epoch
        env["TERUISI_DJANGO_WORKFLOW_OPERATIONS_CUTOVER_ID"] = op_cutover
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_FINANCE_READER_BASE_URL"] = "http://127.0.0.1:8011"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_MARKET_READER_BASE_URL"] = "http://127.0.0.1:8031"
        env["TERUISI_DJANGO_PRODUCTS_READER_BASE_URL"] = "http://127.0.0.1:8041"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
    return env


def _dws_json(dws_bin: str, *args: str, timeout: int) -> dict:
    # Profile data and authentication diagnostics stay inside this process.
    res = subprocess.run(
        [dws_bin, *args, "--format", "json"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False,
    )
    if res.returncode or len(res.stdout) > 1_048_576 or len(res.stderr) > 1_048_576:
        return {}
    data = json.loads(res.stdout)
    return data if isinstance(data, dict) and data.get("success") is True else {}


def _dws_identity(*, renew: bool) -> tuple[dict[str, object], str | None]:
    dws_bin = shutil.which("dws") or str(LOCAL_BIN_DIR / "dws")
    state: dict[str, object] = {
        "installed": Path(dws_bin).is_file(), "activeProfiles": 0,
        "corpMatched": False, "targetProfileReady": False,
    }
    if not state["installed"]:
        return state, None
    try:
        cfg = json.loads(DINGTALK_CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            return state, None
        corp, profile = cfg.get("corpId"), cfg.get("profile")
        if (not isinstance(corp, str) or not corp or not isinstance(profile, str)
                or not profile.startswith(corp + ":") or profile.count(":") != 1
                or profile.startswith("-") or any(ch.isspace() for ch in profile)):
            return state, None
        user = profile.split(":", 1)[1]
        if not user:
            return state, None

        def current_status() -> str | None:
            data = _dws_json(dws_bin, "profile", "list", timeout=2 if renew else 15)
            profiles = data.get("profiles")
            if not isinstance(profiles, list) or not all(isinstance(p, dict) for p in profiles):
                return None
            active = [p for p in profiles if p.get("status") == "active"]
            state["activeProfiles"] = len(active)
            state["corpMatched"] = any(p.get("corpId") == corp for p in active)
            matches = [p for p in profiles if p.get("profile") == profile]
            if (data.get("currentProfile") != profile or len(matches) != 1
                    or sum(p.get("isCurrent") is True for p in profiles) != 1
                    or sum(p.get("corpId") == corp and p.get("isOrgCurrent") is True for p in profiles) != 1):
                return None
            selected = matches[0]
            if (selected.get("corpId") != corp or selected.get("userId") != user
                    or selected.get("isCurrent") is not True or selected.get("isOrgCurrent") is not True):
                return None
            return selected.get("status")

        status = current_status()
        if status == "expired" and renew:
            # profile list never refreshes. Stay within the supervisor's 90s budget
            # including the weekly command (75s). No login prompt, switch or retry.
            auth = _dws_json(dws_bin, "auth", "status", "--profile", profile, timeout=7)
            if (auth.get("authenticated") is not True or auth.get("token_valid") is not True
                    or auth.get("corp_id") != corp or auth.get("user_id") != user):
                return state, None
            status = current_status()
        if status == "active":
            state["targetProfileReady"] = True
            return state, profile
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return state, None


def dws_status() -> dict[str, object]:
    return _dws_identity(renew=False)[0]


def pid_alive(pid: int, expected_substring: str) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmd = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, check=False).stdout
    return expected_substring in cmd


def load_pids() -> dict[str, int]:
    if DINGTALK_PIDS_PATH.is_file():
        try:
            return json.loads(DINGTALK_PIDS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_pids(pids: dict[str, int]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    DINGTALK_PIDS_PATH.write_text(json.dumps(pids, indent=2) + "\n", encoding="utf-8")


def verify_bot_credentials() -> tuple[bool, str]:
    cfg = ensure_dingtalk_config()
    if not BOT_CREDENTIALS_PATH.is_file():
        return False, "bot_credentials_file_missing"
    env = build_django_env("ai_writer")
    res = subprocess.run(
        [
            str(VENV_PYTHON), "manage.py", "dingtalk_ask",
            "--config", str(cfg),
            "--bot-credentials", str(BOT_CREDENTIALS_PATH),
            "--check",
        ],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if res.returncode == 0 and '"status":"verified"' in res.stdout:
        return True, "verified"
    err = (res.stderr or res.stdout or "check_failed").strip().splitlines()[-1] if (res.stderr or res.stdout) else "check_failed"
    return False, err[:200]


def provision_via_dws() -> None:
    cfg = ensure_dingtalk_config()
    if BOT_CREDENTIALS_PATH.is_file():
        ok, msg = verify_bot_credentials()
        if ok:
            print(json.dumps({"ok": True, "status": "already_provisioned_and_verified"}, ensure_ascii=False))
            return
        raise RuntimeError(f"已存在凭据文件但核验未通过：{msg}")
    env = build_django_env("ai_writer")
    res = subprocess.run(
        [
            str(VENV_PYTHON), "manage.py", "dingtalk_bot_credentials",
            "--config", str(cfg),
            "--output", str(BOT_CREDENTIALS_PATH),
            "--provision",
        ],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(f"通过 dws 生成机器人凭据失败：{err[-240:]}")
    ok, msg = verify_bot_credentials()
    if not ok:
        raise RuntimeError(f"凭据已写入但钉钉企业令牌/群核验未通过：{msg}")
    print(json.dumps({"ok": True, "status": "provisioned_and_verified"}, ensure_ascii=False))


def setup_via_popup() -> None:
    cfg_path = ensure_dingtalk_config()
    if BOT_CREDENTIALS_PATH.is_file():
        ok, msg = verify_bot_credentials()
        if ok:
            print(json.dumps({"ok": True, "status": "already_provisioned_and_verified"}, ensure_ascii=False))
            return
        raise RuntimeError(f"凭据文件已存在但校验失败（请先检查或备份移除后再录入）：{msg}")

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    robot_name = cfg.get("robotName", "志高助手")
    robot_code = cfg.get("robotCode", "")
    apple_script = (
        f'display dialog "请输入钉钉企业内部机器人「{robot_name}」({robot_code}) 的 AppSecret：\\n'
        f'（密文将绑定当前 Mac 钥匙串加密保存，不进日志或聊天）" '
        f'default answer "" with title "智能管理系统 · 钉钉机器人凭据录入" '
        f'buttons {{"取消", "加密保存"}} default button "加密保存" with hidden answer\n'
        f'text returned of result'
    )
    prompt_res = subprocess.run(
        ["/usr/bin/osascript", "-e", apple_script],
        capture_output=True, text=True, timeout=300, check=False,
    )
    if prompt_res.returncode != 0:
        raise RuntimeError("已取消钉钉机器人 AppSecret 录入。")
    secret_val = prompt_res.stdout.strip()
    if not secret_val:
        raise RuntimeError("未输入 AppSecret，未写入任何文件。")

    env = build_django_env("ai_writer")
    # Pass secret via stdin to child python so it never appears in argv / ps.
    helper_code = (
        "import sys, django, os\n"
        "django.setup()\n"
        "from ai_assistant import dingtalk, dingtalk_settings, dingtalk_bot_credentials\n"
        "secret = sys.stdin.read().strip()\n"
        f"cfg = dingtalk_settings.effective(dingtalk.load_config({str(cfg_path)!r}))\n"
        f"dingtalk_bot_credentials.write_bound_envelope(cfg, {str(BOT_CREDENTIALS_PATH)!r}, cfg['robotCode'], secret)\n"
    )
    write_res = subprocess.run(
        [str(VENV_PYTHON), "-c", helper_code],
        cwd=str(BACKEND),
        env=env,
        input=secret_val,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    secret_val = ""
    if write_res.returncode != 0:
        err = (write_res.stderr or write_res.stdout or "").strip()
        raise RuntimeError(f"加密写入机器人凭据失败：{err[-200:]}")

    ok, msg = verify_bot_credentials()
    if not ok:
        BOT_CREDENTIALS_PATH.unlink(missing_ok=True)
        raise RuntimeError(f"钉钉官方接口校验未通过（已清理无效凭据文件）：{msg}")
    print(json.dumps({"ok": True, "status": "popup_provisioned_and_verified"}, ensure_ascii=False))


def ensure_processes() -> dict[str, object]:
    cfg_path = ensure_dingtalk_config()
    if not BOT_CREDENTIALS_PATH.is_file():
        raise RuntimeError("尚未生成钉钉机器人钥匙串凭据（dingtalk-bot.mac.json）")
    screenshot_dir = ensure_screenshot_profile()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    env = build_django_env("ai_writer")
    pids = load_pids()

    sched_pid = int(pids.get("schedule", 0) or 0)
    if not pid_alive(sched_pid, "dingtalk_schedule"):
        log_f = (LOGS_DIR / "dingtalk-schedule.log").open("ab")
        proc = subprocess.Popen(
            [
                str(VENV_PYTHON), "manage.py", "dingtalk_schedule",
                "--config", str(cfg_path),
                "--bot-credentials", str(BOT_CREDENTIALS_PATH),
                "--screenshot-profile", str(screenshot_dir),
            ],
            cwd=str(BACKEND),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
        )
        log_f.close()
        pids["schedule"] = proc.pid

    ask_pid = int(pids.get("ask", 0) or 0)
    if not pid_alive(ask_pid, "dingtalk_ask"):
        log_f = (LOGS_DIR / "dingtalk-ask.log").open("ab")
        proc = subprocess.Popen(
            [
                str(VENV_PYTHON), "manage.py", "dingtalk_ask",
                "--config", str(cfg_path),
                "--bot-credentials", str(BOT_CREDENTIALS_PATH),
            ],
            cwd=str(BACKEND),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
        )
        log_f.close()
        pids["ask"] = proc.pid

    save_pids(pids)
    time.sleep(1.5)
    return {
        "schedulePid": pids.get("schedule"),
        "scheduleRunning": pid_alive(int(pids.get("schedule", 0) or 0), "dingtalk_schedule"),
        "askPid": pids.get("ask"),
        "askRunning": pid_alive(int(pids.get("ask", 0) or 0), "dingtalk_ask"),
    }


def run_weekly_check(dry_run: bool = False) -> dict[str, object]:
    _, profile = _dws_identity(renew=not dry_run)
    if not profile:
        return {"ok": False, "status": "dws_not_logged_in"}
    env = build_django_env("workflow_writer")
    env["TERUISI_WEEKLY_DWS_PROFILE"] = profile
    flag = "--dry-run" if dry_run else "--send"
    res = subprocess.run(
        [str(VENV_PYTHON), "manage.py", "new_product_weekly_report", flag],
        cwd=str(BACKEND),
        env=env,
        capture_output=True,
        text=True,
        timeout=75,
        check=False,
    )
    if res.returncode != 0:
        return {"ok": False, "status": "weekly_command_failed", "returncode": res.returncode}
    try:
        payload = json.loads(res.stdout.strip().splitlines()[-1])
        status = payload.get("status")
        valid = (status == "dry_run_ok" and payload.get("imageVerified") is True
                 and payload.get("groupVerified") is True and payload.get("robotVerified") is True
                 if dry_run else status in {"disabled", "not_due", "delivered", "already_delivered"})
        return {"ok": valid, "status": status or "invalid_weekly_receipt",
                "weekStart": payload.get("weekStart"), "weekEnd": payload.get("weekEnd")}
    except Exception:
        return {"ok": False, "status": "invalid_weekly_receipt"}


def stop_processes(disable: bool = False) -> None:
    if disable and DINGTALK_ENABLED_PATH.is_file():
        DINGTALK_ENABLED_PATH.write_text(json.dumps({"enabled": False}) + "\n", encoding="utf-8")
    pids = load_pids()
    for key, marker in (("schedule", "dingtalk_schedule"), ("ask", "dingtalk_ask")):
        pid = int(pids.get(key, 0) or 0)
        if pid_alive(pid, marker):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if not any(
            pid_alive(int(pids.get(k, 0) or 0), m)
            for k, m in (("schedule", "dingtalk_schedule"), ("ask", "dingtalk_ask"))
        ):
            break
        time.sleep(0.3)
    save_pids({})


def status_report() -> dict[str, object]:
    pids = load_pids()
    sched_pid = int(pids.get("schedule", 0) or 0)
    ask_pid = int(pids.get("ask", 0) or 0)
    enabled = False
    if DINGTALK_ENABLED_PATH.is_file():
        try:
            enabled = json.loads(DINGTALK_ENABLED_PATH.read_text(encoding="utf-8")).get("enabled") is True
        except Exception:
            enabled = False
    ask_log = LOGS_DIR / "dingtalk-ask.log"
    stream_connected = False
    if ask_log.is_file():
        tail = ask_log.read_text(encoding="utf-8", errors="ignore")[-2000:]
        stream_connected = '"status":"connected"' in tail and tail.rfind('"status":"connected"') > tail.rfind('"status":"recovering"')
    return {
        "enabled": enabled,
        "dws": dws_status(),
        "botCredentialsFileExists": BOT_CREDENTIALS_PATH.is_file(),
        "screenshotProfileExists": SCREENSHOT_PROFILE_DIR.is_dir(),
        "dingtalkSchedule": {
            "pid": sched_pid if sched_pid else None,
            "running": pid_alive(sched_pid, "dingtalk_schedule"),
        },
        "dingtalkAsk": {
            "pid": ask_pid if ask_pid else None,
            "running": pid_alive(ask_pid, "dingtalk_ask"),
            "streamConnected": stream_connected,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "status", "provision", "setup-popup", "enable",
            "ensure", "ensure-and-weekly", "weekly-dry-run", "stop", "disable",
        ),
    )
    args = parser.parse_args()
    LAYOUT.require_running_copy()
    if args.action == "status":
        print(json.dumps(status_report(), ensure_ascii=False, indent=2))
    elif args.action == "provision":
        provision_via_dws()
    elif args.action == "setup-popup":
        setup_via_popup()
    elif args.action == "enable":
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        res = ensure_processes()
        DINGTALK_ENABLED_PATH.write_text(json.dumps({"enabled": True}) + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "enabled": True, **res}, ensure_ascii=False))
    elif args.action == "ensure":
        res = ensure_processes()
        print(json.dumps({"ok": True, **res}, ensure_ascii=False))
    elif args.action == "ensure-and-weekly":
        res = ensure_processes()
        weekly = run_weekly_check(dry_run=False)
        print(json.dumps({**res, "ok": weekly["ok"], "weekly": weekly}, ensure_ascii=False))
        if not weekly["ok"]:
            raise SystemExit(1)
    elif args.action == "weekly-dry-run":
        result = run_weekly_check(dry_run=True)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["ok"]:
            raise SystemExit(1)
    elif args.action == "stop":
        stop_processes(disable=False)
        print(json.dumps({"ok": True, "stopped": True}, ensure_ascii=False))
    elif args.action == "disable":
        stop_processes(disable=True)
        print(json.dumps({"ok": True, "disabled": True}, ensure_ascii=False))


if __name__ == "__main__":
    main()
