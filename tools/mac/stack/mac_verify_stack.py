#!/usr/bin/env python3
"""Mac 运行副本服务栈启停工具（PostgreSQL、23 个 Django 服务、3000 前端、AI 运行层）。

特点：
- 从运行副本内的 tools/mac/stack 执行，路径由 stack_layout 推导；不修改 .dev.vars；
- 不回显、不记录任何密钥或密码；
- 使用恢复后的 PostgreSQL 17.12（127.0.0.1:55432/teruisi_sales）及 23 个最小权限数据库角色；
- 除库存写服务的钉钉备货同步外，保持自动导入、n8n、定时任务、钉钉机器人与对外发送关闭。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
import unicodedata
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import listen_audit  # noqa: E402
import stack_layout  # noqa: E402
import staff_entry_control  # noqa: E402
from stack_process import (FrontendWorker, command_line, confirmed_listeners, django_owned,  # noqa: E402
                           is_port_listening, port_released, verified_django)

os.umask(0o077)

LAYOUT = stack_layout.load()
BASE = LAYOUT.host_root
REPO = LAYOUT.app_root
BACKEND = LAYOUT.backend
PG_ROOT = LAYOUT.pg_root
PG_BIN = LAYOUT.pg_bin
PG_DATA = LAYOUT.pg_data
PG_LOG = PG_ROOT / "postgres.log"
PG_SOCK = LAYOUT.pg_sock
PG_PORT = 55432

RUNTIME_DIR = LAYOUT.runtime_dir
VENV_PYTHON = LAYOUT.venv_python
PIDS_PATH = RUNTIME_DIR / "services.pids.json"
LOGS_DIR = LAYOUT.logs_dir

NODE_BIN_DIR = LAYOUT.node_bin_dir
NODE_BIN = NODE_BIN_DIR / "node"
# 备货计划同步钉钉（DWS CLI）；后端默认按 Windows %APPDATA%\npm 查找，Mac 须显式指定。
DWS_SCRIPT = LAYOUT.support_dir / "tools/lib/node_modules/dingtalk-workspace-cli/bin/dws.js"
VITE_BIN = REPO / "node_modules/vite/bin/vite.js"
FRONTEND_PORT = 3000
WORKER = FrontendWorker(VITE_BIN, FRONTEND_PORT)
WORKER_READY_SECONDS = 90

ROLES_SECRET_PATH = PG_ROOT / "service_roles.secret.json"
DJANGO_SECRET_KEY_PATH = PG_ROOT / "django_secret_key.secret"
DWS_BRIDGE_SECRET_PATH = PG_ROOT / "dws_bridge.secret"
DWS_BRIDGE_PORT = 5792
DWS_BRIDGE_SCRIPT = REPO / "tools/mac/dws_local_bridge.py"
AI_BROWSER_SECRET_PATH = PG_ROOT / "ai_browser.secret"
AI_BROWSER_PORT = 5793
AI_BROWSER_SCRIPT = REPO / "tools/mac/ai_browser_bridge.mjs"
# Same files, same order as codeDigest in the service: a change to any of them restarts it.
AI_BROWSER_CODE = (AI_BROWSER_SCRIPT, REPO / "tools/mac/ai_browser_policy.mjs", REPO / "config/ai-browser-policy.json")
WORK_TRACE_BRIDGE_SECRET_PATH = PG_ROOT / "work_trace_bridge.secret"
WORK_TRACE_BRIDGE_PORT = 5794
WORK_TRACE_BRIDGE_SCRIPT = REPO / "tools/mac/work_trace_local_bridge.py"
WORK_TRACE_INSTALL_SCRIPT = REPO / "tools/mac/install_work_trace_bridge.py"
WORK_TRACE_LABEL = "com.teruisi.work-trace-bridge"
WORK_TRACE_PLIST = LAYOUT.home / f"Library/LaunchAgents/{WORK_TRACE_LABEL}.plist"

OPENER = build_opener(ProxyHandler({}))

# (name, port, db_role, process_role, read_only, expected_field, authority_env_prefix)
SERVICES = [
    ("sales.reader", 8001, "teruisi_sales_reader", "reader", True, "reader", "SALES"),
    ("sales.writer", 8002, "teruisi_sales_writer", "sales_writer", False, "writer", "SALES"),
    ("finance.reader", 8011, "teruisi_finance_reader", "finance_reader", True, "financeReader", ""),
    ("finance.writer", 8012, "teruisi_finance_writer", "finance_writer", False, "financeWriter", "FINANCE"),
    ("netshop.reader", 8021, "teruisi_netshop_reader", "netshop_reader", True, "netshopReader", ""),
    ("netshop.writer", 8022, "teruisi_netshop_writer", "netshop_writer", False, "netshopWriter", "NETSHOP"),
    ("market.reader", 8031, "teruisi_market_reader", "market_reader", True, "marketReader", ""),
    ("market.writer", 8032, "teruisi_market_writer", "market_writer", False, "marketWriter", "MARKET"),
    ("products.reader", 8041, "teruisi_products_reader", "products_reader", True, "productsReader", ""),
    ("products.writer", 8042, "teruisi_products_writer", "products_writer", False, "productsWriter", "PRODUCTS"),
    ("inventory.reader", 8051, "teruisi_inventory_reader", "inventory_reader", True, "inventoryReader", ""),
    ("inventory.writer", 8052, "teruisi_inventory_writer", "inventory_writer", False, "inventoryWriter", "INVENTORY"),
    ("workflow.reader", 8061, "teruisi_workflow_reader", "workflow_reader", True, "workflowReader", ""),
    ("workflow.writer", 8062, "teruisi_workflow_writer", "workflow_writer", False, "workflowWriter", "WORKFLOW"),
    ("customer_service.reader", 8071, "teruisi_customer_service_reader", "customer_service_reader", True, "customerServiceReader", ""),
    ("customer_service.writer", 8072, "teruisi_customer_service_writer", "customer_service_writer", False, "customerServiceWriter", "CUSTOMER_SERVICE"),
    ("bi.reader", 8081, "teruisi_bi_reader", "bi_reader", True, "biReader", ""),
    ("erp_reference.reader", 8091, "teruisi_erp_reference_reader", "erp_reference_reader", True, "erpReferenceReader", ""),
    ("erp_reference.writer", 8092, "teruisi_erp_reference_writer", "erp_reference_writer", False, "erpReferenceWriter", "ERP"),
    ("access_control.reader", 8101, "teruisi_access_control_reader", "access_control_reader", True, "accessControlReader", ""),
    ("access_control.writer", 8102, "teruisi_access_control_writer", "access_control_writer", False, "accessControlWriter", "ACCESS_CONTROL"),
    ("ai.reader", 8111, "teruisi_ai_reader", "ai_reader", True, None, "AI"),
    ("ai.writer", 8112, "teruisi_ai_writer", "ai_writer", False, None, "AI"),
]

AUTHORITY_TABLES = {
    "SALES": "sales_write_authority",
    "ERP": "erp_reference_write_authority",
    "FINANCE": "finance_write_authority",
    "NETSHOP": "netshop_write_authority",
    "MARKET": "market_write_authority",
    "PRODUCTS": "product_write_authority",
    "INVENTORY": "inventory_write_authority",
    "WORKFLOW": "workflow_write_authority",
    "WORKFLOW_OPERATIONS": "workflow_operations_write_authority",
    "CUSTOMER_SERVICE": "customer_service_write_authority",
    "ACCESS_CONTROL": "access_control_write_authority",
    "AI": "ai_write_authority",
}


def parse_dev_vars() -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in (REPO / ".dev.vars").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip()
    return values


def ensure_django_secret_key() -> str:
    if DJANGO_SECRET_KEY_PATH.is_file():
        val = DJANGO_SECRET_KEY_PATH.read_text(encoding="utf-8").strip()
        if len(val) >= 64:
            return val
    val = secrets.token_hex(48)
    DJANGO_SECRET_KEY_PATH.write_text(val + "\n", encoding="utf-8")
    return val


def ensure_dws_bridge_secret() -> str:
    if DWS_BRIDGE_SECRET_PATH.is_file():
        val = DWS_BRIDGE_SECRET_PATH.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            return val
    val = secrets.token_hex(32)
    fd = os.open(DWS_BRIDGE_SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(val + "\n")
    return val


def ensure_ai_browser_secret() -> str:
    if AI_BROWSER_SECRET_PATH.is_file():
        val = AI_BROWSER_SECRET_PATH.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            return val
    val = secrets.token_hex(32)
    fd = os.open(AI_BROWSER_SECRET_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(val + "\n")
    return val


def ensure_work_trace_bridge_secret() -> str:
    """Idempotently create or read PG_ROOT/work_trace_bridge.secret via shared race-free helper."""
    return stack_layout.ensure_work_trace_bridge_secret(PG_ROOT)


def ensure_postgres_running() -> None:
    res = subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(PG_DATA), "status"], capture_output=True, text=True)
    if res.returncode != 0:
        print("Starting PostgreSQL 17.12 on 127.0.0.1:55432 ...", flush=True)
        subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(PG_DATA), "-l", str(PG_LOG), "-w", "start"], check=True)


def load_authorities() -> dict[str, tuple[str, str]]:
    import psycopg  # only the venv has it; imported here so the module loads offline

    result: dict[str, tuple[str, str]] = {}
    with psycopg.connect(host=str(PG_SOCK), port=PG_PORT, dbname="teruisi_sales", user="postgres") as conn:
        for key, table in AUTHORITY_TABLES.items():
            row = conn.execute(f"SELECT authority_epoch::text, cutover_id FROM public.{table} WHERE id=1").fetchone()
            if not row or not row[0] or not row[1]:
                raise RuntimeError(f"Missing authority metadata in {table}")
            result[key] = (str(row[0]), str(row[1]))
    return result


def stop_conflicting_old_sqlite_dev_ports() -> None:
    """If the separate db82c90 SQLite dev backend holds 8001/8002, gracefully SIGTERM it without deleting files."""
    for port in (8001, 8002):
        res = subprocess.run(
            ["/usr/sbin/lsof", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True, text=True,
        )
        for raw_pid in res.stdout.split():
            pid = int(raw_pid)
            cmd = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
            if "TeruisiMac/local/.runtime/django-dev" in cmd and "waitress" in cmd:
                print(f"Stopping old TeruisiMac/local SQLite dev process on port {port} (PID {pid})...", flush=True)
                os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and is_port_listening(port):
                    time.sleep(0.2)


def probe_django_ready(port: int, expected_field: str | None, process_role: str) -> tuple[bool, str]:
    try:
        req = Request(f"http://127.0.0.1:{port}/health/ready", headers={"Accept": "application/json"})
        with OPENER.open(req, timeout=4) as resp:
            status = resp.status
            data = json.loads(resp.read().decode("utf-8"))
        if status != 200 or data.get("status") != "ready" or data.get("database") != "ready":
            return False, f"http={status} code={data.get('code')}"
        if expected_field is None:
            ok = data.get("processRole") == process_role and data.get("authority") == "postgres"
            return ok, "ready" if ok else "ai_identity_mismatch"
        ok = data.get(expected_field) == "ready"
        return ok, "ready" if ok else f"field_mismatch:{expected_field}"
    except Exception as exc:
        return False, f"{type(exc).__name__}"


def probe_worker_ready() -> tuple[bool, dict]:
    req = Request(
        f"http://127.0.0.1:{FRONTEND_PORT}/_teruisi/local/health/ready",
        headers={"x-teruisi-local-health": "1", "Accept": "application/json"},
    )
    with OPENER.open(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return resp.status == 200 and data.get("ok") is True, data


def load_pids() -> dict:
    if PIDS_PATH.is_file():
        try:
            return json.loads(PIDS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_pids(records: dict) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    PIDS_PATH.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")


def recorded_worker_pid(records: dict) -> int:
    return int((records.get("worker") or {}).get("pid") or 0)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _valid_dingtalk_profile(cfg_path: Path) -> str | None:
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return None
    try:
        if cfg_path.stat().st_size > 32768:
            return None
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    corp = cfg.get("corpId")
    profile = cfg.get("profile")
    if (
        not isinstance(profile, str)
        or not profile
        or profile.count(":") != 1
        or profile.startswith("-")
        or any(ch.isspace() for ch in profile)
    ):
        return None
    p_corp, p_user = profile.split(":", 1)
    if not p_corp or not p_user:
        return None
    if isinstance(corp, str) and corp and p_corp != corp:
        return None
    return profile


def stack_context() -> dict:
    dev_vars = parse_dev_vars()
    internal_secret = dev_vars.get("TERUISI_DJANGO_INTERNAL_SECRET", "")
    ai_encryption_key = dev_vars.get("AI_SECRET_ENCRYPTION_KEY", "")
    if len(internal_secret) < 32 or len(ai_encryption_key) < 32:
        raise RuntimeError(".dev.vars 缺少必需的内部签名密钥或 AI 加密密钥")
    return {"internal_secret": internal_secret, "ai_encryption_key": ai_encryption_key,
            "django_secret": ensure_django_secret_key(),
            "dws_bridge_secret": ensure_dws_bridge_secret(),
            "dev_vars": dev_vars,
            "ai_browser_secret": ensure_ai_browser_secret(),
            "work_trace_bridge_secret": ensure_work_trace_bridge_secret(),
            "role_passwords": json.loads(ROLES_SECRET_PATH.read_text(encoding="utf-8")),
            "authorities": load_authorities()}


# ---- AI isolation layer (Lima VM teruisi-ai; repo tools/mac/ai_runtime.py) ----
AI_WRITER_SERVICE = next(item for item in SERVICES if item[0] == "ai.writer")


def load_ai_runtime():
    mac_tools = str(REPO / "tools/mac")
    if mac_tools not in sys.path:
        sys.path.insert(0, mac_tools)
    import ai_runtime  # noqa: E402
    return ai_runtime


def ai_env(process_role: str) -> dict[str, str]:
    """Model origin allowlist + Pi/pandas key paths. Fails closed for AI only."""
    try:
        return load_ai_runtime().django_env(process_role)
    except Exception as exc:
        print(f"AI 执行器配置无效，本次保持关闭：{type(exc).__name__}: {exc}", flush=True)
        return {}


def ensure_ai_runtime(ctx: dict, restart_worker: bool = False, light: bool = False) -> bool:
    """VM -> brokers -> gateway tunnel -> Pi worker. Never blocks the core stack."""
    try:
        rt = load_ai_runtime()
        if not (rt.pi_configured() or rt.pandas_configured()):
            return True
        lima = rt.Lima()
        preview = rt.preview_owned()
        expected = rt.codex_env().get("TERUISI_CODEX_PREVIEW_IMAGE") if rt.pi_configured() else None
        preview_ok = (not expected and not preview) or (
            preview and preview["image"] == expected and rt.preview_ready(preview))
        if light and preview_ok and not restart_worker and rt.tunnel_owned() and (not rt.pi_configured() or rt.pi_worker_owned()):
            def probe():
                if rt.pi_configured():
                    rt.lima_control.pi_control("probe", rt.PI_CONFIG, rt.PI_KEY, lima)
                if rt.pandas_configured():
                    rt.lima_control.pandas_control("probe", rt.PANDAS_CONFIG, rt.PANDAS_KEY, lima)
                rt.tunnel_check(lima)

            try:
                probe()
                return True
            except Exception as exc:
                # Recheck read-only readiness only. Never replay a user job.
                if (isinstance(exc, ValueError)
                        and str(exc) in {"invalid_runner_response", "probe_failed"}):
                    try:
                        if abs(rt.clock_drift(lima)) > rt.MAX_CLOCK_DRIFT_SECONDS:
                            rt.preflight(lima)
                            probe()
                            return True
                    except Exception:
                        pass
                print(f"AI 快速探活失败，降级进入完整自愈流程：{type(exc).__name__}: {exc}", flush=True)
        state = lima.status()
        if not state:
            raise RuntimeError("lima_vm_missing")
        if state.get("status") != "Running":
            subprocess.run([lima.limactl, "start", lima.instance, "--tty=false"], check=True, timeout=300,
                           capture_output=True, env=lima.host_env())
        rt.start(lima)
        if rt.pi_configured():
            if restart_worker:
                rt.stop_pi_worker()
            env = build_service_env(AI_WRITER_SERVICE, ctx, application_name="teruisi_ai_pi_queue")
            # Do not admit queued file work against a stale or absent validator.
            if expected or preview:
                consumer = build_service_env(AI_WRITER_SERVICE, ctx, application_name="teruisi_codex_preview")
                rt.ensure_preview(VENV_PYTHON, consumer, LOGS_DIR, restart=restart_worker)
            rt.start_pi_worker(VENV_PYTHON, env, LOGS_DIR)
        print("AI 执行环境就绪（Lima 虚拟机、pandas、Pi Runner、网关隧道、Pi worker）", flush=True)
        return True
    except Exception as exc:
        print(f"AI 执行环境未就绪：{type(exc).__name__}: {exc}", flush=True)
        return False


def run_manage(args: list[str], service: str = "") -> int:
    """manage.py under the exact AI writer environment (e.g. pi_retire_host_sessions).

    service names another Django service (e.g. inventory.reader) to run under its database role.
    """
    if service:
        chosen = next((item for item in SERVICES if item[0] == service), None)
        if chosen is None:
            raise SystemExit(f"unknown service: {service}")
        env = build_service_env(chosen, stack_context(), application_name="teruisi_mac_maintenance")
    else:
        env = build_service_env(AI_WRITER_SERVICE, stack_context(), application_name="teruisi_mac_ai_maintenance")
    return subprocess.run([str(VENV_PYTHON), "-B", "manage.py", *args], cwd=str(BACKEND), env=env).returncode


def _load_private_env_file(path: Path, allowed_keys: tuple[str, ...]) -> dict[str, str]:
    """Read allowlisted keys from a non-symlink 0600 env file; silent no-op if absent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    if path.is_symlink() or not path.is_file() or (info.st_mode & 0o077) != 0:
        return {}
    result: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in allowed_keys:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if val:
            result[key] = val
    return result


STAFF_SECRET_ROLES = frozenset({
    "access_control_reader", "access_control_writer",
    "netshop_reader", "sales_reader", "customer_service_reader",
})
STAFF_LOGIN_ENV_KEYS = (
    "TERUISI_DINGTALK_LOGIN_CORP_ID",
    "TERUISI_DINGTALK_LOGIN_APP_KEY",
    "TERUISI_DINGTALK_LOGIN_APP_SECRET",
    "TERUISI_DINGTALK_LOGIN_REDIRECT_URI",
)


def build_service_env(service: tuple, ctx: dict, application_name: str | None = None) -> dict[str, str]:
    """Exact environment of one Django service (also used for the Pi worker and manage.py)."""
    name, port, db_role, process_role, read_only, expected_field, auth_prefix = service
    role_passwords, authorities = ctx["role_passwords"], ctx["authorities"]
    django_secret, internal_secret, ai_encryption_key = ctx["django_secret"], ctx["internal_secret"], ctx["ai_encryption_key"]
    pw = quote(role_passwords[db_role], safe="")
    app_name = quote(application_name or f"teruisi_mac_{process_role}", safe="")
    db_url = f"postgresql://{quote(db_role, safe='')}:{pw}@127.0.0.1:{PG_PORT}/teruisi_sales?sslmode=disable&application_name={app_name}&connect_timeout=5"

    max_body = (
        67_108_864 if process_role in {"netshop_writer", "market_writer", "inventory_writer", "erp_reference_writer"}
        else 33_554_432 if process_role == "products_writer"
        else 16_777_216 if process_role in {"customer_service_writer", "finance_writer", "ai_writer"}
        else 8_388_608 if process_role == "sales_writer"
        else 4_194_304
    )

    env = {
        "PATH": f"{NODE_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(LAYOUT.home),
        "LANG": "en_US.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "DJANGO_SETTINGS_MODULE": "teruisi_backend.settings",
        "TERUISI_MAC_RUNTIME": str(RUNTIME_DIR),
        "TERUISI_DJANGO_ENVIRONMENT": "production",
        "TERUISI_DINGTALK_ALLOWED_GROUPS": LAYOUT.approved_groups(process_role),
        "DJANGO_DEBUG": "false",
        "DJANGO_ALLOWED_HOSTS": "127.0.0.1,localhost",
        "DJANGO_SECRET_KEY": django_secret,
        "TERUISI_DJANGO_INTERNAL_SECRET": internal_secret,
        "TERUISI_DJANGO_DATABASE_URL": db_url,
        "TERUISI_DJANGO_PROCESS_ROLE": process_role,
        "TERUISI_DJANGO_EXPECT_READ_ONLY": "true" if read_only else "false",
        "TERUISI_DJANGO_SALES_CACHE_SECONDS": "300" if process_role == "reader" else "0",
        "TERUISI_DJANGO_LOG_LEVEL": "INFO",
        "TERUISI_DJANGO_SIGNATURE_MAX_AGE_SECONDS": "60",
        "TERUISI_DJANGO_MAX_HEADER_BYTES": "32768",
        "TERUISI_DJANGO_MAX_BODY_BYTES": str(max_body),
        # 严格保持所有外部发送与独立执行器关闭
        "TERUISI_PI_REPORT_DINGTALK_CONFIG": "",
        "TERUISI_DINGTALK_BOT_CREDENTIALS": "",
        "TERUISI_PANDAS_RUNNER_KEY_FILE": "",
        "TERUISI_PANDAS_RUNNER_IMAGE": "",
        "PI_RUNNER_HMAC_SECRET": "",
        "PI_RUNNER_HMAC_KEY_FILE": "",
        "PI_SKILL_VERSION": "",
        "PI_GATEWAY_URL": "",
        "AI_ALLOW_LOCAL_MODEL_ENDPOINTS": "",
    }

    if auth_prefix:
        epoch, cutover = authorities[auth_prefix]
        env[f"TERUISI_DJANGO_{auth_prefix}_AUTHORITY_EPOCH"] = epoch
        env[f"TERUISI_DJANGO_{auth_prefix}_CUTOVER_ID"] = cutover
    if process_role == "workflow_writer":
        op_epoch, op_cutover = authorities["WORKFLOW_OPERATIONS"]
        env["TERUISI_DJANGO_WORKFLOW_OPERATIONS_AUTHORITY_EPOCH"] = op_epoch
        env["TERUISI_DJANGO_WORKFLOW_OPERATIONS_CUTOVER_ID"] = op_cutover
    if process_role in {"access_control_reader", "access_control_writer"}:
        env["TERUISI_MAC_SUPPORT_DIR"] = str(LAYOUT.support_dir)
        if os.getenv(stack_layout.CONFIG_ENV):
            env[stack_layout.CONFIG_ENV] = os.environ[stack_layout.CONFIG_ENV]
    if process_role in STAFF_SECRET_ROLES:
        staff_entry_vars = _load_private_env_file(
            RUNTIME_DIR / "config/staff-entry.env", ("TERUISI_DJANGO_STAFF_SECRET",),
        )
        staff_secret = staff_entry_vars.get("TERUISI_DJANGO_STAFF_SECRET") or (ctx.get("dev_vars") or {}).get("TERUISI_DJANGO_STAFF_SECRET", "")
        if staff_secret:
            env["TERUISI_DJANGO_STAFF_SECRET"] = staff_secret
    if process_role == "access_control_writer":
        login_vars = _load_private_env_file(RUNTIME_DIR / "config/staff-login.env", STAFF_LOGIN_ENV_KEYS)
        env.update(login_vars)
    dws_bridge_secret = ctx.get("dws_bridge_secret", "")
    dev_vars = ctx.get("dev_vars") or {}
    if process_role == "inventory_reader":
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
    if process_role == "inventory_writer":
        # 仅库存写服务开放钉钉备货表同步与备货群消息；其他服务仍保持外部发送关闭。
        env["TERUISI_DWS_NODE_PATH"] = str(NODE_BIN)
        env["TERUISI_DWS_SCRIPT_PATH"] = str(DWS_SCRIPT)
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_PRODUCTS_READER_BASE_URL"] = "http://127.0.0.1:8041"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
    if process_role in {"finance_reader", "finance_writer"}:
        env["TERUISI_DJANGO_PRODUCTS_READER_BASE_URL"] = "http://127.0.0.1:8041"
    if process_role == "finance_writer":
        env["TERUISI_DWS_BRIDGE_URL"] = f"http://127.0.0.1:{DWS_BRIDGE_PORT}"
        env["TERUISI_DWS_BRIDGE_SECRET"] = dws_bridge_secret
        env["TERUISI_DJANGO_PRODUCTS_WRITER_BASE_URL"] = "http://127.0.0.1:8042"
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
        for fin_key in ("TERUISI_FINANCE_DRIVE_FOLDER_ID", "TERUISI_FINANCE_DRIVE_QUERY"):
            if dev_vars.get(fin_key):
                env[fin_key] = dev_vars[fin_key]
    if process_role == "netshop_writer":
        env["TERUISI_DWS_BRIDGE_URL"] = f"http://127.0.0.1:{DWS_BRIDGE_PORT}"
        env["TERUISI_DWS_BRIDGE_SECRET"] = dws_bridge_secret
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_FINANCE_READER_BASE_URL"] = "http://127.0.0.1:8011"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_MARKET_READER_BASE_URL"] = "http://127.0.0.1:8031"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"] = "http://127.0.0.1:8061"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
        env["TERUISI_DJANGO_AI_WRITER_BASE_URL"] = "http://127.0.0.1:8112"
        dws_profile = _valid_dingtalk_profile(PG_ROOT / "dingtalk-ask.json")
        if dws_profile:
            env["TERUISI_DWS_PROFILE"] = dws_profile
            env["TERUISI_WEEKLY_DWS_PROFILE"] = dws_profile
        for jzt_key in (
            "TERUISI_JZT_APP_KEY",
            "TERUISI_JZT_APP_SECRET",
            "TERUISI_JZT_ACCESS_TOKEN",
            "TERUISI_JZT_OAUTH_TOKENS_JSON",
        ):
            if dev_vars.get(jzt_key):
                env[jzt_key] = dev_vars[jzt_key]
    if process_role == "workflow_writer":
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_FINANCE_READER_BASE_URL"] = "http://127.0.0.1:8011"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_MARKET_READER_BASE_URL"] = "http://127.0.0.1:8031"
        env["TERUISI_DJANGO_PRODUCTS_READER_BASE_URL"] = "http://127.0.0.1:8041"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"] = "http://127.0.0.1:8061"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
    if process_role in {"netshop_reader", "bi_reader"}:
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_FINANCE_READER_BASE_URL"] = "http://127.0.0.1:8011"
        env["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"] = "http://127.0.0.1:8061"
    if process_role == "netshop_reader":
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
    if process_role == "bi_reader":
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
    if process_role in {"ai_reader", "ai_writer"}:
        env["TERUISI_MAC_RUNTIME"] = str(RUNTIME_DIR)
        env["TERUISI_DJANGO_AI_EDGE_BASE_URL"] = f"http://127.0.0.1:{FRONTEND_PORT}"
        env["TERUISI_DJANGO_SALES_READER_BASE_URL"] = "http://127.0.0.1:8001"
        env["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"] = "http://127.0.0.1:8021"
        env["TERUISI_DJANGO_MARKET_READER_BASE_URL"] = "http://127.0.0.1:8031"
        env["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"] = "http://127.0.0.1:8051"
        env["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"] = "http://127.0.0.1:8061"
        env["TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL"] = "http://127.0.0.1:8071"
        env["TERUISI_DJANGO_ERP_REFERENCE_READER_BASE_URL"] = "http://127.0.0.1:8091"
        env["AI_SECRET_ENCRYPTION_KEY"] = ai_encryption_key if process_role == "ai_writer" else ""
        env["TERUISI_DWS_BRIDGE_URL"] = f"http://127.0.0.1:{DWS_BRIDGE_PORT}"
        env["TERUISI_DWS_BRIDGE_SECRET"] = ctx["dws_bridge_secret"]
        env["TERUISI_AI_BROWSER_URL"] = f"http://127.0.0.1:{AI_BROWSER_PORT}"
        env["TERUISI_AI_BROWSER_SECRET"] = ctx["ai_browser_secret"]
        env["TERUISI_WORK_TRACE_BRIDGE_URL"] = f"http://127.0.0.1:{WORK_TRACE_BRIDGE_PORT}"
        env["TERUISI_WORK_TRACE_BRIDGE_SECRET"] = ctx.get("work_trace_bridge_secret", "")
        env["TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE"] = str(WORK_TRACE_BRIDGE_SECRET_PATH)
        if process_role == "ai_writer":
            env["TERUISI_DJANGO_WORKFLOW_WRITER_BASE_URL"] = "http://127.0.0.1:8062"
            env["TERUISI_DJANGO_FINANCE_WRITER_BASE_URL"] = "http://127.0.0.1:8012"
            env["TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL"] = "http://127.0.0.1:8052"
            env["TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL"] = "http://127.0.0.1:8022"
            for fin_key in ("TERUISI_FINANCE_DRIVE_FOLDER_ID", "TERUISI_FINANCE_DRIVE_QUERY"):
                if dev_vars.get(fin_key):
                    env[fin_key] = dev_vars[fin_key]
            dt_cfg = PG_ROOT / "dingtalk-ask.json"
            dt_creds = PG_ROOT / "dingtalk-bot.mac.json"
            env["TERUISI_DINGTALK_CONFIG_PATH"] = str(dt_cfg)
            if dt_creds.is_file():
                env["TERUISI_DINGTALK_BOT_CREDENTIALS"] = str(dt_creds)
    if process_role in {"ai_reader", "ai_writer"}:
        env.update(ai_env(process_role))
    return env


def reconcile_django_record(records: dict, name: str, port: int, process_role: str, note=print) -> bool:
    """Make services.pids.json name the verified listener of this service's port.
    False when nothing listens; raises when the listener cannot be proven ours."""
    found = verified_django(port, process_role, BACKEND)
    if found is None:
        return False
    django = records.setdefault("django", {})
    old = (django.get(name) or {}).get("pid")
    if django.get(name) != found:
        django[name] = found
        save_pids(records)
        if old != found["pid"]:
            note(f"已改正 {name}（端口 {port}）的进程号登记：{old or '（无）'} → {found['pid']}")
    return True


def repair_django_records(note=print) -> None:
    """Before a publish or a full restart stops anything: correct every record that can be proven,
    and raise when any service cannot be, so that its stop cannot fail halfway."""
    records = load_pids()
    problems = []
    for name, port, _, process_role, *_ in SERVICES:
        try:
            if not reconcile_django_record(records, name, port, process_role, note):
                stale = (records.get("django") or {}).get(name)
                if stale:
                    django_owned(stale, BACKEND)  # a live process that is not listening raises, as at the stop
        except RuntimeError as exc:
            problems.append(f"{name}（端口 {port}）：{exc}")
    if problems:
        raise RuntimeError("Django 进程无法确认，没有停止任何服务：" + "；".join(problems))


def record_spawned(records: dict, spawned: dict, deadline: float) -> dict[str, str]:
    """Record each new child once it is alive and the only listener of its port.
    Returns {name: why} for the others; no pid of theirs is recorded. A child still alive at the
    deadline is left running, since it may only be slow or lsof may be failing, and the next start
    adopts it once it listens. It is ended only when another process is confirmed to hold its port."""
    waiting, failed = dict(spawned), {}
    while waiting:
        for name, (proc, port, process_role) in list(waiting.items()):
            if proc.poll() is not None:
                failed[name] = f"进程已退出（退出码 {proc.returncode}）"
            else:
                try:
                    if confirmed_listeners(port) != [proc.pid]:
                        continue
                except RuntimeError:
                    continue  # asked again until the deadline
                records["django"][name] = {"pid": proc.pid, "port": port, "processRole": process_role}
                save_pids(records)
            del waiting[name]
        if waiting:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.2)
    for name, (proc, port, _) in waiting.items():
        owners, why = [], f"尚未成为端口 {port} 的唯一监听者"
        try:
            owners = confirmed_listeners(port)
        except RuntimeError as exc:
            why = str(exc)
        if owners and proc.pid not in owners:
            proc.terminate()
            failed[name] = f"端口 {port} 已被其他进程（PID {owners}）占用，已结束本次启动的进程"
        else:
            failed[name] = f"{why}；进程 {proc.pid} 仍在运行，未结束、未登记，下一次启动再认领"
    return failed


def start_stack() -> None:
    (RUNTIME_DIR / "run").mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_postgres_running()
    stop_conflicting_old_sqlite_dev_ports()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    dev_vars = parse_dev_vars()
    internal_secret = dev_vars.get("TERUISI_DJANGO_INTERNAL_SECRET", "")
    ai_encryption_key = dev_vars.get("AI_SECRET_ENCRYPTION_KEY", "")
    if len(internal_secret) < 32 or len(ai_encryption_key) < 32:
        raise RuntimeError(".dev.vars 缺少必需的内部签名密钥或 AI 加密密钥")

    ctx = stack_context()
    records = load_pids()
    django_pids: dict[str, dict] = records.get("django", {})
    records["django"] = django_pids
    spawned: dict[str, tuple] = {}
    ai_writer_started = False

    error = None
    try:
        for name, port, db_role, process_role, read_only, expected_field, auth_prefix in SERVICES:
            # The listener decides whether the port is free; a failed connect does not. A verified
            # listener keeps its service, whatever pid was recorded; anything else raises.
            if reconcile_django_record(records, name, port, process_role):
                ok, reason = probe_django_ready(port, expected_field, process_role)
                if ok:
                    continue
                raise RuntimeError(f"端口 {port} ({name}) 的现有服务进程未通过就绪检查：{reason}")

            env = build_service_env((name, port, db_role, process_role, read_only, expected_field, auth_prefix), ctx)
            max_body = int(env["TERUISI_DJANGO_MAX_BODY_BYTES"])
            if name == "ai.writer":
                ai_writer_started = True
            out_path = LOGS_DIR / f"{name}.stdout.log"
            err_path = LOGS_DIR / f"{name}.stderr.log"
            args = [
                str(VENV_PYTHON), "-m", "waitress",
                f"--listen=127.0.0.1:{port}",
                "--threads=24" if name == "ai.writer" else "--threads=4",
                "--connection-limit=40",
                "--channel-timeout=320" if name == "ai.writer" else "--channel-timeout=35",
                f"--ident=teruisi-mac-{process_role}",
                "--max-request-header-size=32768",
                f"--max-request-body-size={max_body}",
                "--no-expose-tracebacks",
                "teruisi_backend.wsgi:application",
            ]
            with out_path.open("ab") as out_f, err_path.open("ab") as err_f:
                proc = subprocess.Popen(
                    args, cwd=str(BACKEND), env=env,
                    stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f,
                    start_new_session=True,
                )
            django_pids.pop(name, None)
            spawned[name] = (proc, port, process_role)
    except Exception as exc:
        error = exc  # what already started is still recorded below

    save_pids(records)
    print("Waiting for all 23 Django services to pass /health/ready ...", flush=True)
    deadline = time.monotonic() + 45
    failed = record_spawned(records, spawned, deadline)
    if error:
        raise error
    if failed:
        raise RuntimeError(f"以下 Django 服务没有启动成功，未登记进程号（详见各自的 stderr 日志）：{failed}")
    pending = list(SERVICES)
    last_reasons: dict[str, str] = {}
    while pending and time.monotonic() < deadline:
        still_pending = []
        for item in pending:
            name, port, _, process_role, _, expected_field, _ = item
            ok, reason = probe_django_ready(port, expected_field, process_role)
            last_reasons[name] = reason
            if not ok:
                still_pending.append(item)
        pending = still_pending
        if pending:
            time.sleep(0.5)

    if pending:
        failed_summary = {item[0]: last_reasons.get(item[0], "unknown") for item in pending}
        raise RuntimeError(f"以下 Django 服务未通过 /health/ready：{failed_summary}")
    print("All 23/23 Django services are READY!", flush=True)
    # Start host loopback DingTalk DWS bridge (127.0.0.1:5792) before Worker / AI sessions.
    ensure_dws_bridge(records, ctx)
    # AI-only browser service (127.0.0.1:5793); it never blocks the rest of the stack.
    ensure_ai_browser(records, ctx)
    # Resident-parent FDA work-trace bridge (127.0.0.1:5794); non-blocking if not installed.
    ensure_work_trace_bridge()
    # Start the :3000 Worker before Pi worker so internal edge calls succeed immediately.
    start_worker(records)
    # A restarted AI writer means new backend code: the Pi worker must restart with it.
    ensure_ai_runtime(ctx, restart_worker=ai_writer_started)


def probe_dws_bridge() -> tuple[bool, dict]:
    req = Request(f"http://127.0.0.1:{DWS_BRIDGE_PORT}/health", headers={"Accept": "application/json"})
    with OPENER.open(req, timeout=3) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return resp.status == 200 and data.get("ok") is True, data


def dws_bridge_code_digest() -> str:
    return hashlib.sha256(DWS_BRIDGE_SCRIPT.read_bytes()).hexdigest()


def _stop_bridge_process(records: dict, record_key: str, port: int, script_path: Path, wait_seconds: float) -> None:
    rec = records.pop(record_key, None)
    pid = int((rec or {}).get("pid") or 0)
    full_script = unicodedata.normalize("NFC", str(script_path.resolve()))
    # A stale record may name a reused pid: only signal our own full script path.
    if pid > 1 and pid_alive(pid) and full_script in unicodedata.normalize("NFC", command_line(pid)):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline and pid_alive(pid):
            time.sleep(0.1)

    # Regardless of whether a recorded PID existed, clean up any residual own-copy listener on the port.
    try:
        listeners = confirmed_listeners(port)
    except RuntimeError:
        listeners = []
    residual: list[int] = []
    for cand in listeners:
        if cand > 1 and pid_alive(cand) and full_script in unicodedata.normalize("NFC", command_line(cand)):
            if cand not in residual:
                residual.append(cand)
    for target_pid in residual:
        try:
            os.kill(target_pid, signal.SIGTERM)
        except OSError:
            pass
    if residual:
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline and any(pid_alive(target_pid) for target_pid in residual):
            time.sleep(0.1)


def stop_dws_bridge(records: dict) -> None:
    _stop_bridge_process(records, "dwsBridge", DWS_BRIDGE_PORT, DWS_BRIDGE_SCRIPT, wait_seconds=5.0)


def ensure_dws_bridge(records: dict, ctx: dict) -> None:
    if not DWS_BRIDGE_SCRIPT.is_file():
        return
    rec = records.get("dwsBridge") or {}
    rec_pid = int(rec.get("pid") or 0)
    if rec_pid > 1 and pid_alive(rec_pid) and is_port_listening(DWS_BRIDGE_PORT):
        try:
            ok, data = probe_dws_bridge()
            if ok and int(data.get("pid") or 0) == rec_pid and data.get("codeDigest") == dws_bridge_code_digest():
                return
        except Exception:
            pass
    stop_dws_bridge(records)
    save_pids(records)
    if not port_released(DWS_BRIDGE_PORT):
        print(f"Warning: port {DWS_BRIDGE_PORT} is still held (or cannot be queried), DWS bridge not restarted",
              flush=True)
        return
    bridge_env = {
        "PATH": f"{LAYOUT.home / '.local/bin'}:{NODE_BIN_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(LAYOUT.home),
        "LANG": "en_US.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "TERUISI_DWS_BRIDGE_PORT": str(DWS_BRIDGE_PORT),
        "TERUISI_DWS_BRIDGE_SECRET": ctx.get("dws_bridge_secret", ""),
    }
    dws_profile = _valid_dingtalk_profile(PG_ROOT / "dingtalk-ask.json")
    if dws_profile:
        bridge_env["TERUISI_DWS_PROFILE"] = dws_profile
    out_path = LOGS_DIR / "dws.bridge.stdout.log"
    err_path = LOGS_DIR / "dws.bridge.stderr.log"
    with out_path.open("ab") as out_f, err_path.open("ab") as err_f:
        proc = subprocess.Popen(
            [str(VENV_PYTHON), str(DWS_BRIDGE_SCRIPT)],
            cwd=str(REPO),
            env=bridge_env,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            start_new_session=True,
        )
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"Warning: DWS loopback bridge exited early ({proc.returncode})", flush=True)
            return
        try:
            ok, data = probe_dws_bridge()
            if ok and int(data.get("pid") or 0) == proc.pid:  # not an older bridge answering for it
                records["dwsBridge"] = {"pid": proc.pid, "port": DWS_BRIDGE_PORT, "dwsFound": bool(data.get("dwsFound"))}
                save_pids(records)
                print(f"DWS loopback bridge READY on 127.0.0.1:{DWS_BRIDGE_PORT} (dwsFound={data.get('dwsFound')})", flush=True)
                return
        except Exception:
            pass
        time.sleep(0.2)


def probe_ai_browser() -> tuple[bool, dict]:
    req = Request(f"http://127.0.0.1:{AI_BROWSER_PORT}/health", headers={"Accept": "application/json"})
    with OPENER.open(req, timeout=3) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return resp.status == 200 and data.get("ok") is True, data


def ai_browser_code_digest() -> str:
    digest = hashlib.sha256()
    for path in AI_BROWSER_CODE:
        digest.update(path.read_bytes())
    return digest.hexdigest()


def stop_ai_browser(records: dict) -> None:
    # The service closes its Chrome first and exits within 8 seconds.
    _stop_bridge_process(records, "aiBrowser", AI_BROWSER_PORT, AI_BROWSER_SCRIPT, wait_seconds=10.0)


def ensure_ai_browser(records: dict, ctx: dict) -> None:
    """Start or refresh the AI browser service. Every failure is a warning only."""
    try:
        if not AI_BROWSER_SCRIPT.is_file():
            return
        rec_pid = int((records.get("aiBrowser") or {}).get("pid") or 0)
        if rec_pid > 1 and pid_alive(rec_pid) and is_port_listening(AI_BROWSER_PORT):
            try:
                ok, data = probe_ai_browser()
                if ok and int(data.get("pid") or 0) == rec_pid and data.get("codeDigest") == ai_browser_code_digest():
                    return
            except Exception:
                pass
        stop_ai_browser(records)
        save_pids(records)
        if not port_released(AI_BROWSER_PORT):
            print(f"Warning: port {AI_BROWSER_PORT} already in use, AI browser service not started", flush=True)
            return
        service_env = {
            "PATH": f"{NODE_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(LAYOUT.home),
            "LANG": "en_US.UTF-8",
            "UV_THREADPOOL_SIZE": "16",  # one DNS lookup per page host
            "TERUISI_AI_BROWSER_PORT": str(AI_BROWSER_PORT),
            "TERUISI_AI_BROWSER_SECRET": ctx["ai_browser_secret"],
            "TERUISI_AI_BROWSER_DATA_DIR": str(LAYOUT.support_dir / "ai-browser"),
            "TERUISI_AI_BROWSER_STATE": str(RUNTIME_DIR / "ai-browser/state.json"),
        }
        with (LOGS_DIR / "ai.browser.stdout.log").open("ab") as out_f, \
                (LOGS_DIR / "ai.browser.stderr.log").open("ab") as err_f:
            proc = subprocess.Popen(
                [str(NODE_BIN), str(AI_BROWSER_SCRIPT)], cwd=str(REPO), env=service_env,
                stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f, start_new_session=True,
            )
        # Recorded before it answers, so a slow start is still stopped with the stack.
        records["aiBrowser"] = {"pid": proc.pid, "port": AI_BROWSER_PORT}
        save_pids(records)
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                records.pop("aiBrowser", None)
                save_pids(records)
                print(f"Warning: AI browser service exited early ({proc.returncode})", flush=True)
                return
            try:
                ok, data = probe_ai_browser()
                if ok and int(data.get("pid") or 0) == proc.pid:
                    print(f"AI browser service READY on 127.0.0.1:{AI_BROWSER_PORT}", flush=True)
                    return
            except Exception:
                pass
            time.sleep(0.2)
        print("Warning: AI browser service did not answer yet", flush=True)
    except Exception as exc:
        print(f"Warning: AI browser service not started: {type(exc).__name__}", flush=True)


def probe_work_trace_bridge() -> tuple[bool, dict]:
    req = Request(f"http://127.0.0.1:{WORK_TRACE_BRIDGE_PORT}/health", headers={"Accept": "application/json"})
    with OPENER.open(req, timeout=2.5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return resp.status == 200 and data.get("ok") is True, data


def work_trace_bridge_code_digest() -> str:
    return hashlib.sha256(WORK_TRACE_BRIDGE_SCRIPT.read_bytes()).hexdigest()


def ensure_work_trace_bridge() -> None:
    """Kickstart the installed LaunchAgent for 5794 if down or stale; never blocks main stack."""
    try:
        if not WORK_TRACE_PLIST.is_file():
            print(
                f"Info: work-trace bridge LaunchAgent ({WORK_TRACE_LABEL}) not installed yet; skipping 127.0.0.1:{WORK_TRACE_BRIDGE_PORT}",
                flush=True,
            )
            return
        expected_digest = work_trace_bridge_code_digest() if WORK_TRACE_BRIDGE_SCRIPT.is_file() else ""
        if is_port_listening(WORK_TRACE_BRIDGE_PORT):
            try:
                ok, data = probe_work_trace_bridge()
                if ok and (not expected_digest or data.get("codeDigest") == expected_digest):
                    return
            except Exception:
                pass
        domain = f"gui/{os.getuid()}"
        target = f"{domain}/{WORK_TRACE_LABEL}"
        res = subprocess.run(
            ["/bin/launchctl", "kickstart", "-k", target],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode != 0:
            subprocess.run(
                ["/bin/launchctl", "bootstrap", domain, str(WORK_TRACE_PLIST)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
    except Exception as exc:
        print(f"Warning: work-trace bridge ensure failed: {type(exc).__name__}", flush=True)


def start_worker(records: dict) -> None:
    """启动 Vite/Worker 前端 (127.0.0.1:3000)；只把实际监听端口的本仓库进程记入 services.pids.json。"""
    recorded = recorded_worker_pid(records)
    w_proc = None
    if recorded not in WORKER.own_listeners():
        # 记录的进程号不是监听者：先停掉本运行副本的旧网页进程（可能还在跑旧代码），身份不明的占用者直接报错。
        stopped = WORKER.stop(recorded)
        if stopped:
            print(f"Stopped unrecorded or stuck Worker {stopped} (recorded PID {recorded or 'none'})", flush=True)
        records.pop("worker", None)
        save_pids(records)
        w_env = dict(
            os.environ,
            PATH=f"{NODE_BIN_DIR}:/usr/bin:/bin:/usr/sbin:/sbin",
            WRANGLER_SEND_METRICS="false",
            WRANGLER_WRITE_LOGS="false",
        )
        with (LOGS_DIR / "worker.stdout.log").open("ab") as out_f, (LOGS_DIR / "worker.stderr.log").open("ab") as err_f:
            w_proc = subprocess.Popen(
                [str(NODE_BIN), *WORKER.arguments()],
                cwd=str(REPO), env=w_env,
                stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f,
                start_new_session=True,
            )

    print(f"Waiting for Worker on http://127.0.0.1:{FRONTEND_PORT} ...", flush=True)
    w_deadline = time.monotonic() + WORKER_READY_SECONDS
    while time.monotonic() < w_deadline:
        if w_proc is not None and w_proc.poll() is not None:
            # --strictPort 抢不到端口时子进程直接退出；此时 3000 上答复的是别的进程，不能算就绪。
            if records.pop("worker", None):
                save_pids(records)
            raise RuntimeError(f"前端进程 {w_proc.pid} 已退出（退出码 {w_proc.returncode}），"
                               f"端口 {FRONTEND_PORT} 可能被占用，详见 worker.stderr.log")
        if w_proc is not None and "worker" not in records and w_proc.pid in WORKER.own_listeners():
            records["worker"] = {"pid": w_proc.pid, "port": FRONTEND_PORT}
            save_pids(records)
        if "worker" in records and is_port_listening(FRONTEND_PORT):
            try:
                ok, payload = probe_worker_ready()
                if ok:
                    print(f"Worker READY: http://127.0.0.1:{FRONTEND_PORT}/ (23/23 backend services verified)", flush=True)
                    return
            except Exception:
                pass
        time.sleep(1.0)
    if "worker" not in records:
        WORKER.terminate(w_proc.pid)  # 始终没有监听：不留下未记录的进程
    raise RuntimeError(f"Worker 在 {WORKER_READY_SECONDS} 秒内未通过 /_teruisi/local/health/ready 探针")


def stop_stack(with_postgres: bool = False) -> None:
    try:
        rt = load_ai_runtime()
        print(json.dumps(rt.stop_pi_worker()), flush=True)
        rt.stop_preview()
    except Exception as exc:
        print(f"Pi worker 停止结果未知（保留 AI writer 与 Runner 状态）：{type(exc).__name__}: {exc}", flush=True)
    records = load_pids()
    stop_dws_bridge(records)
    stop_ai_browser(records)
    worker_error = None
    try:
        print(f"Stopped Worker {WORKER.stop(recorded_worker_pid(records)) or '(not running)'}", flush=True)
    except RuntimeError as exc:
        worker_error = exc  # 不影响继续停止 Django，最后如实报错

    for name, rec in records.get("django", {}).items():
        pid = rec["pid"]
        if django_owned(rec, BACKEND):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        alive = [
            rec["pid"] for rec in records.get("django", {}).values() if pid_alive(rec["pid"])
        ]
        if not alive:
            break
        time.sleep(0.3)

    save_pids({})
    print("All 23 Django services stopped.", flush=True)

    if with_postgres:
        res = subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(PG_DATA), "status"], capture_output=True, text=True)
        if res.returncode == 0:
            subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(PG_DATA), "-m", "fast", "-w", "stop"], check=True)
            print("PostgreSQL 17.12 stopped.", flush=True)
    if worker_error:
        raise worker_error


def status_stack() -> None:
    pg_res = subprocess.run([str(PG_BIN / "pg_ctl"), "-D", str(PG_DATA), "status"], capture_output=True, text=True)
    print("PostgreSQL:", "running" if pg_res.returncode == 0 else "stopped")
    ready_count = 0
    not_ready = []
    for name, port, _, process_role, _, expected_field, _ in SERVICES:
        ok, reason = probe_django_ready(port, expected_field, process_role)
        if ok:
            ready_count += 1
        else:
            not_ready.append((name, port, reason))
    print(f"Django services ready: {ready_count}/{len(SERVICES)}")
    if not_ready:
        print("Django not ready:", not_ready)
    if is_port_listening(FRONTEND_PORT):
        try:
            ok, data = probe_worker_ready()
            print(f"Worker (127.0.0.1:{FRONTEND_PORT}):", "ready" if ok else f"degraded ({data.get('unavailableServices')})")
        except Exception as exc:
            print(f"Worker (127.0.0.1:{FRONTEND_PORT}): listening, probe error {type(exc).__name__}")
    else:
        print(f"Worker (127.0.0.1:{FRONTEND_PORT}): not listening")
    try:
        ok, dws_info = probe_dws_bridge()
        print(f"DWS bridge (127.0.0.1:{DWS_BRIDGE_PORT}):", f"ready (dwsFound={dws_info.get('dwsFound')})" if ok else "degraded")
    except Exception:
        print(f"DWS bridge (127.0.0.1:{DWS_BRIDGE_PORT}): not listening")
    try:
        ok, _ = probe_ai_browser()
        print(f"AI browser (127.0.0.1:{AI_BROWSER_PORT}):", "ready" if ok else "degraded")
    except Exception:
        print(f"AI browser (127.0.0.1:{AI_BROWSER_PORT}): not listening")
    try:
        ok, wt_info = probe_work_trace_bridge()
        tcc = wt_info.get("tccStatus") if isinstance(wt_info, dict) else None
        chrome_ok = tcc.get("chromeReadable") if isinstance(tcc, dict) else None
        print(
            f"Work trace bridge (127.0.0.1:{WORK_TRACE_BRIDGE_PORT}):",
            f"ready (chromeReadable={chrome_ok})" if ok else "degraded",
        )
    except Exception:
        state = "not listening" if WORK_TRACE_PLIST.is_file() else "not installed"
        print(f"Work trace bridge (127.0.0.1:{WORK_TRACE_BRIDGE_PORT}): {state}")
    try:
        rt = load_ai_runtime()
        print("AI runtime:", json.dumps(rt.status(rt.Lima()), ensure_ascii=False))
    except Exception as exc:
        print(f"AI runtime: unavailable ({type(exc).__name__})")
    try:
        audit_report = listen_audit.audit_system_listeners()
        for line in audit_report.format_lines():
            print(line)
    except Exception as exc:
        print(f"Listen audit: unavailable ({type(exc).__name__})")
    try:
        print(staff_entry_control.status_summary(LAYOUT))
    except Exception as exc:
        print(f"Staff entry: error ({type(exc).__name__})")


def stop_ai_worker_only() -> None:
    """Gracefully stop Pi worker, Codex preview validator and host bridges before Django backend restarts."""
    try:
        records = load_pids()
        stop_dws_bridge(records)
        stop_ai_browser(records)
        records.pop("dwsBridge", None)
        records.pop("aiBrowser", None)
        save_pids(records)
    except Exception:
        pass
    try:
        rt = load_ai_runtime()
        if rt.pi_configured():
            rt.stop_pi_worker()
            if rt.preview_owned():
                rt.stop_preview()
    except Exception as exc:
        print(f"停止 Pi worker / 预览校验进程时出现提示：{type(exc).__name__}: {exc}", flush=True)


def restart_dws_bridge_only() -> None:
    """Restart the 5792 host DWS loopback bridge without bouncing Django services."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    records = load_pids()
    stop_dws_bridge(records)
    save_pids(records)
    ensure_dws_bridge(records, stack_context())


def ensure_host_bridges_only(only: str = "") -> None:
    """Ensure 5792 DWS bridge and/or 5793 AI browser bridge are healthy (5794 managed separately)."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    records = load_pids()
    ctx = stack_context()
    if only in ("", "dws"):
        ensure_dws_bridge(records, ctx)
    if only in ("", "ai-browser"):
        ensure_ai_browser(records, ctx)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop", "status", "ai-ensure", "ai-stop-worker", "dws-restart", "bridges-ensure", "staff-ensure", "staff-stop", "staff-status", "manage"))
    parser.add_argument("--with-postgres", action="store_true")
    parser.add_argument("--service", default="", help="manage 时用哪个服务的数据库账号")
    parser.add_argument("--only", choices=("dws", "ai-browser"), default="", help="bridges-ensure 时仅拉起指定桥接器")
    args, extra = parser.parse_known_args()
    LAYOUT.require_running_copy()
    if args.action == "manage":
        raise SystemExit(run_manage(extra, args.service))
    if extra or args.service or (args.only and args.action != "bridges-ensure"):
        parser.error(f"unrecognized arguments: {' '.join(extra) or ('--service' if args.service else '--only')}")
    if args.action == "ai-ensure":
        raise SystemExit(0 if ensure_ai_runtime(stack_context(), light=True) else 1)
    if args.action == "ai-stop-worker":
        stop_ai_worker_only()
        return
    if args.action == "dws-restart":
        restart_dws_bridge_only()
        return
    if args.action == "bridges-ensure":
        ensure_host_bridges_only(only=args.only)
        return
    if args.action == "staff-ensure":
        ok, msg = staff_entry_control.ensure_running(LAYOUT)
        print(json.dumps({"ok": ok, "detail": msg}, ensure_ascii=False))
        return
    if args.action == "staff-stop":
        print(json.dumps({"ok": True, **staff_entry_control.stop(LAYOUT)}, ensure_ascii=False))
        return
    if args.action == "staff-status":
        print(staff_entry_control.status_summary(LAYOUT))
        return
    if args.action == "start":
        start_stack()
    elif args.action == "stop":
        stop_stack(with_postgres=args.with_postgres)
    else:
        status_stack()


if __name__ == "__main__":
    main()
