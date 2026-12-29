"""Offline tests for Step 5-2C: recovery script and listener address audit.

Never touches live .dev.vars, live ports, or running services.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
RECOVER_COMMAND = REPO / "tools/mac/恢复本机访问.command"
sys.path.insert(0, str(HERE))

import listen_audit  # noqa: E402
import recover_local_access  # noqa: E402
import stack_layout  # noqa: E402


class ListenAuditTests(unittest.TestCase):
    def test_clean_loopback_sockets_pass_for_all_protected_ports(self):
        lines = []
        pid = 1000
        for port in (3000, 3100, 5791, 5792, 5793, 5794, 8001, 8051, 8102, 8111, 8112, 55432, 9229):
            pid += 1
            host = "127.0.0.1" if port % 2 else "[::1]"
            lines.extend([f"p{pid}", f"csvc-{port}", f"n{host}:{port}"])
        # Unrelated non-protected ports should be ignored.
        lines.extend(["p9999", "cmDNSResponder", "n*:5353", "p9998", "csshd", "n0.0.0.0:22"])

        report = listen_audit.audit_lsof_output("\n".join(lines) + "\n")
        self.assertTrue(report.ok, report.format_lines())
        self.assertEqual(report.checked_sockets, 15)
        self.assertEqual(report.violations, ())
        self.assertIn("ok", report.format_lines()[0])

    def test_detects_wildcard_and_lan_binds_on_internal_ports(self):
        sample = "\n".join([
            "p2001", "cnode", "n0.0.0.0:3000",
            "p2002", "cnode", "n*:3100",
            "p2003", "cnode", "n[::]:5791",
            "p2004", "cpython", "n192.168.1.20:8001",
            "p2005", "cpostgres", "n0.0.0.0:55432",
            "p2006", "cnode", "n*:9229",
            "p2007", "cpython", "n10.0.0.5:8102",
        ]) + "\n"

        report = listen_audit.audit_lsof_output(sample)
        self.assertFalse(report.ok)
        got = {(v.port, v.host, v.pid, v.command) for v in report.violations}
        self.assertEqual(got, {
            (3000, "0.0.0.0", 2001, "node"),
            (3100, "*", 2002, "node"),
            (5791, "::", 2003, "node"),
            (8001, "192.168.1.20", 2004, "python"),
            (55432, "0.0.0.0", 2005, "postgres"),
            (9229, "*", 2006, "node"),
            (8102, "10.0.0.5", 2007, "python"),
        })
        text = "\n".join(report.format_lines())
        self.assertIn("WARNING", text)
        self.assertIn("端口 3000 非法绑定地址 0.0.0.0", text)
        self.assertIn("端口 9229 非法绑定地址 *", text)

    def test_gateway_port_8443_rules(self):
        # Disabled and wildcard bind on 8443 -> still flagged.
        report_disabled_wildcard = listen_audit.audit_lsof_output("p3001\nccaddy\nn0.0.0.0:8443\n")
        self.assertFalse(report_disabled_wildcard.ok)
        self.assertEqual(report_disabled_wildcard.violations[0].port, 8443)
        self.assertEqual(report_disabled_wildcard.violations[0].host, "0.0.0.0")

        # Enabled and bound to configured LAN IP -> ok.
        report_ok = listen_audit.audit_lsof_output(
            "p3002\nccaddy\nn192.168.1.50:8443\n",
            gateway_enabled=True,
            allowed_gateway_ips=("192.168.1.50",),
        )
        self.assertTrue(report_ok.ok, report_ok.format_lines())

        # Enabled and bound to 0.0.0.0 or * -> flagged.
        for bad_addr, expected_host in (("0.0.0.0", "0.0.0.0"), ("*", "*"), ("[::]", "::"), ("192.168.1.99", "192.168.1.99")):
            report_bad = listen_audit.audit_lsof_output(
                f"p3003\nccaddy\nn{bad_addr}:8443\n",
                gateway_enabled=True,
                allowed_gateway_ips=("192.168.1.50",),
            )
            self.assertFalse(report_bad.ok, bad_addr)
            self.assertEqual(report_bad.violations[0].port, 8443)
            self.assertEqual(report_bad.violations[0].host, expected_host)

        # Enabled with missing or wildcard allowed IP configuration -> flagged.
        report_empty = listen_audit.audit_lsof_output("", gateway_enabled=True, allowed_gateway_ips=())
        self.assertFalse(report_empty.ok)
        self.assertEqual(report_empty.violations[0].rule, "gateway_config")

        report_wildcard_cfg = listen_audit.audit_lsof_output("", gateway_enabled=True, allowed_gateway_ips=("0.0.0.0", "*"))
        self.assertFalse(report_wildcard_cfg.ok)
        self.assertEqual(len(report_wildcard_cfg.violations), 2)

    def test_ipv6_canonicalization_and_unspecified_wildcards(self):
        # Wildcard IPv6 variants must be detected on both internal and gateway ports.
        wildcard_sample = "\n".join([
            "p4001", "cnode", "n[::0]:3000",
            "p4002", "cnode", "n[0:0:0:0:0:0:0:0]:3100",
            "p4003", "ccaddy", "n[::ffff:0:0]:8443",
            "p4004", "ccaddy", "n[::0]:8443",
        ]) + "\n"
        report = listen_audit.audit_lsof_output(
            wildcard_sample,
            gateway_enabled=True,
            allowed_gateway_ips=("fd00::1",),
        )
        self.assertFalse(report.ok)
        self.assertEqual(len(report.violations), 4)
        for v in report.violations:
            self.assertIn("严禁", v.reason)
        self.assertEqual(
            {(v.port, v.host) for v in report.violations},
            {
                (3000, "::"),
                (3100, "::"),
                (8443, "::ffff:0.0.0.0"),
                (8443, "::"),
            },
        )

        # Uncompressed IPv6 address must match its canonical allowed gateway IP without false positive.
        equiv_report = listen_audit.audit_lsof_output(
            "p4005\nccaddy\nn[fd00:0000::1]:8443\n",
            gateway_enabled=True,
            allowed_gateway_ips=("fd00::1",),
        )
        self.assertTrue(equiv_report.ok, equiv_report.format_lines())

        # Wildcard IPv6 variants in allowed_gateway_ips config must be rejected.
        cfg_report = listen_audit.audit_lsof_output(
            "",
            gateway_enabled=True,
            allowed_gateway_ips=("::0", "0:0:0:0:0:0:0:0", "::ffff:0:0"),
        )
        self.assertFalse(cfg_report.ok)
        self.assertEqual(len(cfg_report.violations), 3)
        self.assertTrue(all(v.rule == "gateway_config" for v in cfg_report.violations))

    def test_parses_fpn_without_command_and_propagates_lsof_errors(self):
        report = listen_audit.audit_lsof_output("p41\nf12\nn127.0.0.1:3000\nn*:3000\n")
        self.assertEqual(report.checked_sockets, 2)
        self.assertEqual(len(report.violations), 1)
        self.assertEqual(report.violations[0].port, 3000)
        self.assertEqual(report.violations[0].host, "*")
        self.assertEqual(report.violations[0].pid, 41)
        self.assertIsNone(report.violations[0].command)

        fake_fail = subprocess.CompletedProcess(args=["lsof"], returncode=2, stdout="", stderr="denied")
        with patch.object(listen_audit.subprocess, "run", return_value=fake_fail):
            with self.assertRaises(RuntimeError):
                listen_audit.collect_lsof_output()

        fake_empty = subprocess.CompletedProcess(args=["lsof"], returncode=1, stdout="", stderr="")
        with patch.object(listen_audit.subprocess, "run", return_value=fake_empty):
            self.assertEqual(listen_audit.collect_lsof_output(), "")

    def test_gateway_config_from_env(self):
        self.assertEqual(listen_audit.gateway_config_from_env({}), (False, 8443, ()))
        self.assertEqual(
            listen_audit.gateway_config_from_env({
                "TERUISI_STAFF_GATEWAY_ENABLED": "true",
                "TERUISI_STAFF_GATEWAY_PORT": "9443",
                "TERUISI_STAFF_GATEWAY_BIND_IP": "192.168.1.50, 10.0.0.8",
            }),
            (True, 9443, ("192.168.1.50", "10.0.0.8")),
        )

    def test_status_stack_mounts_listen_audit_without_breaking_existing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            app = root / "app"
            (app / ".runtime/mac-pg-runtime/venv/bin").mkdir(parents=True)
            cfg = root / "mac-stack.json"
            cfg.write_text(json.dumps({"appRoot": str(app), "supportDir": str(root / "support")}), encoding="utf-8")
            with patch.dict(os.environ, {stack_layout.CONFIG_ENV: str(cfg), "HOME": str(root)}):
                sys.modules.pop("mac_verify_stack", None)
                import mac_verify_stack as mvs
                self.addCleanup(lambda: sys.modules.pop("mac_verify_stack", None))
                bad_report = listen_audit.audit_lsof_output("p777\ncnode\nn0.0.0.0:3000\n")
                buf = io.StringIO()
                with patch.object(mvs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                        patch.object(mvs, "probe_django_ready", return_value=(True, "ready")), \
                        patch.object(mvs, "is_port_listening", return_value=True), \
                        patch.object(mvs, "probe_worker_ready", return_value=(True, {})), \
                        patch.object(mvs, "probe_dws_bridge", return_value=(True, {"dwsFound": True})), \
                        patch.object(mvs, "probe_ai_browser", return_value=(True, {})), \
                        patch.object(mvs, "load_ai_runtime", side_effect=RuntimeError("offline")), \
                        patch.object(mvs.listen_audit, "audit_system_listeners", return_value=bad_report), \
                        contextlib.redirect_stdout(buf):
                    mvs.status_stack()
                out = buf.getvalue()
                self.assertIn("PostgreSQL: running", out)
                self.assertIn("Django services ready: 23/23", out)
                self.assertIn("Worker (127.0.0.1:3000): ready", out)
                self.assertIn("Listen audit: WARNING (1 violation(s)", out)
                self.assertIn("端口 3000 非法绑定地址 0.0.0.0", out)


class RecoverLocalAccessTests(unittest.TestCase):
    def _make_layout(self, root: Path, with_venv: bool = True) -> stack_layout.Layout:
        app = root / "app"
        if with_venv:
            py = app / ".runtime/mac-pg-runtime/venv/bin/python"
            py.parent.mkdir(parents=True)
            py.write_text("#!/bin/sh\n", encoding="utf-8")
            py.chmod(0o755)
        else:
            app.mkdir(parents=True)
        return stack_layout.load(environ={}, home=root / "home", app_root=app)

    def test_plan_guard_off_preserves_other_keys_comments_and_eol(self):
        original = (
            "# comment line\r\n"
            "TERUISI_LOCAL_DIRECT_ACCESS=true\r\n"
            "AI_SECRET_ENCRYPTION_KEY=super-secret-value\r\n"
            "TERUISI_PROXY_HEADER_GUARD=enforce\r\n"
            "\r\n"
            "TERUISI_PROXY_HEADER_GUARD=observe\r\n"
        )
        updated, prev_labels, changed = recover_local_access.plan_guard_off(original)
        self.assertTrue(changed)
        self.assertEqual(prev_labels, ["enforce", "observe"])
        self.assertEqual(
            updated,
            "# comment line\r\n"
            "TERUISI_LOCAL_DIRECT_ACCESS=true\r\n"
            "AI_SECRET_ENCRYPTION_KEY=super-secret-value\r\n"
            "TERUISI_PROXY_HEADER_GUARD=off\r\n"
            "\r\n"
            "TERUISI_PROXY_HEADER_GUARD=off\r\n",
        )

        # Already off -> idempotent.
        updated2, prev2, changed2 = recover_local_access.plan_guard_off(updated)
        self.assertFalse(changed2)
        self.assertEqual(prev2, ["off", "off"])
        self.assertEqual(updated2, updated)

        # Missing key without trailing newline -> appends cleanly.
        updated3, prev3, changed3 = recover_local_access.plan_guard_off("FOO=bar")
        self.assertTrue(changed3)
        self.assertEqual(prev3, [])
        self.assertEqual(updated3, "FOO=bar\nTERUISI_PROXY_HEADER_GUARD=off\n")

        # UTF-8 BOM on first line + quoted value with inline comment are handled and BOM is preserved.
        bom_content = '\ufeffTERUISI_PROXY_HEADER_GUARD="enforce" # temporary\nFOO=bar\n'
        updated4, prev4, changed4 = recover_local_access.plan_guard_off(bom_content)
        self.assertTrue(changed4)
        self.assertEqual(prev4, ["enforce"])
        self.assertEqual(updated4, "\ufeffTERUISI_PROXY_HEADER_GUARD=off\nFOO=bar\n")

        quoted_comment = "TERUISI_PROXY_HEADER_GUARD='observe' # note\n"
        updated5, prev5, changed5 = recover_local_access.plan_guard_off(quoted_comment)
        self.assertTrue(changed5)
        self.assertEqual(prev5, ["observe"])
        self.assertEqual(updated5, "TERUISI_PROXY_HEADER_GUARD=off\n")

    def test_missing_file_returns_2_even_with_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            missing = root / "does-not-exist.dev.vars"
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = recover_local_access.main(["--env-file", str(missing), "--dry-run", "--yes"])
            self.assertEqual(rc, 2)
            self.assertFalse(missing.exists())
            self.assertIn("未找到配置文件", err_buf.getvalue())

    def test_main_rejects_trailing_symlink_env_file_without_touching_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            target = root / "real.dev.vars"
            target.write_text("TERUISI_PROXY_HEADER_GUARD=enforce\nKEEP=1\n", encoding="utf-8")
            link = root / "link.dev.vars"
            link.symlink_to(target)
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                rc = recover_local_access.main(["--env-file", str(link), "--skip-restart", "--yes"])
            self.assertEqual(rc, 2)
            self.assertIn("符号链接", err_buf.getvalue())
            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "TERUISI_PROXY_HEADER_GUARD=enforce\nKEEP=1\n",
            )

    def test_write_tightens_loose_permissions_to_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env_file = root / "loose.dev.vars"
            env_file.write_text("TERUISI_PROXY_HEADER_GUARD=enforce\n", encoding="utf-8")
            os.chmod(env_file, 0o644)
            rc = recover_local_access.main(["--env-file", str(env_file), "--skip-restart", "--yes"])
            self.assertEqual(rc, 0)
            self.assertEqual(stat.S_IMODE(env_file.lstat().st_mode), 0o600)
            self.assertEqual(env_file.read_text(encoding="utf-8"), "TERUISI_PROXY_HEADER_GUARD=off\n")

    def test_isolated_rehearsal_updates_only_guard_preserves_mode_and_hides_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            layout = self._make_layout(root)
            env_file = root / "isolated.dev.vars"
            secret = "top-secret-hmac-key-do-not-print"
            env_file.write_text(
                f"TERUISI_LOCAL_DIRECT_ACCESS=true\n"
                f"TERUISI_DJANGO_INTERNAL_SECRET={secret}\n"
                f"TERUISI_PROXY_HEADER_GUARD=enforce\n",
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)

            # 1. Dry-run leaves file untouched.
            dry_buf = io.StringIO()
            with contextlib.redirect_stdout(dry_buf):
                rc = recover_local_access.run_recovery(
                    env_file=env_file,
                    dry_run=True,
                    skip_restart=False,
                    restart_cmd=["/usr/bin/false"],
                    assume_yes=True,
                    require_running_copy=False,
                    layout=layout,
                )
            self.assertEqual(rc, 0)
            self.assertIn("TERUISI_PROXY_HEADER_GUARD=enforce", env_file.read_text(encoding="utf-8"))
            self.assertIn("演练完成", dry_buf.getvalue())
            self.assertRegex(dry_buf.getvalue(), r"用时 \d+\.\d{2} 秒")
            self.assertNotIn(secret, dry_buf.getvalue())

            # 2. Actual isolated run updates file and calls mock restart command once.
            marker = root / "restarted.json"
            mock_cmd = [
                sys.executable, "-c",
                "import json, sys; open(sys.argv[1], 'w').write(json.dumps(sys.argv[2:]))",
                str(marker), "restart-called",
            ]
            buf = io.StringIO()
            t0 = time.monotonic()
            with contextlib.redirect_stdout(buf):
                rc = recover_local_access.run_recovery(
                    env_file=env_file,
                    dry_run=False,
                    skip_restart=False,
                    restart_cmd=mock_cmd,
                    assume_yes=True,
                    require_running_copy=False,
                    layout=layout,
                )
            elapsed = time.monotonic() - t0
            self.assertEqual(rc, 0)
            self.assertLess(elapsed, 5.0)
            self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), ["restart-called"])
            after = env_file.read_text(encoding="utf-8")
            self.assertEqual(
                after,
                f"TERUISI_LOCAL_DIRECT_ACCESS=true\n"
                f"TERUISI_DJANGO_INTERNAL_SECRET={secret}\n"
                f"TERUISI_PROXY_HEADER_GUARD=off\n",
            )
            self.assertEqual(stat.S_IMODE(env_file.lstat().st_mode), 0o600)
            self.assertNotIn(secret, buf.getvalue())
            self.assertRegex(buf.getvalue(), r"用时 \d+\.\d{2} 秒")

    def test_command_wrapper_runs_dry_run_and_isolated_rehearsal(self):
        self.assertTrue(os.access(RECOVER_COMMAND, os.X_OK), "恢复本机访问.command must be executable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env_file = root / "rehearsal.dev.vars"
            env_file.write_text("TERUISI_PROXY_HEADER_GUARD=enforce\nKEEP_ME=1\n", encoding="utf-8")

            dry = subprocess.run(
                [str(RECOVER_COMMAND), "--env-file", str(env_file), "--dry-run", "--yes"],
                capture_output=True, text=True, check=False, timeout=15,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("TERUISI_PROXY_HEADER_GUARD=enforce", env_file.read_text(encoding="utf-8"))
            self.assertIn("用时", dry.stdout)

            t0 = time.monotonic()
            real = subprocess.run(
                [str(RECOVER_COMMAND), "--env-file", str(env_file), "--skip-restart", "--yes"],
                capture_output=True, text=True, check=False, timeout=15,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(real.returncode, 0, real.stderr)
            self.assertEqual(
                env_file.read_text(encoding="utf-8"),
                "TERUISI_PROXY_HEADER_GUARD=off\nKEEP_ME=1\n",
            )
            self.assertRegex(real.stdout, r"用时 \d+\.\d{2} 秒")
            self.assertLess(elapsed, 5.0)

            # Invoking via a symlink (e.g., symlinked onto Desktop) must still resolve the real repo root.
            env_file.write_text("TERUISI_PROXY_HEADER_GUARD=observe\nKEEP_ME=1\n", encoding="utf-8")
            desktop_link = root / "恢复本机访问.command"
            desktop_link.symlink_to(RECOVER_COMMAND)
            via_link = subprocess.run(
                [str(desktop_link), "--env-file", str(env_file), "--skip-restart", "--yes"],
                capture_output=True, text=True, check=False, timeout=15,
            )
            self.assertEqual(via_link.returncode, 0, via_link.stderr)
            self.assertEqual(
                env_file.read_text(encoding="utf-8"),
                "TERUISI_PROXY_HEADER_GUARD=off\nKEEP_ME=1\n",
            )

    def test_refuses_real_recovery_on_dev_checkout_without_venv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            layout = self._make_layout(root, with_venv=False)
            with self.assertRaises(SystemExit):
                recover_local_access.run_recovery(
                    env_file=layout.app_root / ".dev.vars",
                    dry_run=False,
                    skip_restart=False,
                    restart_cmd=None,
                    assume_yes=True,
                    require_running_copy=True,
                    layout=layout,
                )

    def test_command_wrapper_syntax_valid(self):
        res = subprocess.run(["/bin/bash", "-n", str(RECOVER_COMMAND)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
