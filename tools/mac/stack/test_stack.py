"""Offline tests for tools/mac/stack (no PostgreSQL, Django, Worker, launchd or network).

Every script is imported against a throwaway host tree through
TERUISI_MAC_STACK_CONFIG, so nothing touches the running copy or its services.
"""
import contextlib
import fcntl
import importlib
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REAL_RUN = subprocess.run
sys.path.insert(0, str(HERE))
import listen_audit  # noqa: E402
import stack_layout  # noqa: E402
import stack_process  # noqa: E402

SCRIPTS = ("mac_verify_stack", "mac_daemon_supervisor", "mac_publish", "mac_control",
           "mac_dingtalk_service", "mac_postgres_backup", "mac_onboard_stores")


class FakeTree:
    """outer/本机文件/运营系统迁移/{系统源码,PostgreSQL} plus a private support dir and HOME."""

    def __init__(self, root: Path, with_venv: bool = True):
        self.root = root
        self.outer = root / "outer"
        self.host = self.outer / "本机文件/运营系统迁移"
        self.app = self.host / "系统源码"
        self.pg_root = self.host / "PostgreSQL"
        self.support = root / "support"
        self.home = root / "home"
        for path in (self.app, self.pg_root, self.support, self.home):
            path.mkdir(parents=True, exist_ok=True)
        if with_venv:
            python = self.app / ".runtime/mac-pg-runtime/venv/bin/python"
            python.parent.mkdir(parents=True)
            python.write_text("#!/bin/sh\n", encoding="utf-8")
            python.chmod(0o755)
        self.config = root / "mac-stack.json"
        self.config.write_text(json.dumps({"appRoot": str(self.app), "supportDir": str(self.support)}),
                               encoding="utf-8")

    def env(self):
        return {stack_layout.CONFIG_ENV: str(self.config), "HOME": str(self.home)}

    def load(self, name):
        with patch.dict(os.environ, self.env()):
            sys.modules.pop(name, None)
            return importlib.import_module(name)


class TreeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tree = FakeTree(Path(self._tmp.name).resolve())  # as scripts see their own __file__
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(lambda: [sys.modules.pop(name, None) for name in SCRIPTS])


# ---------------------------------------------------------------- layout

class LayoutTests(unittest.TestCase):
    def test_defaults_follow_the_host_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = FakeTree(Path(tmp))
            layout = stack_layout.load(environ={}, home=tree.home, app_root=tree.app)
            support = tree.home / "Library/Application Support/TeruisiMac"
            self.assertEqual(layout.app_root, tree.app)
            self.assertEqual(layout.host_root, tree.host)
            self.assertEqual(layout.pg_root, tree.pg_root)
            self.assertEqual(layout.source_repo, tree.outer)
            self.assertEqual(layout.support_dir, support)
            self.assertEqual(layout.pg_bin, tree.pg_root / "Postgres.app/Contents/Versions/17/bin")
            self.assertEqual(layout.pg_data, tree.pg_root / "pgdata")
            self.assertEqual(layout.pg_sock, support / "pgsocket17")
            self.assertEqual(layout.node_bin_dir, support / "tools/bin")
            self.assertEqual(layout.local_bin_dir, tree.home / ".local/bin")
            self.assertEqual(layout.backend, tree.app / "backend")
            self.assertEqual(layout.runtime_dir, tree.app / ".runtime/mac-pg-runtime")
            self.assertEqual(layout.venv_python, tree.app / ".runtime/mac-pg-runtime/venv/bin/python")
            self.assertEqual(layout.pause_file, tree.app / ".runtime/mac-pg-runtime/supervisor.pause")
            self.assertEqual(layout.stack_lock_file, tree.app / ".runtime/mac-pg-runtime/desktop-launch.lock")
            self.assertEqual(layout.script("mac_publish.py"), tree.app / "tools/mac/stack/mac_publish.py")

    def test_checkout_root_is_the_repository_holding_this_file(self):
        root = stack_layout.checkout_root()
        self.assertEqual(root / "tools/mac/stack", HERE)
        self.assertTrue((root / "tools/mac/ai_runtime.py").is_file())
        self.assertTrue((root / "backend/manage.py").is_file())

    def test_default_config_location_and_env_override(self):
        home = Path("/h")
        self.assertEqual(stack_layout.config_path({}, home),
                         home / "Library/Application Support/TeruisiMac/mac-stack.json")
        self.assertEqual(stack_layout.config_path({stack_layout.CONFIG_ENV: "/x/c.json"}, home), Path("/x/c.json"))

    def test_config_overrides_every_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "c.json"
            cfg.write_text(json.dumps({"appRoot": "/a/app", "pgRoot": "/p", "sourceRepo": "/s",
                                       "supportDir": "/t"}), encoding="utf-8")
            layout = stack_layout.load(environ={stack_layout.CONFIG_ENV: str(cfg)}, home=Path(tmp))
            self.assertEqual((layout.app_root, layout.pg_root, layout.source_repo, layout.support_dir),
                             (Path("/a/app"), Path("/p"), Path("/s"), Path("/t")))
            self.assertEqual(layout.host_root, Path("/a"))

    def test_missing_config_means_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            layout = stack_layout.load(environ={stack_layout.CONFIG_ENV: str(Path(tmp) / "none.json")},
                                       home=Path(tmp))
            self.assertEqual(layout.app_root, stack_layout.checkout_root())

    def test_bad_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "c.json"
            for payload in ([], {"appRoot": "relative/path"}, {"appRoot": ""}, {"appRoot": 1},
                            {"pgData": "/x"}):
                cfg.write_text(json.dumps(payload), encoding="utf-8")
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    stack_layout.read_config(cfg)

    def test_running_copy_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = FakeTree(Path(tmp), with_venv=False)
            layout = stack_layout.load(environ={}, home=tree.home, app_root=tree.app)
            with self.assertRaises(SystemExit):
                layout.require_running_copy()
            layout.venv_python.parent.mkdir(parents=True)
            layout.venv_python.touch()
            layout.require_running_copy()

    def test_source_repo_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = FakeTree(Path(tmp))
            same = stack_layout.Layout(tree.app, tree.pg_root, tree.app, tree.support, tree.home)
            with self.assertRaises(SystemExit):
                same.require_source_repo()
            layout = stack_layout.load(environ={}, home=tree.home, app_root=tree.app)
            with self.assertRaises(SystemExit):
                layout.require_source_repo()
            (tree.outer / ".git").mkdir()
            layout.require_source_repo()

    def test_helper_env_carries_resolved_roots(self):
        layout = stack_layout.Layout(Path("/a/app"), Path("/p"), Path("/s"), Path("/t"), Path("/h"))
        env = layout.helper_env({"PATH": "/bin"})
        self.assertEqual(env, {"PATH": "/bin", "TERUISI_MAC_APP_ROOT": "/a/app", "TERUISI_MAC_SUPPORT_DIR": "/t"})
        proxied = {"PATH": "/bin", **{key: "x" for key in (
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
            "NODE_USE_ENV_PROXY")}}
        self.assertEqual(layout.helper_env(proxied), env)

    def test_no_machine_specific_absolute_paths_in_scripts(self):
        for path in HERE.iterdir():
            if path.suffix in {".py", ".sh"} and path.name != Path(__file__).name:
                text = path.read_text(encoding="utf-8")
                with self.subTest(script=path.name):
                    self.assertNotIn("/Users/", text)
                    self.assertNotIn("Documents/Codex/2026", text)


# ---------------------------------------------------------------- service stack

CTX = {
    "internal_secret": "i" * 40,
    "ai_encryption_key": "k" * 40,
    "django_secret": "d" * 96,
    "ai_browser_secret": "b" * 64,
    "dws_bridge_secret": "w" * 64,
    "role_passwords": {},
    "authorities": {key: (f"{key.lower()}-epoch", f"{key.lower()}-cutover")
                    for key in ("SALES", "ERP", "FINANCE", "NETSHOP", "MARKET", "PRODUCTS", "INVENTORY",
                                "WORKFLOW", "WORKFLOW_OPERATIONS", "CUSTOMER_SERVICE", "ACCESS_CONTROL", "AI")},
}
EXTERNAL_OFF = ("TERUISI_PI_REPORT_DINGTALK_CONFIG", "TERUISI_DINGTALK_BOT_CREDENTIALS",
                "TERUISI_PANDAS_RUNNER_KEY_FILE", "TERUISI_PANDAS_RUNNER_IMAGE", "PI_RUNNER_HMAC_SECRET",
                "PI_RUNNER_HMAC_KEY_FILE", "PI_SKILL_VERSION", "PI_GATEWAY_URL", "AI_ALLOW_LOCAL_MODEL_ENDPOINTS")


class VerifyStackTests(TreeCase):
    def setUp(self):
        super().setUp()
        self.vs = self.tree.load("mac_verify_stack")
        self.ctx = dict(CTX, role_passwords={item[2]: f"p@ss/{item[2]}:%" for item in self.vs.SERVICES})

    def env_for(self, name, ai_env=None):
        service = next(item for item in self.vs.SERVICES if item[0] == name)
        with patch.object(self.vs, "ai_env", return_value=dict(ai_env or {})) as fake:
            env = self.vs.build_service_env(service, self.ctx)
        return env, fake

    def test_paths_come_from_the_layout(self):
        self.assertEqual(self.vs.REPO, self.tree.app)
        self.assertEqual(self.vs.BASE, self.tree.host)
        self.assertEqual(self.vs.PG_DATA, self.tree.pg_root / "pgdata")
        self.assertEqual(self.vs.PG_LOG, self.tree.pg_root / "postgres.log")
        self.assertEqual(self.vs.ROLES_SECRET_PATH, self.tree.pg_root / "service_roles.secret.json")
        self.assertEqual(self.vs.DJANGO_SECRET_KEY_PATH, self.tree.pg_root / "django_secret_key.secret")
        self.assertEqual(self.vs.PIDS_PATH, self.tree.app / ".runtime/mac-pg-runtime/services.pids.json")
        self.assertEqual(self.vs.NODE_BIN, self.tree.support / "tools/bin/node")
        self.assertEqual(self.vs.DWS_SCRIPT,
                         self.tree.support / "tools/lib/node_modules/dingtalk-workspace-cli/bin/dws.js")
        self.assertEqual(self.vs.VITE_BIN, self.tree.app / "node_modules/vite/bin/vite.js")

    def test_service_table_is_unchanged(self):
        self.assertEqual([(s[0], s[1]) for s in self.vs.SERVICES], [
            ("sales.reader", 8001), ("sales.writer", 8002), ("finance.reader", 8011), ("finance.writer", 8012),
            ("netshop.reader", 8021), ("netshop.writer", 8022), ("market.reader", 8031),
            ("market.writer", 8032), ("products.reader", 8041), ("products.writer", 8042),
            ("inventory.reader", 8051), ("inventory.writer", 8052), ("workflow.reader", 8061),
            ("workflow.writer", 8062), ("customer_service.reader", 8071), ("customer_service.writer", 8072),
            ("bi.reader", 8081), ("erp_reference.reader", 8091), ("erp_reference.writer", 8092),
            ("access_control.reader", 8101), ("access_control.writer", 8102), ("ai.reader", 8111),
            ("ai.writer", 8112)])
        for name, _, db_role, process_role, read_only, _, _ in self.vs.SERVICES:
            self.assertEqual(db_role, "teruisi_" + name.replace(".", "_"))
            self.assertEqual(read_only, name.endswith(".reader"))
        self.assertEqual(self.vs.AI_WRITER_SERVICE[0], "ai.writer")

    def test_supervisor_watches_exactly_the_stack_ports(self):
        sup = self.tree.load("mac_daemon_supervisor")
        self.assertEqual(sup.DJANGO_PORTS, tuple(item[1] for item in self.vs.SERVICES))
        self.assertEqual(sup.FRONTEND_PORT, self.vs.FRONTEND_PORT)
        self.assertEqual(sup.PG_PORT, self.vs.PG_PORT)

    def test_common_environment(self):
        env, _ = self.env_for("sales.reader")
        self.assertEqual(env["PATH"], f"{self.tree.support / 'tools/bin'}:/usr/bin:/bin:/usr/sbin:/sbin")
        self.assertEqual(env["HOME"], str(self.tree.home))
        self.assertEqual(env["DJANGO_SECRET_KEY"], CTX["django_secret"])
        self.assertEqual(env["TERUISI_DJANGO_INTERNAL_SECRET"], CTX["internal_secret"])
        self.assertEqual(env["TERUISI_DJANGO_ENVIRONMENT"], "production")
        self.assertEqual(env["DJANGO_DEBUG"], "false")
        self.assertEqual(env["TERUISI_DJANGO_PROCESS_ROLE"], "reader")
        self.assertEqual(env["TERUISI_DJANGO_EXPECT_READ_ONLY"], "true")
        self.assertEqual(env["TERUISI_DJANGO_SALES_CACHE_SECONDS"], "300")
        self.assertEqual(env["TERUISI_DJANGO_SIGNATURE_MAX_AGE_SECONDS"], "60")
        self.assertEqual(env["TERUISI_DJANGO_SALES_AUTHORITY_EPOCH"], "sales-epoch")
        self.assertEqual(env["TERUISI_DJANGO_SALES_CUTOVER_ID"], "sales-cutover")
        for key in EXTERNAL_OFF:
            self.assertEqual(env[key], "", key)
        self.assertNotIn("AI_SECRET_ENCRYPTION_KEY", env)
        self.assertNotIn("TERUISI_DWS_NODE_PATH", env)

    def test_database_url_quotes_role_password(self):
        env, _ = self.env_for("finance.writer")
        self.assertEqual(
            env["TERUISI_DJANGO_DATABASE_URL"],
            "postgresql://teruisi_finance_writer:p%40ss%2Fteruisi_finance_writer%3A%25@127.0.0.1:55432/"
            "teruisi_sales?sslmode=disable&application_name=teruisi_mac_finance_writer&connect_timeout=5")
        service = self.vs.AI_WRITER_SERVICE
        with patch.object(self.vs, "ai_env", return_value={}):
            env = self.vs.build_service_env(service, self.ctx, application_name="teruisi_ai_pi_queue")
        self.assertIn("application_name=teruisi_ai_pi_queue&", env["TERUISI_DJANGO_DATABASE_URL"])

    def test_body_limits_and_sales_cache_per_role(self):
        expected = {"netshop.writer": 67_108_864, "market.writer": 67_108_864, "inventory.writer": 67_108_864,
                    "erp_reference.writer": 67_108_864, "products.writer": 33_554_432,
                    "customer_service.writer": 16_777_216, "finance.writer": 16_777_216,
                    "ai.writer": 16_777_216, "sales.writer": 8_388_608}
        for name, *_ in self.vs.SERVICES:
            env, _ = self.env_for(name)
            with self.subTest(service=name):
                self.assertEqual(env["TERUISI_DJANGO_MAX_BODY_BYTES"], str(expected.get(name, 4_194_304)))
                self.assertEqual(env["TERUISI_DJANGO_SALES_CACHE_SECONDS"], "300" if name == "sales.reader" else "0")

    def test_authority_variables(self):
        unprefixed = {"finance.reader", "netshop.reader", "market.reader", "products.reader", "inventory.reader",
                      "workflow.reader", "customer_service.reader", "bi.reader", "erp_reference.reader",
                      "access_control.reader"}
        for name, _, _, _, _, _, prefix in self.vs.SERVICES:
            env, _ = self.env_for(name)
            keys = {k for k in env if k.endswith("_AUTHORITY_EPOCH")}
            with self.subTest(service=name):
                if name in unprefixed:
                    self.assertEqual(keys, set())
                elif name == "workflow.writer":
                    self.assertEqual(keys, {"TERUISI_DJANGO_WORKFLOW_AUTHORITY_EPOCH",
                                            "TERUISI_DJANGO_WORKFLOW_OPERATIONS_AUTHORITY_EPOCH"})
                    self.assertEqual(env["TERUISI_DJANGO_WORKFLOW_OPERATIONS_CUTOVER_ID"],
                                     "workflow_operations-cutover")
                else:
                    self.assertEqual(keys, {f"TERUISI_DJANGO_{prefix}_AUTHORITY_EPOCH"})

    def test_only_inventory_writer_gets_dingtalk_cli(self):
        for name, *_ in self.vs.SERVICES:
            env, _ = self.env_for(name)
            with self.subTest(service=name):
                if name == "inventory.writer":
                    self.assertEqual(env["TERUISI_DWS_NODE_PATH"], str(self.tree.support / "tools/bin/node"))
                    self.assertEqual(env["TERUISI_DWS_SCRIPT_PATH"], str(self.vs.DWS_SCRIPT))
                else:
                    self.assertNotIn("TERUISI_DWS_NODE_PATH", env)

    def test_reader_fanout_urls(self):
        netshop, _ = self.env_for("netshop.reader")
        bi, _ = self.env_for("bi.reader")
        for env in (netshop, bi):
            self.assertEqual(env["TERUISI_DJANGO_SALES_READER_BASE_URL"], "http://127.0.0.1:8001")
            self.assertEqual(env["TERUISI_DJANGO_FINANCE_READER_BASE_URL"], "http://127.0.0.1:8011")
            self.assertEqual(env["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"], "http://127.0.0.1:8061")
        self.assertNotIn("TERUISI_DJANGO_INVENTORY_READER_BASE_URL", netshop)
        self.assertEqual(bi["TERUISI_DJANGO_INVENTORY_READER_BASE_URL"], "http://127.0.0.1:8051")
        self.assertEqual(bi["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"], "http://127.0.0.1:8021")
        inv_reader, _ = self.env_for("inventory.reader")
        self.assertEqual(inv_reader["TERUISI_DJANGO_NETSHOP_READER_BASE_URL"], "http://127.0.0.1:8021")
        wf_writer, _ = self.env_for("workflow.writer")
        self.assertEqual(wf_writer["TERUISI_DJANGO_WORKFLOW_READER_BASE_URL"], "http://127.0.0.1:8061")
        fin_reader, _ = self.env_for("finance.reader")
        fin_writer, _ = self.env_for("finance.writer")
        self.assertEqual(fin_reader["TERUISI_DJANGO_PRODUCTS_READER_BASE_URL"], "http://127.0.0.1:8041")
        self.assertEqual(fin_writer["TERUISI_DJANGO_PRODUCTS_READER_BASE_URL"], "http://127.0.0.1:8041")

    def test_ai_services_take_runtime_env_and_only_writer_holds_the_key(self):
        runtime = {"AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST": "https://example.test", "PI_GATEWAY_URL": "http://g"}
        reader, fake_r = self.env_for("ai.reader", runtime)
        writer, fake_w = self.env_for("ai.writer", runtime)
        fake_r.assert_called_once_with("ai_reader")
        fake_w.assert_called_once_with("ai_writer")
        self.assertEqual(reader["AI_SECRET_ENCRYPTION_KEY"], "")
        self.assertEqual(writer["AI_SECRET_ENCRYPTION_KEY"], CTX["ai_encryption_key"])
        for env in (reader, writer):
            self.assertEqual(env["TERUISI_DJANGO_AI_EDGE_BASE_URL"], "http://127.0.0.1:3000")
            self.assertEqual(env["PI_GATEWAY_URL"], "http://g")  # runtime env overrides the blank default
            self.assertEqual(env["TERUISI_DJANGO_AI_AUTHORITY_EPOCH"], "ai-epoch")
        _, fake_other = self.env_for("sales.writer", runtime)
        fake_other.assert_not_called()

    def test_ai_env_fails_closed(self):
        with patch.object(self.vs, "load_ai_runtime", side_effect=RuntimeError("bad config")):
            self.assertEqual(self.vs.ai_env("ai_writer"), {})

    def test_ai_runtime_is_loaded_from_the_running_copy(self):
        mac_tools = self.tree.app / "tools/mac"
        mac_tools.mkdir(parents=True)
        (mac_tools / "ai_runtime.py").write_text("MARKER = 'running-copy'\n", encoding="utf-8")
        saved = sys.modules.pop("ai_runtime", None)
        try:
            self.assertEqual(self.vs.load_ai_runtime().MARKER, "running-copy")
        finally:
            sys.modules.pop("ai_runtime", None)
            if saved is not None:
                sys.modules["ai_runtime"] = saved
            sys.path.remove(str(mac_tools))

    def test_dev_vars_are_read_in_place(self):
        (self.tree.app / ".dev.vars").write_text("# c\nA = 1\nB=x=y\n\nbad\n", encoding="utf-8")
        self.assertEqual(self.vs.parse_dev_vars(), {"A": "1", "B": "x=y"})

    def test_main_refuses_a_checkout_without_the_mac_venv(self):
        shutil.rmtree(self.tree.app / ".runtime")
        with patch.object(sys, "argv", ["mac_verify_stack.py", "status"]), \
                patch.object(self.vs, "status_stack") as status, self.assertRaises(SystemExit):
            self.vs.main()
        status.assert_not_called()


# ---------------------------------------------------------------- AI browser service

class FakeProc:
    def __init__(self, pid=4242, returncode=None):
        self.pid, self.returncode = pid, returncode

    def poll(self):
        return self.returncode


class AiBrowserTests(TreeCase):
    def setUp(self):
        super().setUp()
        self.vs = self.tree.load("mac_verify_stack")
        for index, path in enumerate(self.vs.AI_BROWSER_CODE):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"file {index}\n", encoding="utf-8")
        self.vs.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self.ctx = {"ai_browser_secret": "b" * 64}
        self.signals = []

    def run_ensure(self, records, *, alive=(), listening=(), digest=None, health_pid=None, proc=None, command=None,
                   released=None, listeners=()):
        """ensure_ai_browser with every process and network access faked."""
        running = set(alive)
        proc = proc or FakeProc()

        def probe():
            return True, {"pid": health_pid or proc.pid, "codeDigest": digest or self.vs.ai_browser_code_digest()}

        def kill(pid, sig):
            self.signals.append((pid, sig))
            running.discard(pid)

        out = io.StringIO()
        line = command if command is not None else f"node {self.vs.AI_BROWSER_SCRIPT}"
        with patch.object(self.vs, "pid_alive", side_effect=lambda pid: pid in running), \
                patch.object(self.vs, "is_port_listening", side_effect=list(listening) or [False]), \
                patch.object(self.vs, "port_released",
                             side_effect=lambda port: not self.vs.is_port_listening(port) if released is None else released), \
                patch.object(self.vs, "confirmed_listeners", return_value=list(listeners)), \
                patch.object(self.vs, "probe_ai_browser", side_effect=probe), \
                patch.object(self.vs, "command_line", return_value=line), \
                patch.object(self.vs.os, "kill", side_effect=kill), \
                patch.object(self.vs.subprocess, "Popen", return_value=proc) as popen, \
                contextlib.redirect_stdout(out):
            self.vs.ensure_ai_browser(records, self.ctx)
        self.output = out.getvalue()
        self.assertNotIn("b" * 64, self.output)
        return popen

    def test_stop_bridges_recovers_missing_pid_only_for_own_full_script_path(self):
        for stop_fn, port, script_path, key in (
            (self.vs.stop_dws_bridge, self.vs.DWS_BRIDGE_PORT, self.vs.DWS_BRIDGE_SCRIPT, "dwsBridge"),
            (self.vs.stop_ai_browser, self.vs.AI_BROWSER_PORT, self.vs.AI_BROWSER_SCRIPT, "aiBrowser"),
        ):
            with self.subTest(stop_fn=stop_fn.__name__):
                # Own unrecorded listener -> signalled with SIGTERM
                running = {777}
                signals = []

                def kill(pid, sig):
                    signals.append((pid, sig))
                    running.discard(pid)

                records = {key: {"pid": 999}}  # stale dead PID
                with patch.object(self.vs, "pid_alive", side_effect=lambda p: p in running), \
                        patch.object(self.vs, "confirmed_listeners", return_value=[777]) as cl, \
                        patch.object(self.vs, "command_line", return_value=f"python {script_path}"), \
                        patch.object(self.vs.os, "kill", side_effect=kill):
                    stop_fn(records)
                cl.assert_called_once_with(port)
                self.assertEqual(signals, [(777, signal.SIGTERM)])
                self.assertNotIn(key, records)

                # Another checkout or stranger on the port -> never signalled
                signals.clear()
                running = {888}
                other_checkout = f"python {self.tree.root / 'other-checkout' / 'tools/mac' / script_path.name}"
                with patch.object(self.vs, "pid_alive", side_effect=lambda p: p in running), \
                        patch.object(self.vs, "confirmed_listeners", return_value=[888]), \
                        patch.object(self.vs, "command_line", return_value=other_checkout), \
                        patch.object(self.vs.os, "kill", side_effect=kill):
                    stop_fn({})
                self.assertEqual(signals, [])

                # confirmed_listeners raises RuntimeError -> fails safely without signalling
                with patch.object(self.vs, "pid_alive", return_value=True), \
                        patch.object(self.vs, "confirmed_listeners", side_effect=RuntimeError("lsof failed")), \
                        patch.object(self.vs.os, "kill", side_effect=kill):
                    stop_fn({})
                self.assertEqual(signals, [])

    def test_secret_is_private_and_reused(self):
        first = self.vs.ensure_ai_browser_secret()
        self.assertGreaterEqual(len(first), 32)
        self.assertEqual(self.vs.ensure_ai_browser_secret(), first)
        self.assertEqual(self.vs.AI_BROWSER_SECRET_PATH, self.tree.pg_root / "ai_browser.secret")
        self.assertEqual(self.vs.AI_BROWSER_SECRET_PATH.stat().st_mode & 0o777, 0o600)

    def test_only_ai_services_get_the_url_and_secret(self):
        ctx = dict(CTX, role_passwords={item[2]: "p" for item in self.vs.SERVICES})
        for service in self.vs.SERVICES:
            with patch.object(self.vs, "ai_env", return_value={}):
                env = self.vs.build_service_env(service, ctx)
            if service[3] in {"ai_reader", "ai_writer"}:
                self.assertEqual(env["TERUISI_AI_BROWSER_URL"], "http://127.0.0.1:5793")
                self.assertEqual(env["TERUISI_AI_BROWSER_SECRET"], "b" * 64)
            else:
                self.assertNotIn("TERUISI_AI_BROWSER_SECRET", env)

    def test_starts_with_the_contract_environment(self):
        records = {}
        popen = self.run_ensure(records, alive={4242})
        args, env = popen.call_args.args[0], popen.call_args.kwargs["env"]
        self.assertEqual(args, [str(self.vs.NODE_BIN), str(self.vs.AI_BROWSER_SCRIPT)])
        self.assertEqual(env["TERUISI_AI_BROWSER_DATA_DIR"], str(self.tree.support / "ai-browser"))
        self.assertEqual(env["TERUISI_AI_BROWSER_STATE"], str(self.vs.RUNTIME_DIR / "ai-browser/state.json"))
        self.assertNotIn("TERUISI_AI_BROWSER_HEADLESS", env)
        self.assertNotIn("TERUISI_AI_BROWSER_TEST_ALLOW_ORIGIN", env)
        self.assertEqual(records["aiBrowser"], {"pid": 4242, "port": 5793})

    def test_a_current_service_is_left_alone_and_a_stale_one_is_restarted(self):
        records = {"aiBrowser": {"pid": 100}}
        popen = self.run_ensure(records, alive={100}, listening=[True], health_pid=100)
        popen.assert_not_called()
        self.assertEqual(self.signals, [])
        popen = self.run_ensure(records, alive={100, 4242}, listening=[True, False], health_pid=100, digest="old")
        self.assertEqual(self.signals, [(100, signal.SIGTERM)])
        popen.assert_called_once()

    def test_dws_bridge_restarts_when_code_digest_mismatches(self):
        self.vs.DWS_BRIDGE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        self.vs.DWS_BRIDGE_SCRIPT.write_text("# dws bridge v1\n", encoding="utf-8")
        current_digest = self.vs.dws_bridge_code_digest()
        signals = []
        running = {200}

        def kill(pid, sig):
            signals.append((pid, sig))
            running.discard(pid)

        # Matching codeDigest -> leave running bridge alone
        records = {"dwsBridge": {"pid": 200, "port": 5792}}
        with patch.object(self.vs, "pid_alive", side_effect=lambda pid: pid in running), \
                patch.object(self.vs, "is_port_listening", return_value=True), \
                patch.object(self.vs, "probe_dws_bridge", return_value=(True, {"pid": 200, "codeDigest": current_digest})), \
                patch.object(self.vs.subprocess, "Popen") as popen:
            self.vs.ensure_dws_bridge(records, {"dws_bridge_secret": "w" * 64})
        popen.assert_not_called()
        self.assertEqual(signals, [])

        # Mismatched codeDigest -> terminate old process and start fresh bridge
        running = {200, 5151}
        proc = FakeProc(pid=5151)
        with patch.object(self.vs, "pid_alive", side_effect=lambda pid: pid in running), \
                patch.object(self.vs, "confirmed_listeners", return_value=[]), \
                patch.object(self.vs, "is_port_listening", side_effect=[True, False]), \
                patch.object(self.vs, "port_released", side_effect=lambda port: not self.vs.is_port_listening(port)), \
                patch.object(self.vs, "probe_dws_bridge", side_effect=[
                    (True, {"pid": 200, "codeDigest": "stale-digest"}),
                    (True, {"pid": 5151, "codeDigest": current_digest, "dwsFound": True}),
                ]), \
                patch.object(self.vs, "command_line", return_value=f"python {self.vs.DWS_BRIDGE_SCRIPT}"), \
                patch.object(self.vs.os, "kill", side_effect=kill), \
                patch.object(self.vs.subprocess, "Popen", return_value=proc) as popen, \
                contextlib.redirect_stdout(io.StringIO()):
            self.vs.ensure_dws_bridge(records, {"dws_bridge_secret": "w" * 64})
        self.assertEqual(signals, [(200, signal.SIGTERM)])
        popen.assert_called_once()
        self.assertEqual(records["dwsBridge"]["pid"], 5151)

    def test_stop_bridges_checks_full_path_for_recorded_pid_cleans_residual_and_stop_ai_worker_unconditional(self):
        # Recorded PID pointing to another checkout's same-named script is NEVER signalled,
        # while a residual own-copy listener on the port IS signalled.
        running = {101, 202}
        signals = []

        def kill(pid, sig):
            signals.append((pid, sig))
            running.discard(pid)

        other_script = self.tree.root / "other-checkout/tools/mac/dws_local_bridge.py"
        cmds = {
            101: f"python {other_script}",
            202: f"python {self.vs.DWS_BRIDGE_SCRIPT}",
        }
        records = {"dwsBridge": {"pid": 101}}
        with patch.object(self.vs, "pid_alive", side_effect=lambda p: p in running), \
                patch.object(self.vs, "confirmed_listeners", return_value=[202]), \
                patch.object(self.vs, "command_line", side_effect=lambda p: cmds.get(p, "")), \
                patch.object(self.vs.os, "kill", side_effect=kill):
            self.vs.stop_dws_bridge(records)
        self.assertEqual(signals, [(202, signal.SIGTERM)])

        # Recorded own PID + residual second own listener -> BOTH are stopped
        signals.clear()
        running = {301, 302}
        cmds = {
            301: f"node {self.vs.AI_BROWSER_SCRIPT}",
            302: f"node {self.vs.AI_BROWSER_SCRIPT}",
        }
        with patch.object(self.vs, "pid_alive", side_effect=lambda p: p in running), \
                patch.object(self.vs, "confirmed_listeners", return_value=[302]), \
                patch.object(self.vs, "command_line", side_effect=lambda p: cmds.get(p, "")), \
                patch.object(self.vs.os, "kill", side_effect=kill):
            self.vs.stop_ai_browser({"aiBrowser": {"pid": 301}})
        self.assertEqual(signals, [(301, signal.SIGTERM), (302, signal.SIGTERM)])

        # stop_ai_worker_only unconditionally invokes stop_dws_bridge & stop_ai_browser even when pids file is empty
        self.vs.save_pids({})
        with patch.object(self.vs, "load_ai_runtime", side_effect=RuntimeError("offline")), \
                patch.object(self.vs, "stop_dws_bridge") as stop_dws, \
                patch.object(self.vs, "stop_ai_browser") as stop_browser:
            self.vs.stop_ai_worker_only()
        stop_dws.assert_called_once()
        stop_browser.assert_called_once()

    def test_a_listener_that_does_not_answer_a_connect_is_not_doubled(self):
        popen = self.run_ensure({}, listening=[False], released=False)
        popen.assert_not_called()
        self.assertIn("Warning", self.output)

    def test_dws_bridge_is_neither_doubled_nor_credited_with_another_bridges_answer(self):
        self.vs.DWS_BRIDGE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        self.vs.DWS_BRIDGE_SCRIPT.write_text("# dws bridge v1\n", encoding="utf-8")
        records = {}
        with patch.object(self.vs, "confirmed_listeners", return_value=[]), \
                patch.object(self.vs, "port_released", return_value=False), \
                patch.object(self.vs.subprocess, "Popen") as popen, contextlib.redirect_stdout(io.StringIO()):
            self.vs.ensure_dws_bridge(records, {"dws_bridge_secret": "w" * 64})
        popen.assert_not_called()

        proc = FakeProc(pid=5151)

        def old_bridge_answers():
            proc.returncode = 1  # the new one lost the port and is gone by the next look
            return True, {"pid": 200}

        with patch.object(self.vs, "confirmed_listeners", return_value=[]), \
                patch.object(self.vs, "port_released", return_value=True), \
                patch.object(self.vs, "probe_dws_bridge", side_effect=old_bridge_answers), \
                patch.object(self.vs.subprocess, "Popen", return_value=proc), \
                contextlib.redirect_stdout(io.StringIO()):
            self.vs.ensure_dws_bridge(records, {"dws_bridge_secret": "w" * 64})
        self.assertNotIn("dwsBridge", records)

    def test_a_reused_pid_is_not_signalled(self):
        records = {"aiBrowser": {"pid": 100}}
        self.run_ensure(records, alive={100}, listening=[False, False], command="/usr/bin/other program")
        self.assertEqual(self.signals, [])

    def test_a_stranger_on_the_port_and_failures_only_warn(self):
        popen = self.run_ensure({}, listening=[True])
        popen.assert_not_called()
        self.assertIn("Warning", self.output)
        records = {}
        self.run_ensure(records, proc=FakeProc(returncode=1))
        self.assertIn("exited early", self.output)
        self.assertNotIn("aiBrowser", records)
        self.ctx = {}  # any unexpected error stays inside
        self.run_ensure({})
        self.assertIn("Warning", self.output)

    def test_stop_paths_stop_it(self):
        for stop in (self.vs.stop_ai_worker_only, self.vs.stop_stack):
            with self.subTest(stop=stop.__name__):
                self.vs.save_pids({"aiBrowser": {"pid": 100}})
                with patch.object(self.vs, "load_ai_runtime", side_effect=RuntimeError("none")), \
                        patch.object(type(self.vs.WORKER), "stop", return_value=[]), \
                        patch.object(self.vs, "stop_ai_browser",
                                     side_effect=lambda records: records.pop("aiBrowser", None)) as stopped, \
                        contextlib.redirect_stdout(io.StringIO()):
                    stop()
                stopped.assert_called_once()
                self.assertNotIn("aiBrowser", self.vs.load_pids())


# ---------------------------------------------------------------- frontend worker process

# Stands in for Vite: --strictPort exit, health answer, and a slow SIGTERM like a real shutdown.
FAKE_VITE = """
import http.server, os, signal, sys, time
port = int(sys.argv[sys.argv.index("--port") + 1])
if os.environ.get("FAKE_VITE_HANGS"):
    time.sleep(60)
class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"ok": true}')
    def log_message(self, *args): pass
try:
    server = http.server.HTTPServer(("127.0.0.1", port), Health)
except OSError:
    sys.exit("Error: Port is already in use")
def stop(*_):
    time.sleep(0.7); os._exit(0)
signal.signal(signal.SIGTERM, stop)
server.serve_forever()
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class WorkerCase(TreeCase):
    """Real child processes on a free loopback port; port 3000 is never touched."""

    def setUp(self):
        super().setUp()
        self.worker = self.make_worker(self.tree.app, free_port())
        self.stranger = self.make_worker(self.tree.root / "other-checkout", self.worker.port)

    def make_worker(self, root, port):
        script = root / "node_modules/vite/bin/vite.js"
        script.parent.mkdir(parents=True)
        script.write_text(FAKE_VITE, encoding="utf-8")
        return stack_process.FrontendWorker(script, port)

    def spawn(self, worker):
        proc = subprocess.Popen([sys.executable, *worker.arguments()], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertTrue(stack_process.wait_until(lambda: stack_process.is_port_listening(worker.port), 10))
        return proc

    def dead_pid(self):
        proc = subprocess.Popen(["/usr/bin/true"])
        proc.wait()
        return proc.pid


class FrontendWorkerTests(WorkerCase):
    def test_stale_record_still_stops_the_real_listener_and_waits_for_the_port(self):
        proc = self.spawn(self.worker)
        self.assertEqual(self.worker.own_listeners(), [proc.pid])
        self.assertEqual(self.worker.stop(self.dead_pid()), [proc.pid])
        self.assertFalse(stack_process.is_port_listening(self.worker.port))
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_unidentified_listener_is_refused_and_left_alone(self):
        proc = self.spawn(self.stranger)
        for recorded in (0, proc.pid):  # not even when the record names it
            with self.subTest(recorded=recorded), self.assertRaisesRegex(RuntimeError, "已被其他进程占用"):
                self.worker.stop(recorded)
        self.assertIsNone(proc.poll())

    def test_a_stranger_is_refused_when_connecting_fails_and_when_lsof_fails(self):
        self.spawn(self.stranger)
        with patch.object(stack_process, "is_port_listening", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "已被其他进程占用"):
            self.worker.require_no_stranger()
        with patch.object(stack_process, "listeners_by_port", side_effect=RuntimeError("TimeoutExpired")), \
                self.assertRaisesRegex(RuntimeError, "无法查询端口"):
            self.worker.require_no_stranger()

    def test_recorded_pid_reused_by_another_program_is_not_signalled(self):
        other = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertEqual(self.worker.stop(other.pid), [])
        self.assertIsNone(other.poll())

    def test_stop_is_bounded(self):
        proc = self.spawn(self.worker)
        with patch.object(stack_process.FrontendWorker, "terminate"), self.assertRaisesRegex(RuntimeError, "未释放"):
            self.worker.stop(proc.pid, timeout=0.3)

    def test_lock_wait_is_bounded_and_released_on_close(self):
        path = self.tree.root / "x.lock"
        held = stack_process.acquire_lock(path, 0)
        self.assertIsNone(stack_process.acquire_lock(path, 0))
        held.close()
        stack_process.acquire_lock(path, 0).close()


class StartWorkerTests(WorkerCase):
    def setUp(self):
        super().setUp()
        self.vs = self.tree.load("mac_verify_stack")
        self.vs.LOGS_DIR.mkdir(parents=True)
        for name, value in (("WORKER", self.worker), ("FRONTEND_PORT", self.worker.port),
                            ("NODE_BIN", Path(sys.executable)), ("WORKER_READY_SECONDS", 10)):
            patcher = patch.object(self.vs, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.kill_own)

    def kill_own(self):
        for pid in self.worker.own_listeners():
            os.kill(pid, signal.SIGKILL)

    def count_worker_spawns(self):
        """Real Popen, remembering only the worker children (subprocess.run uses Popen too)."""
        spawned, popen = [], subprocess.Popen

        def record(args, *rest, **kwargs):
            proc = popen(args, *rest, **kwargs)
            if args[0] == sys.executable:
                spawned.append(proc)
            return proc

        patcher = patch.object(self.vs.subprocess, "Popen", side_effect=record)
        patcher.start()
        self.addCleanup(patcher.stop)
        return spawned

    def saved_worker(self):
        return self.vs.load_pids().get("worker")

    def test_records_the_listener(self):
        self.vs.start_worker({"django": {}})
        self.assertEqual([self.saved_worker()["pid"]], self.worker.own_listeners())

    def test_recorded_listener_is_kept(self):
        proc = self.spawn(self.worker)
        spawned = self.count_worker_spawns()
        self.vs.start_worker({"worker": {"pid": proc.pid, "port": self.worker.port}})
        self.assertEqual(spawned, [])
        self.assertIsNone(proc.poll())

    def test_unrecorded_own_listener_is_replaced(self):
        # 2026-12-13: 16960 held the port, services.pids.json said 16968.
        old = self.spawn(self.worker)
        self.vs.start_worker({"worker": {"pid": self.dead_pid(), "port": self.worker.port}})
        self.assertEqual(old.wait(timeout=5), 0)
        self.assertEqual([self.saved_worker()["pid"]], self.worker.own_listeners())
        self.assertNotEqual(self.saved_worker()["pid"], old.pid)

    def test_child_that_lost_the_port_is_not_ready(self):
        # The other listener answers the health probe, so only the pid tells them apart.
        other = self.spawn(self.worker)
        with patch.object(stack_process.FrontendWorker, "stop", return_value=[]), \
                self.assertRaisesRegex(RuntimeError, "已退出"):
            self.vs.start_worker({"django": {"x": 1}, "worker": {"pid": self.dead_pid()}})
        self.assertIsNone(self.saved_worker())
        self.assertEqual(self.vs.load_pids()["django"], {"x": 1})
        self.assertIsNone(other.poll())

    def test_child_that_never_listens_is_not_left_behind(self):
        spawned = self.count_worker_spawns()
        with patch.dict(os.environ, {"FAKE_VITE_HANGS": "1"}), patch.object(self.vs, "WORKER_READY_SECONDS", 1), \
                patch.object(self.vs, "probe_worker_ready") as probe, self.assertRaises(RuntimeError):
            self.vs.start_worker({})
        probe.assert_not_called()
        self.assertEqual(spawned[0].wait(timeout=5), -signal.SIGTERM)
        self.assertIsNone(self.saved_worker())

    def test_stop_reports_an_unidentified_listener_but_still_stops_django(self):
        proc = self.spawn(self.stranger)
        django = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(django.kill)
        self.vs.save_pids({"django": {"x": {"pid": django.pid}}})
        with patch.object(self.vs, "load_ai_runtime", side_effect=RuntimeError("offline")), \
                patch.object(self.vs, "django_owned", return_value=True), \
                patch.object(self.vs, "pid_alive", side_effect=lambda pid: django.poll() is None), \
                self.assertRaisesRegex(RuntimeError, "已被其他进程占用"):
            self.vs.stop_stack()
        self.assertEqual(django.wait(timeout=5), -signal.SIGTERM)
        self.assertIsNone(proc.poll())


# ---------------------------------------------------------------- Django pid records

FAKE_WAITRESS = r"""
import http.server, json, pathlib, sys, time
port = int(next(a for a in sys.argv if a.startswith("--listen=")).rsplit(":", 1)[1])
if pathlib.Path(f"fail-{port}").exists():
    sys.exit(1)
if pathlib.Path(f"delay-{port}").exists():
    time.sleep(float(pathlib.Path(f"delay-{port}").read_text()))
class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        self.wfile.write(json.dumps(dict.fromkeys(("status", "database", "reader", "writer"), "ready")).encode())
    def log_message(self, *args): pass
try:
    server = http.server.HTTPServer(("127.0.0.1", port), Health)
except OSError:
    sys.exit("Error: Port is already in use")
server.serve_forever()
"""


class DjangoStackCase(TreeCase):
    """Real stand-ins for the Django services on free loopback ports; the live ports are never touched."""

    def fake_backend(self, root):
        package = root / "waitress"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "__main__.py").write_text(FAKE_WAITRESS, encoding="utf-8")
        return root

    def fake_services(self, table, count):
        return [(item[0], free_port(), *item[2:]) for item in table[:count]]

    def spawn_service(self, service, cwd=None):
        _, port, _, role, *_ = service
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "waitress", f"--listen=127.0.0.1:{port}", f"--ident=teruisi-mac-{role}",
             "teruisi_backend.wsgi:application"],
            cwd=cwd or self.backend, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        self.assertTrue(stack_process.wait_until(lambda: stack_process.is_port_listening(port), 10))
        return proc

    def dead_pid(self):
        proc = subprocess.Popen(["/usr/bin/true"])
        proc.wait()
        return proc.pid

    def record(self, service, pid):
        return {"pid": pid, "port": service[1], "processRole": service[3]}


class ListenerQueryTests(unittest.TestCase):
    def test_a_failed_query_is_not_an_empty_port(self):
        def lsof(code, out="", err=""):
            return patch.object(stack_process.subprocess, "run",
                                return_value=subprocess.CompletedProcess([], code, stdout=out, stderr=err))

        ours = "p123\nf5\nn127.0.0.1:8001\n"
        with lsof(1):
            self.assertEqual(stack_process.confirmed_listeners(8001), [])
        with lsof(0, ours):
            self.assertEqual(stack_process.confirmed_listeners(8001), [123])
        # A wildcard address holds the port; another address of it, or a longer port number, does not.
        with lsof(0, "p1\nf3\nn*:8001\np2\nf4\nn[::1]:8001\np3\nf5\nn192.0.2.1:8001\np4\nf6\nn127.0.0.1:18001\n"):
            self.assertEqual(stack_process.listeners_by_port([8001, 8002]), {8001: [1], 8002: []})
        with patch.object(stack_process, "is_port_listening", return_value=False):
            with lsof(1):
                self.assertTrue(stack_process.port_released(8001))
            for held in (lsof(0, ours), lsof(2)):
                with held:
                    self.assertFalse(stack_process.port_released(8001))
            with lsof(2):
                self.assertEqual(stack_process.held_ports([8002, 8001]), [8001, 8002])
        for failure in (lsof(1, err="lsof: can't read\n"), lsof(2),
                        patch.object(stack_process.subprocess, "run", side_effect=OSError("no more processes"))):
            with failure, self.assertRaisesRegex(RuntimeError, "无法查询端口 8001"):
                stack_process.confirmed_listeners(8001)

    def test_a_listener_on_another_loopback_address_does_not_hold_the_port(self):
        for family, host, held in ((socket.AF_INET, "127.0.0.1", True), (socket.AF_INET6, "::1", False)):
            with self.subTest(host=host), socket.socket(family) as s:
                s.bind((host, 0))
                s.listen()
                port = s.getsockname()[1]
                self.assertEqual(stack_process.confirmed_listeners(port), [os.getpid()] if held else [])
                self.assertEqual(stack_process.port_released(port), not held)

    def test_a_hung_working_directory_query_is_a_reported_failure(self):
        with patch.object(stack_process, "confirmed_listeners", return_value=[123]), \
                patch.object(stack_process, "command_line", return_value="x"), \
                patch.object(stack_process.subprocess, "run", side_effect=subprocess.TimeoutExpired("lsof", 5)), \
                self.assertRaisesRegex(RuntimeError, "工作目录"):
            stack_process.django_owned({"pid": 123, "port": 8001}, Path("/tmp"))


class StartStackRecordTests(DjangoStackCase):
    def setUp(self):
        super().setUp()
        self.vs = self.tree.load("mac_verify_stack")
        self.vs.LOGS_DIR.mkdir(parents=True)
        self.backend = self.fake_backend(self.vs.BACKEND)
        self.services = self.fake_services(self.vs.SERVICES, 2)
        ctx = dict(CTX, role_passwords={item[2]: "p" for item in self.vs.SERVICES})
        secrets_file = {"TERUISI_DJANGO_INTERNAL_SECRET": "i" * 40, "AI_SECRET_ENCRYPTION_KEY": "k" * 40}
        for name, value in (("SERVICES", self.services), ("VENV_PYTHON", Path(sys.executable))):
            self.patch(self.vs, name, value)
        for name in ("ensure_postgres_running", "stop_conflicting_old_sqlite_dev_ports", "ensure_dws_bridge",
                     "ensure_ai_browser", "start_worker", "ensure_ai_runtime"):
            self.patch(self.vs, name, lambda *a, **k: None)
        self.patch(self.vs, "parse_dev_vars", lambda: secrets_file)
        self.patch(self.vs, "stack_context", lambda: ctx)
        self.patch(self.vs, "ai_env", lambda role: {})
        self.spawned, popen = [], subprocess.Popen

        def remember(args, *rest, **kwargs):
            proc = popen(args, *rest, **kwargs)
            if "waitress" in args and kwargs.get("env"):  # only start_stack passes a service environment
                self.spawned.append(proc)
                self.addCleanup(proc.wait)
                self.addCleanup(proc.kill)
            return proc

        self.patch(self.vs.subprocess, "Popen", remember)

    def patch(self, target, name, value):
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.vs.start_stack()

    def saved(self):
        return {name: rec["pid"] for name, rec in self.vs.load_pids().get("django", {}).items()}

    def test_failed_connect_probe_does_not_replace_the_record_of_a_live_listener(self):
        # 2026-12-26 01:45: ports exhausted, every connect failed, the old services kept listening.
        old = {s[0]: self.spawn_service(s).pid for s in self.services}
        self.vs.save_pids({"django": {s[0]: self.record(s, old[s[0]]) for s in self.services}})
        with patch.object(self.vs, "is_port_listening", return_value=False), \
                patch.object(stack_process, "is_port_listening", return_value=False):
            self.start()
        self.assertEqual(self.saved(), old)
        self.assertEqual(self.spawned, [])

    def test_records_each_new_listener(self):
        self.start()
        self.assertEqual({name: [pid] for name, pid in self.saved().items()},
                         {s[0]: stack_process.confirmed_listeners(s[1]) for s in self.services})

    def test_exited_child_is_not_recorded(self):
        (self.backend / f"fail-{self.services[1][1]}").touch()
        self.vs.save_pids({"django": {self.services[1][0]: self.record(self.services[1], self.dead_pid())}})
        with self.assertRaisesRegex(RuntimeError, "sales.writer.*已退出"):
            self.start()
        self.assertEqual(self.saved(), {"sales.reader": self.spawned[0].pid})

    def shorten_the_wait(self, seconds):
        real = self.vs.record_spawned
        self.patch(self.vs, "record_spawned",
                   lambda records, spawned, deadline: real(records, spawned, time.monotonic() + seconds))

    def test_a_slow_service_is_left_running_and_adopted_by_the_next_start(self):
        port = self.services[1][1]
        (self.backend / f"delay-{port}").write_text("4", encoding="utf-8")
        self.shorten_the_wait(2)
        with self.assertRaisesRegex(RuntimeError, "sales.writer.*仍在运行"):
            self.start()
        slow = self.spawned[1]
        self.assertIsNone(slow.poll())
        self.assertEqual(self.saved(), {"sales.reader": self.spawned[0].pid})
        self.assertTrue(stack_process.wait_until(lambda: stack_process.is_port_listening(port), 10))
        self.start()
        self.assertEqual(self.saved(), {"sales.reader": self.spawned[0].pid, "sales.writer": slow.pid})
        self.assertEqual(len(self.spawned), 2)

    def test_children_are_not_ended_while_the_listeners_cannot_be_queried(self):
        self.shorten_the_wait(1)
        with patch.object(self.vs, "confirmed_listeners", side_effect=RuntimeError("无法查询端口 1 的监听进程")), \
                self.assertRaisesRegex(RuntimeError, "无法查询端口.*仍在运行"):
            self.start()
        self.assertEqual([proc.poll() for proc in self.spawned], [None, None])
        self.assertEqual(self.saved(), {})

    def test_a_child_whose_port_another_process_holds_is_ended(self):
        holder = self.spawn_service(self.services[0])
        child = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        failed = self.vs.record_spawned({"django": {}}, {"sales.reader": (child, self.services[0][1], "reader")},
                                        time.monotonic())
        self.assertRegex(failed["sales.reader"], "被其他进程")
        self.assertEqual(child.wait(5), -signal.SIGTERM)
        self.assertIsNone(holder.poll())

    def test_a_program_on_another_address_of_the_port_does_not_block_the_start(self):
        with socket.socket(socket.AF_INET6) as other:
            other.bind(("::1", self.services[0][1]))
            other.listen()
            self.start()
        self.assertEqual(len(self.saved()), 2)

    def test_a_failure_at_the_second_service_keeps_the_first_record(self):
        # Another checkout's service holds the second port.
        other = self.spawn_service(self.services[1], cwd=self.fake_backend(self.tree.root / "other-checkout"))
        with self.assertRaisesRegex(RuntimeError, "身份不明"):
            self.start()
        self.assertEqual(self.saved(), {"sales.reader": self.spawned[0].pid})
        self.assertEqual(stack_process.confirmed_listeners(self.services[0][1]), [self.spawned[0].pid])
        self.assertIsNone(other.poll())

    def test_wrong_records_of_our_own_listeners_are_corrected(self):
        live = {s[0]: self.spawn_service(s).pid for s in self.services}
        self.vs.save_pids({"django": {self.services[0][0]: self.record(self.services[0], self.dead_pid())}})
        self.start()
        self.assertEqual(self.saved(), live)
        self.assertEqual(self.spawned, [])

    def test_unidentified_listener_is_neither_claimed_nor_stopped(self):
        other = self.spawn_service(self.services[0], cwd=self.fake_backend(self.tree.root / "other-checkout"))
        stale = {self.services[0][0]: self.record(self.services[0], other.pid)}
        self.vs.save_pids({"django": stale})
        with self.assertRaisesRegex(RuntimeError, "身份不明"):
            self.start()
        self.assertEqual(self.vs.load_pids()["django"], stale)
        self.assertIsNone(other.poll())
        self.assertEqual(self.spawned, [])

    def test_identity_is_readable_without_a_utf8_locale(self):
        backend = self.fake_backend(self.tree.root / "运营系统" / "backend")
        proc = self.spawn_service(self.services[0], cwd=backend)
        with patch.dict(os.environ, {}, clear=True):
            found = stack_process.verified_django(self.services[0][1], self.services[0][3], backend)
        self.assertEqual(found, self.record(self.services[0], proc.pid))

    def test_nothing_starts_when_the_listeners_cannot_be_queried(self):
        with patch.object(stack_process, "confirmed_listeners", side_effect=RuntimeError("无法查询端口 1 的监听进程")), \
                self.assertRaisesRegex(RuntimeError, "无法查询端口"):
            self.start()
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.saved(), {})


# ---------------------------------------------------------------- publish

def git(repo, *args):
    REAL_RUN(["git", "-C", str(repo), *args], check=True, capture_output=True)


class PublishTests(DjangoStackCase):
    def setUp(self):
        super().setUp()
        src = self.tree.outer
        git(src.parent, "init", "-q", "-b", "main", str(src))
        git(src, "config", "user.email", "t@example.invalid")
        git(src, "config", "user.name", "t")
        (src / "backend").mkdir()
        (src / "backend/views.py").write_text("v1\n", encoding="utf-8")
        (src / "README.md").write_text("doc\n", encoding="utf-8")
        (src / ".gitignore").write_text("/本机文件/\n", encoding="utf-8")
        git(src, "add", "-A")
        git(src, "commit", "-q", "-m", "c1")
        self.pub = self.tree.load("mac_publish")
        self.pub.WORKER = stack_process.FrontendWorker(self.pub.WORKER.vite_bin, free_port())
        self.real_services = self.pub.stack_script.SERVICES
        self.pub.stack_script.SERVICES = []  # the pre-publish check must never look at the live ports
        self.calls = []

    def stack_lock_free(self):
        lock = stack_process.acquire_lock(self.pub.STACK_LOCK, 0)
        if lock:
            lock.close()
        return lock is not None

    def fake_run(self, argv, *args, **kwargs):
        self.calls.append(list(map(str, argv)))
        if str(self.pub.VERIFY_STACK_SCRIPT) in map(str, argv):
            self.assertTrue(self.pub.PAUSE_FILE.is_file(), "pause lock must be held while restarting")
            self.assertFalse(self.stack_lock_free(), "no other start may run during a publish")
            return subprocess.CompletedProcess(argv, 0, stdout="PostgreSQL: running\nDjango services ready: 23/23\n"
                                                                "Worker (127.0.0.1:3000): ready\n", stderr="")
        return REAL_RUN(argv, *args, **kwargs)

    def fake_restart(self, *args, **kwargs):
        self.assertTrue(self.pub.PAUSE_FILE.is_file())
        self.assertFalse(self.stack_lock_free())
        if self.restart_error:
            raise self.restart_error
        return self.helper_restarted

    restart_error = None

    helper_restarted = True

    def publish(self, **kwargs):
        restarts = {}
        with patch.object(self.pub.subprocess, "run", side_effect=self.fake_run), \
                patch.object(self.pub, "check_helper_idle", return_value=(True, "idle")), \
                patch.object(self.pub, "run_migrations") as migrate:
            for name in ("restart_django_and_worker", "restart_worker_only", "restart_dingtalk_if_enabled",
                         "restart_helper_if_idle"):
                restarts[name] = patch.object(self.pub, name, side_effect=self.fake_restart).start()
            try:
                self.pub.do_publish(**{"pull": False, "scheduled": True, "force": False, "include_dirty": False,
                                       **kwargs})
            finally:
                patch.stopall()
        return restarts, migrate

    def test_paths_come_from_the_layout(self):
        self.assertEqual(self.pub.OUTER_REPO, self.tree.outer)
        self.assertEqual(self.pub.INNER_REPO, self.tree.app)
        self.assertEqual(self.pub.MIGRATION_BASE, self.tree.host)
        self.assertEqual(self.pub.VERIFY_STACK_SCRIPT, self.tree.app / "tools/mac/stack/mac_verify_stack.py")
        self.assertEqual(self.pub.AUTOIMPORT_HELPER_SCRIPT, self.tree.app / "tools/mac/stack/mac_autoimport_helper.sh")
        self.assertEqual(self.pub.SCHEDULE_PLIST, self.tree.home / "Library/LaunchAgents/com.teruisi.mac-auto-publish.plist")

    def test_pause_lock_is_shared_with_the_supervisor(self):
        sup = self.tree.load("mac_daemon_supervisor")
        self.assertEqual(self.pub.PAUSE_FILE, sup.PAUSE_FILE)
        self.assertEqual(self.pub.DINGTALK_ENABLED_FILE, sup.DINGTALK_ENABLED_FILE)
        self.assertEqual(self.pub.STACK_LOCK, sup.DESKTOP_LOCK)

    def test_worker_and_pid_file_match_the_stack_script(self):
        vs = self.tree.load("mac_verify_stack")
        self.assertEqual(self.tree.load("mac_publish").WORKER, vs.WORKER)
        self.assertEqual(self.pub.PIDS_PATH, vs.PIDS_PATH)

    def test_publish_is_deferred_while_another_start_runs(self):
        lock = stack_process.acquire_lock(self.pub.STACK_LOCK, 0)
        self.addCleanup(lock.close)
        with patch.object(self.pub, "STACK_LOCK_WAIT_SECONDS", 0), patch.object(self.pub, "sync_files") as sync:
            with self.assertRaises(SystemExit) as raised:
                self.publish(scheduled=False)
        self.assertEqual(raised.exception.code, 2)
        sync.assert_not_called()
        self.assertFalse(self.pub.PAUSE_FILE.exists())

    def test_unidentified_listener_stops_the_publish_before_any_file_is_synced(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", self.pub.WORKER.port))
            s.listen()
            with patch.object(self.pub, "sync_files") as sync, self.assertRaisesRegex(RuntimeError, "已被其他进程占用"):
                self.publish()
        sync.assert_not_called()
        self.assertTrue(self.stack_lock_free())

    def test_missing_helper_restart_keeps_the_previous_receipt(self):
        for rel, restarted in (("tools/a.ts", True), ("tools/b.ts", False)):
            (self.tree.outer / "tools").mkdir(exist_ok=True)
            (self.tree.outer / rel).write_text("x", encoding="utf-8")
            git(self.tree.outer, "add", "-A")
            git(self.tree.outer, "commit", "-qm", rel)
            self.helper_restarted = restarted
            if not restarted:
                previous = self.pub.PUBLISHED_RECEIPT.read_bytes()
                with self.assertRaises(RuntimeError):
                    self.publish()
                self.assertEqual(self.pub.PUBLISHED_RECEIPT.read_bytes(), previous)
                continue
            self.publish()
            receipt = json.loads(self.pub.PUBLISHED_RECEIPT.read_text(encoding="utf-8"))
            self.assertIn("helper_5791", receipt["restarted"])
            self.assertEqual(receipt["restartSkipped"], [])

    def test_helper_restart_reports_whether_it_happened(self):
        for idle in (True, False):
            with patch.object(self.pub, "check_helper_idle", return_value=(idle, "idle")), \
                    patch.object(self.pub.subprocess, "run") as run, patch.object(self.pub, "wait_until", return_value=True):
                if idle:
                    self.assertTrue(self.pub.restart_helper_if_idle("a" * 32))
                else:
                    with self.assertRaises(RuntimeError):
                        self.pub.restart_helper_if_idle("a" * 32)
            self.assertEqual(run.called, idle)

    def test_a_failed_publish_is_restarted_by_the_next_one_although_no_file_differs(self):
        self.restart_error = RuntimeError("端口未释放")
        with self.assertRaisesRegex(RuntimeError, "端口未释放"):
            self.publish()
        self.assertEqual((self.tree.app / "backend/views.py").read_text(encoding="utf-8"), "v1\n")
        self.assertFalse(self.pub.PUBLISHED_RECEIPT.exists())
        self.restart_error = None
        restarts, _ = self.publish()
        restarts["restart_django_and_worker"].assert_called_once_with(keep_worker=True)
        receipt = json.loads(self.pub.PUBLISHED_RECEIPT.read_text(encoding="utf-8"))
        self.assertEqual((receipt["syncedFilesCount"], receipt["scope"]["backend"], receipt["scope"]["docsOnly"]),
                         (0, True, False))
        self.assertFalse(self.pub.UNFINISHED_PUBLISH.exists())

    def test_helper_state_is_unknown_when_the_listeners_cannot_be_queried(self):
        with patch.object(self.pub, "is_port_listening", return_value=False), \
                patch.object(self.pub, "confirmed_listeners", side_effect=RuntimeError("TimeoutExpired")):
            self.assertEqual(self.pub.check_helper_idle(), (False, "5791 状态无法核实"))

    def test_helper_is_not_started_while_the_old_listener_is_still_there(self):
        with patch.object(self.pub, "check_helper_idle", return_value=(True, "idle")), \
                patch.object(self.pub.subprocess, "run") as run, \
                patch.object(self.pub, "is_port_listening", return_value=False), \
                patch.object(self.pub, "port_released", return_value=False), \
                patch.object(self.pub, "wait_until", side_effect=lambda done, timeout: done()), \
                self.assertRaisesRegex(RuntimeError, "5791 未释放"):
            self.pub.restart_helper_if_idle("a" * 32)
        self.assertEqual(run.call_count, 1)  # stop only

    def test_django_restart_waits_for_the_ports_and_stops_the_worker_first(self):
        self.pub.PIDS_PATH.write_text(json.dumps({"django": {"x": {"pid": 111, "port": 1}}, "worker": {"pid": 222}}),
                                      encoding="utf-8")
        events = []
        answers = iter([[1], [1], []])
        with patch.object(stack_process.FrontendWorker, "stop", side_effect=lambda pid: events.append(("worker", pid)) or []), \
                patch.object(self.pub, "django_owned", return_value=True), \
                patch.object(self.pub.os, "kill", side_effect=lambda pid, sig: events.append(("django", pid))), \
                patch.object(self.pub, "held_ports", side_effect=lambda ports: next(answers)), \
                patch.object(self.pub, "start_stack", side_effect=lambda: events.append(("start", next(answers, "free")))):
            self.pub.restart_django_and_worker()
        self.assertEqual(events, [("worker", 222), ("django", 111), ("start", "free")])
        with patch.object(self.pub, "django_owned", return_value=True), patch.object(self.pub.os, "kill"), \
                patch.object(self.pub, "held_ports", return_value=[1]), \
                patch.object(self.pub, "DJANGO_STOP_SECONDS", 0), patch.object(self.pub, "start_stack") as start, \
                self.assertRaisesRegex(RuntimeError, "未释放"):
            self.pub.restart_django_and_worker(keep_worker=True)
        start.assert_not_called()

    def test_scheduled_publish_ships_local_head_only(self):
        src = self.tree.outer
        (src / "backend/views.py").write_text("v2\n", encoding="utf-8")
        git(src, "commit", "-qam", "c2")
        head = REAL_RUN(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        restarts, migrate = self.publish()
        self.assertEqual((self.tree.app / "backend/views.py").read_text(encoding="utf-8"), "v2\n")
        self.assertEqual((self.tree.app / "README.md").read_text(encoding="utf-8"), "doc\n")
        self.assertFalse(any("fetch" in c or "merge" in c or "pull" in c for c in self.calls), self.calls)
        restarts["restart_django_and_worker"].assert_called_once_with(keep_worker=True)
        restarts["restart_worker_only"].assert_not_called()
        migrate.assert_not_called()
        self.assertFalse(self.pub.PAUSE_FILE.exists())
        receipt = json.loads(self.pub.PUBLISHED_RECEIPT.read_text(encoding="utf-8"))
        self.assertEqual((receipt["commit"], receipt["mode"], receipt["status"]), (head, "scheduled", "deployed_and_ready"))

    def test_scheduled_publish_is_postponed_when_source_is_dirty(self):
        for dirty in ("backend/views.py", "backend/untracked.py"):
            (self.tree.outer / dirty).write_text("half done\n", encoding="utf-8")
            with self.subTest(dirty=dirty):
                restarts, _ = self.publish()
                self.assertFalse((self.tree.app / "backend").exists())
                self.assertFalse(self.pub.PUBLISHED_RECEIPT.exists())
                self.assertFalse(self.pub.PAUSE_FILE.exists())
                for fake in restarts.values():
                    fake.assert_not_called()
            git(self.tree.outer, "checkout", "--", "backend/views.py")

    def test_pause_lock_released_when_publish_fails(self):
        with patch.object(self.pub, "sync_files", side_effect=RuntimeError("boom")), self.assertRaises(RuntimeError):
            self.publish()
        self.assertFalse(self.pub.PAUSE_FILE.exists())
        self.assertTrue(self.stack_lock_free())

    def test_second_publish_is_refused_while_one_holds_the_lock(self):
        self.pub.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with self.pub.PUBLISH_LOCK.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(SystemExit) as raised:
                self.publish()
        self.assertEqual(raised.exception.code, 1)

    def test_scheduled_publish_waits_for_busy_helper(self):
        (self.tree.outer / "backend/views.py").write_text("v3\n", encoding="utf-8")
        git(self.tree.outer, "commit", "-qam", "c3")
        with patch.object(self.pub, "check_helper_idle", return_value=(False, "busy")), \
                patch.object(self.pub, "sync_files") as sync:
            self.pub.do_publish(pull=False, scheduled=True, force=False, include_dirty=False)
        sync.assert_not_called()

    def test_scope_classification(self):
        scope = self.pub.classify_scope
        self.assertTrue(scope(["README.md"])["docsOnly"])
        self.assertTrue(scope(["backend/sales/migrations/0001_x.py"])["migrations"])
        self.assertTrue(scope(["backend/requirements-dingtalk.txt"])["pythonDeps"])
        self.assertEqual({k for k, v in scope(["package-lock.json"]).items() if v}, {"npmDeps", "frontend", "helperTools"})
        self.assertEqual({k for k, v in scope(["lib/a.ts"]).items() if v}, {"frontend", "helperTools"})
        self.assertEqual({k for k, v in scope(["tools/mac/stack/mac_publish.py"]).items() if v}, {"helperTools"})
        self.assertEqual({k for k, v in scope(["tools/mac/work_trace_local_bridge.py"]).items() if v}, {"workTraceBridge"})
        self.assertEqual({k for k, v in scope(["tools/mac/install_work_trace_bridge.py"]).items() if v}, {"workTraceBridge"})
        self.assertEqual({k for k, v in scope(["vite.config.ts"]).items() if v}, {"frontend"})

    def test_protected_paths_are_never_synced(self):
        for rel in (".dev.vars", ".env", ".env.local", ".runtime/x", ".wrangler/r2", "node_modules/a",
                    "本机文件/a", "dist/x", "./.dev.vars",
                    "config/dingtalk-replenishment.local.json", "./config/dingtalk-replenishment.local.json"):
            self.assertTrue(self.pub.is_protected(rel), rel)
        for rel in ("backend/x.py", "tools/mac/stack/mac_publish.py", ".github/x"):
            self.assertFalse(self.pub.is_protected(rel), rel)

    def test_non_ascii_paths_are_published(self):
        src = self.tree.outer
        names = ["docs/规范/导入与自动化.md", "lib/中文 模块.ts", "config/with space.json"]
        for name in names:
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(name, encoding="utf-8")
        REAL_RUN(["git", "-C", str(src), "add", "-A"], check=True)
        untracked = "docs/未跟踪.md"
        (src / untracked).write_text("x", encoding="utf-8")
        listed = self.pub.list_outer_source_files(include_dirty=False)
        self.assertLessEqual(set(names), set(listed))
        self.assertNotIn(untracked, listed)
        dirty = self.pub.list_outer_source_files(include_dirty=True)
        self.assertIn(untracked, dirty)
        self.assertFalse([name for name in dirty if name.startswith("本机文件/")])
        changed = self.pub.compute_changes(include_dirty=False)
        self.assertLessEqual(set(names), set(changed))
        self.assertTrue(self.pub.classify_scope(["lib/中文 模块.ts"])["frontend"])
        self.pub.sync_files(changed)
        for name in names:
            self.assertEqual((self.tree.app / name).read_text(encoding="utf-8"), name)
        self.assertEqual(self.pub.compute_changes(include_dirty=False), [])

    def test_autoimport_rules_keep_local_switches(self):
        src, dst = self.tree.root / "src.json", self.tree.root / "dst.json"
        src.write_text(json.dumps({"v": 2, "rules": [{"ruleKey": "a", "enabled": False, "x": 2},
                                                     {"ruleKey": "b", "enabled": True}]}), encoding="utf-8")
        dst.write_text(json.dumps({"v": 1, "rules": [{"ruleKey": "a", "enabled": True, "x": 1}]}), encoding="utf-8")
        merged = json.loads(self.pub.merge_autoimport_rules(src, dst))
        self.assertEqual(merged, {"v": 2, "rules": [{"ruleKey": "a", "enabled": True, "x": 2},
                                                    {"ruleKey": "b", "enabled": True}]})

    def test_schedule_plist_runs_this_script_daily_at_0330_by_default(self):
        with patch.object(sys, "argv", ["mac_publish.py", "schedule", "enable"]), \
                patch.object(self.pub, "enable_schedule") as enable:
            self.pub.main()
        enable.assert_called_once_with(3, 30)
        plist = plistlib.loads(self.pub.schedule_plist_content(3, 30).encode("utf-8"))
        self.assertEqual(plist["Label"], "com.teruisi.mac-auto-publish")
        self.assertEqual(plist["ProgramArguments"], [str(self.tree.app / ".runtime/mac-pg-runtime/venv/bin/python"),
                                                     str(HERE / "mac_publish.py"), "publish", "--scheduled"])
        self.assertEqual(plist["StartCalendarInterval"], {"Hour": 3, "Minute": 30})
        self.assertEqual(plist["WorkingDirectory"], str(self.tree.host))
        self.assertEqual(plist["EnvironmentVariables"]["HOME"], str(self.tree.home))
        self.assertTrue(plist["EnvironmentVariables"]["PATH"].startswith(
            f"{self.tree.home / '.local/bin'}:{self.tree.support / 'tools/bin'}:"))
        self.assertEqual(plist["StandardOutPath"],
                         str(self.tree.app / ".runtime/mac-pg-runtime/logs/launchd-auto-publish.stdout.log"))

    def test_publish_refuses_when_source_is_the_running_copy(self):
        self.tree.config.write_text(json.dumps({"appRoot": str(self.tree.app), "supportDir": str(self.tree.support),
                                                "sourceRepo": str(self.tree.app)}), encoding="utf-8")
        pub = self.tree.load("mac_publish")
        with patch.object(sys, "argv", ["mac_publish.py", "publish"]), \
                patch.object(pub, "do_publish") as do_publish, self.assertRaises(SystemExit):
            pub.main()
        do_publish.assert_not_called()

    def test_helper_restart_passes_resolved_roots(self):
        with patch.object(self.pub, "check_helper_idle", return_value=(True, "idle")), \
                patch.object(self.pub.subprocess, "run") as run, patch.object(self.pub, "wait_until", return_value=True):
            self.pub.restart_helper_if_idle("a" * 32)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["TERUISI_MAC_APP_ROOT"], str(self.tree.app))
            self.assertEqual(call.args[0][1], str(self.pub.AUTOIMPORT_HELPER_SCRIPT))

    def fake_stack(self):
        """All 23 services of the check, moved to free ports."""
        script = self.pub.stack_script
        self.backend = self.fake_backend(script.BACKEND)
        services = self.fake_services(self.real_services, 23)
        script.SERVICES = services
        return script, services

    def test_22_stale_django_records_are_corrected_and_the_publish_goes_on(self):
        script, services = self.fake_stack()
        live = {s[0]: self.spawn_service(s).pid for s in services}
        stale = {s[0]: self.record(s, self.dead_pid()) for s in services}
        stale[services[0][0]] = self.record(services[0], live[services[0][0]])
        script.save_pids({"django": stale, "worker": {"pid": 222}})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            restarts, _ = self.publish()
        self.assertEqual(script.load_pids(),
                         {"django": {s[0]: self.record(s, live[s[0]]) for s in services}, "worker": {"pid": 222}})
        self.assertEqual(out.getvalue().count("已改正"), 22)
        restarts["restart_django_and_worker"].assert_called_once()
        self.assertTrue(self.pub.PUBLISHED_RECEIPT.is_file())

    def test_one_unidentified_django_listener_stops_the_publish_before_anything_changes(self):
        script, services = self.fake_stack()
        other = self.fake_backend(self.tree.root / "other-checkout")
        procs = [self.spawn_service(s, cwd=other if i == 1 else None) for i, s in enumerate(services[:3])]
        script.save_pids({"django": {s[0]: self.record(s, self.dead_pid()) for s in services[:3]}})
        with patch.object(self.pub, "sync_files") as sync, \
                patch.object(stack_process.FrontendWorker, "stop") as stop_worker, \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(RuntimeError, "sales.writer.*身份不明"):
            self.publish()
        sync.assert_not_called()
        stop_worker.assert_not_called()
        self.assertEqual([proc.poll() for proc in procs], [None, None, None])
        self.assertFalse(self.pub.PAUSE_FILE.exists())
        self.assertTrue(self.stack_lock_free())
        self.assertEqual(script.load_pids()["django"]["sales.reader"]["pid"], procs[0].pid)


class RestartDjangoTests(DjangoStackCase):
    """restart_django_and_worker, as used by a publish and by mac_control restart-full."""

    def setUp(self):
        super().setUp()
        self.pub = self.tree.load("mac_publish")
        self.pub.WORKER = stack_process.FrontendWorker(self.pub.WORKER.vite_bin, free_port())
        self.script = self.pub.stack_script
        self.backend = self.fake_backend(self.script.BACKEND)
        self.services = self.fake_services(self.script.SERVICES, 2)
        self.script.SERVICES = self.services
        self.pub.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)

    def restart(self, **patches):
        """With the Worker, the Pi worker and the start faked; returns (start_stack, stop_worker)."""
        with patch.object(self.pub, "stop_worker") as stop_worker, \
                patch.object(self.pub.subprocess, "run", side_effect=self.only_the_identity_checks), \
                patch.object(self.pub, "start_stack") as start, \
                patch.object(self.pub, "DJANGO_STOP_SECONDS", 2), \
                contextlib.redirect_stdout(io.StringIO()):
            self.start_stack, self.stop_worker = start, stop_worker
            self.pub.restart_django_and_worker()

    def only_the_identity_checks(self, argv, *args, **kwargs):
        if argv[0] in ("/usr/sbin/lsof", "/bin/ps"):  # subprocess is one module for every script
            return REAL_RUN(argv, *args, **kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def test_a_service_that_does_not_exit_fails_the_restart_even_if_connecting_fails(self):
        proc = self.spawn_service(self.services[0])
        self.script.save_pids({"django": {self.services[0][0]: self.record(self.services[0], proc.pid)}})
        with patch.object(self.pub.os, "kill"), \
                patch.object(self.pub, "is_port_listening", return_value=False), \
                patch.object(stack_process, "is_port_listening", return_value=False), \
                self.assertRaisesRegex(RuntimeError, f"{self.services[0][1]}.*未释放"):
            self.restart()
        self.start_stack.assert_not_called()

    def test_every_old_service_is_gone_before_the_start(self):
        procs = [self.spawn_service(s) for s in self.services]
        self.script.save_pids({"django": {s[0]: self.record(s, p.pid) for s, p in zip(self.services, procs)}})
        self.restart()
        self.assertEqual([proc.wait(5) for proc in procs], [-signal.SIGTERM] * 2)
        self.start_stack.assert_called_once()

    def test_one_unidentified_service_at_the_stop_means_none_is_signalled(self):
        other = self.fake_backend(self.tree.root / "other-checkout")
        procs = [self.spawn_service(self.services[0]), self.spawn_service(self.services[1], cwd=other)]
        self.script.save_pids({"django": {s[0]: self.record(s, p.pid) for s, p in zip(self.services, procs)}})
        with patch.object(self.script, "repair_django_records"), \
                self.assertRaisesRegex(RuntimeError, "身份不明"):  # as if it changed after that check
            self.restart()
        self.assertEqual([proc.poll() for proc in procs], [None, None])
        self.start_stack.assert_not_called()

    def restart_full(self):
        """mac_control restart-full itself, on the fake services."""
        control = self.tree.load("mac_control")
        control.stack = self.pub
        with patch.object(control, "__file__", str(self.tree.app / "tools/mac/stack/mac_control.py")), \
                patch.object(sys, "argv", ["mac_control.py", "restart-full"]), \
                patch.object(self.pub, "check_helper_idle", return_value=(True, "idle")):
            with patch.object(self.pub, "stop_worker") as stop_worker, \
                    patch.object(self.pub.subprocess, "run", side_effect=self.only_the_identity_checks) as run, \
                    patch.object(self.pub, "start_stack") as start, \
                    patch.object(self.pub, "DJANGO_STOP_SECONDS", 2), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.start_stack, self.stop_worker, self.run, self.output = start, stop_worker, run, out
                control.main()

    def test_restart_full_stops_nothing_when_a_service_cannot_be_identified(self):
        other = self.fake_backend(self.tree.root / "other-checkout")
        procs = [self.spawn_service(self.services[0]), self.spawn_service(self.services[1], cwd=other)]
        self.script.save_pids({"django": {s[0]: self.record(s, self.dead_pid()) for s in self.services}})
        with self.assertRaisesRegex(RuntimeError, "sales.writer.*身份不明"):
            self.restart_full()
        self.stop_worker.assert_not_called()
        self.start_stack.assert_not_called()
        self.assertNotIn("ai-stop-worker", str(self.run.call_args_list))
        self.assertEqual([proc.poll() for proc in procs], [None, None])

    def test_restart_full_corrects_stale_records_and_then_stops_those_processes(self):
        procs = [self.spawn_service(s) for s in self.services]
        self.script.save_pids({"django": {s[0]: self.record(s, self.dead_pid()) for s in self.services}})
        self.restart_full()
        self.assertEqual(self.output.getvalue().count("已改正"), 2)
        self.stop_worker.assert_called_once()
        self.assertEqual([proc.wait(5) for proc in procs], [-signal.SIGTERM] * 2)
        self.start_stack.assert_called_once()


# ---------------------------------------------------------------- supervisor

class SupervisorTests(TreeCase):
    def setUp(self):
        super().setUp()
        self.sup = self.tree.load("mac_daemon_supervisor")

    def test_paths_come_from_the_layout(self):
        self.assertEqual(self.sup.VERIFY_STACK_SCRIPT, self.tree.app / "tools/mac/stack/mac_verify_stack.py")
        self.assertEqual(self.sup.DINGTALK_SERVICE_SCRIPT, self.tree.app / "tools/mac/stack/mac_dingtalk_service.py")
        self.assertEqual(self.sup.DESKTOP_LOCK, self.tree.app / ".runtime/mac-pg-runtime/desktop-launch.lock")
        self.assertEqual(self.sup.SUPERVISOR_LOG, self.tree.app / ".runtime/mac-pg-runtime/logs/daemon-supervisor.log")

    def test_pause_lock(self):
        self.assertFalse(self.sup.is_paused())
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self.sup.PAUSE_FILE.write_text("now\n", encoding="utf-8")
        self.assertTrue(self.sup.is_paused())
        old = time.time() - self.sup.PAUSE_MAX_STALE_SECONDS - 5
        os.utime(self.sup.PAUSE_FILE, (old, old))
        self.assertFalse(self.sup.is_paused())
        self.assertFalse(self.sup.PAUSE_FILE.exists())

    def test_recovery_yields_to_a_publish_that_is_waiting_for_the_lock(self):
        self.sup.PAUSE_FILE.write_text("now\n", encoding="utf-8")
        with patch.object(self.sup, "core_stack_healthy", return_value=(False, "x")), \
                patch.object(self.sup.subprocess, "run") as run:
            self.assertFalse(self.sup.ensure_core_stack())
            run.assert_not_called()
            self.sup.PAUSE_FILE.unlink()
            run.side_effect = lambda *a, **k: (self.assertIsNone(stack_process.acquire_lock(self.sup.DESKTOP_LOCK, 0)),
                                               subprocess.CompletedProcess([], 0))[1]
            self.assertTrue(self.sup.ensure_core_stack())
        run.assert_called_once()

    def test_loop_starts_nothing_else_once_a_publish_began(self):
        with patch.object(self.sup, "is_paused", side_effect=[False, True, KeyboardInterrupt]), \
                patch.object(self.sup, "ensure_core_stack", return_value=True), \
                patch.object(self.sup, "ensure_autoimport_helper") as helper, \
                patch.object(self.sup, "ensure_dingtalk_services") as dingtalk:
            self.sup.main()
        helper.assert_not_called()
        dingtalk.assert_not_called()

    def test_helper_start_passes_resolved_roots(self):
        self.sup.AUTOIMPORT_HELPER_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        self.sup.AUTOIMPORT_HELPER_SCRIPT.write_text("", encoding="utf-8")
        with patch.object(self.sup, "is_port_listening", return_value=False), \
                patch.object(self.sup.subprocess, "run",
                             return_value=subprocess.CompletedProcess([], 1)) as run:
            self.assertFalse(self.sup.ensure_autoimport_helper())
        self.assertEqual(run.call_args.kwargs["env"]["TERUISI_MAC_SUPPORT_DIR"], str(self.tree.support))
        self.assertEqual(run.call_args.kwargs["cwd"], str(self.tree.host))

    def test_ai_ensure_delegates_to_the_stack_script(self):
        with patch.object(self.sup.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.assertTrue(self.sup.ensure_ai_runtime(None))
        self.assertEqual(run.call_args.args[0], [str(self.sup.VENV_PYTHON), str(self.sup.VERIFY_STACK_SCRIPT), "ai-ensure"])

    def test_main_refuses_a_checkout_without_the_mac_venv(self):
        shutil.rmtree(self.tree.app / ".runtime")
        with patch.object(self.sup, "log_event") as log, self.assertRaises(SystemExit):
            self.sup.main()
        log.assert_not_called()

    def _prepare_helper_script(self):
        self.sup.AUTOIMPORT_HELPER_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        self.sup.AUTOIMPORT_HELPER_SCRIPT.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")

    def test_helper_busy_with_ok_true_is_never_restarted(self):
        self._prepare_helper_script()

        class FakeResp:
            status = 200

            def read(self):
                return json.dumps({"ok": True, "busy": True, "running": True}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        self.sup._helper_health_failures = 1
        with patch.object(self.sup, "is_port_listening", return_value=True), \
                patch.object(self.sup.OPENER, "open", return_value=FakeResp()), \
                patch.object(self.sup.subprocess, "run") as run:
            self.assertTrue(self.sup.ensure_autoimport_helper())
        run.assert_not_called()
        self.assertEqual(self.sup._helper_health_failures, 0)

    def test_helper_wedged_three_consecutive_failures_triggers_stop_and_restart(self):
        self._prepare_helper_script()
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        (self.sup.RUNTIME_DIR / "autoimport-helper.pid").write_text("43210\n", encoding="utf-8")
        self.assertEqual(self.sup.HELPER_HEALTH_FAIL_THRESHOLD, 3)
        events = []

        def fake_run(cmd, *args, **kwargs):
            action = cmd[-1]
            events.append(("run", action))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                patch.object(self.sup, "is_port_listening", side_effect=[True, True, True, False, True]), \
                patch.object(self.sup, "_probe_helper_health", side_effect=[False, False, False, True]), \
                patch.object(self.sup.stack_process, "port_released", return_value=True), \
                patch.object(self.sup.subprocess, "run", side_effect=fake_run):
            # 1st & 2nd failures -> degraded only, no restart yet
            self.assertFalse(self.sup.ensure_autoimport_helper())
            self.assertEqual(self.sup._helper_health_failures, 1)
            self.assertFalse(self.sup.ensure_autoimport_helper())
            self.assertEqual(self.sup._helper_health_failures, 2)
            self.assertFalse(any(e[0] == "run" for e in events))
            # 3rd consecutive failure -> stop + start + recovered
            self.assertTrue(self.sup.ensure_autoimport_helper())
        self.assertEqual(self.sup._helper_health_failures, 0)
        self.assertEqual([e[1] for e in events if e[0] == "run"], ["stop", "start"])
        self.assertTrue(any(e[0] == "autoimport_helper_wedged_restarted" and e[1].get("ok") is True for e in events))

    def test_helper_wedged_stranger_stop_refused_fails_closed_without_sigkill(self):
        self._prepare_helper_script()
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        (self.sup.RUNTIME_DIR / "autoimport-helper.pid").write_text("54321\n", encoding="utf-8")
        self.sup._helper_health_failures = 2
        events = []
        with patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                patch.object(self.sup, "is_port_listening", return_value=True), \
                patch.object(self.sup, "_probe_helper_health", return_value=False), \
                patch.object(self.sup.subprocess, "run", return_value=subprocess.CompletedProcess([], 2)) as run, \
                patch.object(self.sup.os, "kill") as kill:
            self.assertFalse(self.sup.ensure_autoimport_helper())
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][-1], "stop")
        kill.assert_not_called()
        self.assertTrue(any(e[0] == "autoimport_helper_restart_refused" for e in events))

    def test_helper_wedged_sigkill_requires_four_fold_identity_and_refuses_wrong_cwd_or_listener(self):
        self._prepare_helper_script()
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        (self.sup.RUNTIME_DIR / "autoimport-helper.pid").write_text("60001\n", encoding="utf-8")
        expected_cmd = f"{self.sup.LAYOUT.node_bin_dir / 'node'} --import tsx {self.sup.HELPER_COMMAND_MARKER}"
        expected_cwd = f"p60001\nn{self.sup.REPO.resolve()}\n".encode("utf-8")

        def run_helper_and_lsof(cwd_stdout: bytes):
            def fake_run(cmd, *args, **kwargs):
                if cmd[0] == "/usr/sbin/lsof":
                    return subprocess.CompletedProcess(cmd, 0, stdout=cwd_stdout, stderr=b"")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return fake_run

        # Case A: all 4 identity checks pass -> SIGKILL allowed and restart succeeds
        self.sup._helper_health_failures = 2
        self.sup._helper_restart_window.reset()
        kills = []
        wait_answers = iter([False, True])
        with patch.object(self.sup, "is_port_listening", side_effect=[True, True]), \
                patch.object(self.sup, "_probe_helper_health", side_effect=[False, True]), \
                patch.object(self.sup.stack_process, "wait_until", side_effect=lambda *a, **k: next(wait_answers)), \
                patch.object(self.sup, "_pid_alive", return_value=True), \
                patch.object(self.sup.stack_process, "confirmed_listeners", return_value=[60001]), \
                patch.object(self.sup.stack_process, "command_line", return_value=expected_cmd), \
                patch.object(self.sup.os, "kill", side_effect=lambda p, s: kills.append((p, s))), \
                patch.object(self.sup.subprocess, "run", side_effect=run_helper_and_lsof(expected_cwd)) as run:
            self.assertTrue(self.sup.ensure_autoimport_helper())
        self.assertEqual(kills, [(60001, signal.SIGKILL)])
        helper_actions = [c.args[0][-1] for c in run.call_args_list if c.args[0][0] == "/bin/bash"]
        self.assertEqual(helper_actions, ["stop", "start"])

        # Case B: different cwd (other worktree/checkout) -> refuses SIGKILL and NEVER calls start
        self.sup._helper_health_failures = 2
        self.sup._helper_restart_window.reset()
        kills.clear()
        events = []
        wrong_cwd = f"p60001\nn{self.tree.root / 'other-worktree'}\n".encode("utf-8")
        with patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                patch.object(self.sup, "is_port_listening", return_value=True), \
                patch.object(self.sup, "_probe_helper_health", return_value=False), \
                patch.object(self.sup.stack_process, "wait_until", return_value=False), \
                patch.object(self.sup, "_pid_alive", return_value=True), \
                patch.object(self.sup.stack_process, "confirmed_listeners", return_value=[60001]), \
                patch.object(self.sup.stack_process, "command_line", return_value=expected_cmd), \
                patch.object(self.sup.os, "kill", side_effect=lambda p, s: kills.append((p, s))), \
                patch.object(self.sup.subprocess, "run", side_effect=run_helper_and_lsof(wrong_cwd)) as run:
            self.assertFalse(self.sup.ensure_autoimport_helper())
        self.assertEqual(kills, [])
        helper_actions = [c.args[0][-1] for c in run.call_args_list if c.args[0][0] == "/bin/bash"]
        self.assertEqual(helper_actions, ["stop"])
        self.assertTrue(any(e[0] == "autoimport_helper_sigkill_refused" for e in events))

        # Case C: PID is NOT listening on 5791 (reused PID) -> refuses SIGKILL and NEVER calls start
        self.sup._helper_health_failures = 2
        self.sup._helper_restart_window.reset()
        kills.clear()
        events.clear()
        with patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                patch.object(self.sup, "is_port_listening", return_value=True), \
                patch.object(self.sup, "_probe_helper_health", return_value=False), \
                patch.object(self.sup.stack_process, "wait_until", return_value=False), \
                patch.object(self.sup, "_pid_alive", return_value=True), \
                patch.object(self.sup.stack_process, "confirmed_listeners", return_value=[99999]), \
                patch.object(self.sup.stack_process, "command_line", return_value=expected_cmd), \
                patch.object(self.sup.os, "kill", side_effect=lambda p, s: kills.append((p, s))), \
                patch.object(self.sup.subprocess, "run", side_effect=run_helper_and_lsof(expected_cwd)) as run:
            self.assertFalse(self.sup.ensure_autoimport_helper())
        self.assertEqual(kills, [])
        helper_actions = [c.args[0][-1] for c in run.call_args_list if c.args[0][0] == "/bin/bash"]
        self.assertEqual(helper_actions, ["stop"])
        self.assertTrue(any(e[0] == "autoimport_helper_sigkill_refused" for e in events))

    def test_helper_yields_when_desktop_lock_busy_and_healthy_probe_needs_no_lock(self):
        self._prepare_helper_script()
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        events = []
        with self.sup.DESKTOP_LOCK.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Healthy probe does not need DESKTOP_LOCK
            with patch.object(self.sup, "is_port_listening", return_value=True), \
                    patch.object(self.sup, "_probe_helper_health", return_value=True):
                self.assertTrue(self.sup.ensure_autoimport_helper())
            # Start yields cleanly when DESKTOP_LOCK is held (e.g. publish in progress)
            with patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                    patch.object(self.sup, "is_port_listening", return_value=False), \
                    patch.object(self.sup.subprocess, "run") as run:
                self.assertFalse(self.sup.ensure_autoimport_helper())
            run.assert_not_called()
            self.assertTrue(any(e[0] == "autoimport_helper_yielded" and e[1].get("reason") == "desktop_lock_busy" for e in events))

    def test_helper_yields_when_paused_or_automation_drain_present(self):
        self._prepare_helper_script()
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        # Case 1: pause file exists
        self.sup.PAUSE_FILE.write_text("pause\n", encoding="utf-8")
        with patch.object(self.sup, "is_port_listening", return_value=False), \
                patch.object(self.sup.subprocess, "run") as run:
            self.assertFalse(self.sup.ensure_autoimport_helper())
        run.assert_not_called()
        self.sup.PAUSE_FILE.unlink()

        # Case 2: automation-drain.json exists
        drain = self.sup.RUNTIME_DIR / "run/automation-drain.json"
        drain.parent.mkdir(parents=True, exist_ok=True)
        drain.write_text('{"draining": true}\n', encoding="utf-8")
        with patch.object(self.sup, "is_port_listening", return_value=False), \
                patch.object(self.sup.subprocess, "run") as run:
            self.assertFalse(self.sup.ensure_autoimport_helper())
        run.assert_not_called()

    def test_helper_sliding_window_throttles_crash_loop_after_three_attempts(self):
        self._prepare_helper_script()
        clock = [1000.0]
        events = []
        listening = [False]

        def fake_start(cmd, *args, **kwargs):
            listening[0] = True
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(self.sup.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                patch.object(self.sup, "is_port_listening", side_effect=lambda port: listening[0]), \
                patch.object(self.sup, "_probe_helper_health", return_value=True), \
                patch.object(self.sup.subprocess, "run", side_effect=fake_start) as run:
            for _ in range(3):
                listening[0] = False
                self.assertTrue(self.sup.ensure_autoimport_helper())
                clock[0] += 30.0
            # 4th attempt within 900s must be throttled even though previous 3 succeeded
            listening[0] = False
            self.assertFalse(self.sup.ensure_autoimport_helper())
            self.assertEqual(run.call_count, 3)
            self.assertTrue(any(e[0] == "autoimport_helper_restart_throttled" for e in events))
            # After 900s window expires, restarts are permitted again
            clock[0] += 905.0
            listening[0] = False
            self.assertTrue(self.sup.ensure_autoimport_helper())
            self.assertEqual(run.call_count, 4)

    def test_host_bridges_respect_script_enablement_pause_and_independent_fault_domains(self):
        # Neither script exists -> zero probes, zero bridges-ensure calls
        with patch.object(self.sup, "_probe_bridge_health") as probe, \
                patch.object(self.sup.subprocess, "run") as run:
            res = self.sup.ensure_host_bridges()
        probe.assert_not_called()
        run.assert_not_called()
        self.assertEqual(res, {"dws": False, "aiBrowser": False, "workTrace": False})

        # Create 5792 & 5793 bridge scripts
        self.sup.DWS_BRIDGE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        self.sup.DWS_BRIDGE_SCRIPT.write_text("# dws\n", encoding="utf-8")
        self.sup.AI_BROWSER_SCRIPT.write_text("// browser\n", encoding="utf-8")

        # Paused -> yields immediately
        self.sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        self.sup.PAUSE_FILE.write_text("paused\n", encoding="utf-8")
        with patch.object(self.sup.subprocess, "run") as run:
            self.assertEqual(self.sup.ensure_host_bridges(), {})
        run.assert_not_called()
        self.sup.PAUSE_FILE.unlink()

        # Crash loop on 5793 (ai-browser) exhausts its own window, while 5792 (dws) heals independently!
        clock = [2000.0]
        events = []
        state = {self.sup.DWS_BRIDGE_PORT: True, self.sup.AI_BROWSER_PORT: False}

        def fake_bridge_run(cmd, *args, **kwargs):
            if "--only" in cmd and cmd[cmd.index("--only") + 1] == "dws":
                state[self.sup.DWS_BRIDGE_PORT] = True
                return subprocess.CompletedProcess(cmd, 0)
            if "--only" in cmd and cmd[cmd.index("--only") + 1] == "ai-browser":
                # 5793 briefly comes up then dies again on next cycle
                state[self.sup.AI_BROWSER_PORT] = True
                return subprocess.CompletedProcess(cmd, 0)
            return subprocess.CompletedProcess(cmd, 1)

        with patch.object(self.sup.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.sup, "log_event", side_effect=lambda ev, **kw: events.append((ev, kw))), \
                patch.object(self.sup, "_probe_bridge_health", side_effect=lambda port: state.get(port, False)), \
                patch.object(self.sup.subprocess, "run", side_effect=fake_bridge_run) as run:
            for _ in range(3):
                state[self.sup.AI_BROWSER_PORT] = False
                out = self.sup.ensure_host_bridges()
                self.assertEqual(out, {"dws": True, "aiBrowser": True, "workTrace": False})
                clock[0] += 20.0
            # Now 5793 is throttled AND 5792 goes down -> 5792 MUST still heal via --only dws!
            state[self.sup.AI_BROWSER_PORT] = False
            state[self.sup.DWS_BRIDGE_PORT] = False
            out4 = self.sup.ensure_host_bridges()
            self.assertEqual(out4, {"dws": True, "aiBrowser": False, "workTrace": False})
        cmds = [c.args[0] for c in run.call_args_list]
        self.assertEqual(len(cmds), 4)
        self.assertEqual(cmds[3][-3:], ["bridges-ensure", "--only", "dws"])
        self.assertTrue(any(
            e[0] == "host_bridges_heal_throttled" and e[1].get("target") == "ai_browser_5793"
            for e in events
        ))

    def test_main_loop_runs_host_bridges_check_every_cycle_when_stack_ready(self):
        with patch.object(self.sup, "is_paused", side_effect=[False, False, False, KeyboardInterrupt]), \
                patch.object(self.sup, "ensure_core_stack", return_value=True), \
                patch.object(self.sup, "ensure_autoimport_helper", return_value=True), \
                patch.object(self.sup, "ensure_host_bridges") as bridges, \
                patch.object(self.sup, "ensure_dingtalk_services"), \
                patch.object(self.sup, "ensure_ai_runtime", return_value=True), \
                patch.object(self.sup, "ensure_staff_entry", return_value=True), \
                patch.object(self.sup.ScheduledTriggerRunner, "maybe_fire"), \
                patch.object(self.sup.time, "sleep"):
            self.sup.main()
        bridges.assert_called_once()

    def test_listen_audit_verifies_loopback_ports_including_5791_to_5794(self):
        ports = [3000, 5791, 5792, 5793, 5794, 55432, *self.sup.DJANGO_PORTS]
        lsof_ok = "".join(f"p{1000 + i}\ncsvc{i}\nn127.0.0.1:{p}\n" for i, p in enumerate(ports))
        report_ok = listen_audit.audit_lsof_output(lsof_ok)
        self.assertTrue(report_ok.ok)
        self.assertEqual(report_ok.checked_sockets, len(ports))
        lsof_bad = lsof_ok + "p9999\ncbridge\nn0.0.0.0:5792\n"
        report_bad = listen_audit.audit_lsof_output(lsof_bad)
        self.assertFalse(report_bad.ok)
        self.assertEqual([v.port for v in report_bad.violations], [5792])


# ---------------------------------------------------------------- dingtalk, backup, onboarding, helper

class DingtalkTests(TreeCase):
    def setUp(self):
        super().setUp()
        self.dt = self.tree.load("mac_dingtalk_service")
        (self.tree.app / ".dev.vars").write_text("TERUISI_DJANGO_INTERNAL_SECRET=i\nAI_SECRET_ENCRYPTION_KEY=k\n",
                                                 encoding="utf-8")
        (self.tree.pg_root / "django_secret_key.secret").write_text("d\n", encoding="utf-8")
        (self.tree.pg_root / "service_roles.secret.json").write_text(
            json.dumps({"teruisi_ai_writer": "a", "teruisi_workflow_writer": "w"}), encoding="utf-8")

    def test_paths_come_from_the_layout(self):
        self.assertEqual(self.dt.CONFIG_SOURCE,
                         self.tree.host / "运营系统迁移到Mac/03-本机运行配置(不含密钥)/dingtalk-ask.json")
        self.assertEqual(self.dt.BOT_CREDENTIALS_PATH, self.tree.pg_root / "dingtalk-bot.mac.json")
        self.assertEqual(self.dt.SCREENSHOT_PROFILE_DIR, self.tree.support / "screenshot-chrome-profile")

    def test_role_environments(self):
        with patch.object(self.dt, "load_authority", side_effect=lambda table: (table + "-e", table + "-c")):
            ai = self.dt.build_django_env("ai_writer")
            wf = self.dt.build_django_env("workflow_writer")
            with self.assertRaises(ValueError):
                self.dt.build_django_env("sales_writer")
        self.assertIn("teruisi_ai_writer:a@", ai["TERUISI_DJANGO_DATABASE_URL"])
        self.assertIn("application_name=teruisi_mac_dingtalk_ai_writer", ai["TERUISI_DJANGO_DATABASE_URL"])
        self.assertEqual(ai["TERUISI_DJANGO_AI_AUTHORITY_EPOCH"], "ai_write_authority-e")
        self.assertEqual(ai["AI_SECRET_ENCRYPTION_KEY"], "k")
        self.assertEqual(ai["DJANGO_SECRET_KEY"], "d")
        self.assertEqual(wf["TERUISI_DJANGO_WORKFLOW_OPERATIONS_CUTOVER_ID"], "workflow_operations_write_authority-c")
        self.assertNotIn("AI_SECRET_ENCRYPTION_KEY", wf)
        self.assertTrue(ai["PATH"].startswith(f"{self.tree.home / '.local/bin'}:{self.tree.support / 'tools/bin'}:"))


class BackupTests(TreeCase):
    def test_paths_come_from_the_layout(self):
        bk = self.tree.load("mac_postgres_backup")
        self.assertEqual(bk.PG_DATA, self.tree.pg_root / "pgdata")
        self.assertEqual(bk.PG_ADMIN_SECRET, self.tree.pg_root / "pg_admin.secret")
        self.assertEqual(bk.EVIDENCE_TOOL, self.tree.app / "tools/postgres-consistent-backup.py")
        self.assertEqual(bk.ARCHIVE_ROOT, self.tree.home / "运营管理系统业务数据")
        self.assertEqual(bk.STATE_DIR, self.tree.support / "backup-state")


class OnboardTests(TreeCase):
    def test_vault_binary_resolution_matches_the_jackyun_client(self):
        with patch.dict(os.environ, {"TERUISI_WORKFLOW_VAULT_BIN": ""}):
            ob = self.tree.load("mac_onboard_stores")
        self.assertEqual(ob.VAULT_BIN, self.tree.home / "Documents/Codex/工作流账户密码/bin/workflow-vault")
        self.assertEqual(ob.RULES_PATH, self.tree.app / "backend/workflow/autoimport_rules.json")
        with patch.dict(os.environ, {"TERUISI_WORKFLOW_VAULT_BIN": "/opt/vault"}):
            ob = self.tree.load("mac_onboard_stores")
        self.assertEqual(ob.VAULT_BIN, Path("/opt/vault"))


class HelperScriptTests(TreeCase):
    def install(self):
        target = self.tree.app / "tools/mac/stack/mac_autoimport_helper.sh"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / "mac_autoimport_helper.sh", target)
        return target

    def run_helper(self, script, *args, env=None):
        base = {"PATH": "/usr/bin:/bin", "HOME": str(self.tree.home)}
        return REAL_RUN(["/bin/bash", str(script), *args], capture_output=True, text=True, env={**base, **(env or {})},
                        timeout=20)

    def test_derives_the_running_copy_from_its_own_location(self):
        # An unknown action touches no service: it only prepares the derived dirs and prints usage.
        result = self.run_helper(self.install(), "no-such-action")
        self.assertEqual(result.returncode, 1)
        self.assertTrue((self.tree.app / ".runtime/mac-pg-runtime/logs").is_dir())
        self.assertTrue((self.tree.home / "Library/Application Support/TeruisiMac/localappdata-placeholder").is_dir())

    def test_env_overrides_reach_the_shell_script(self):
        result = self.run_helper(self.install(), "no-such-action",
                                 env={"TERUISI_MAC_SUPPORT_DIR": str(self.tree.support)})
        self.assertEqual(result.returncode, 1)
        self.assertTrue((self.tree.support / "localappdata-placeholder").is_dir())

    def test_refuses_a_checkout_without_the_mac_venv(self):
        script = self.install()
        shutil.rmtree(self.tree.app / ".runtime")
        result = self.run_helper(script, "status")
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.tree.app / ".runtime").exists())


if __name__ == "__main__":
    unittest.main()
