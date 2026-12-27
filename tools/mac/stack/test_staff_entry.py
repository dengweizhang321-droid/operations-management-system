"""Tests for staff-entry bundle secret scanning and optional lifecycle hooks."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scan_staff_bundle  # noqa: E402
import stack_layout  # noqa: E402
import staff_entry_control  # noqa: E402


class ScanStaffBundleTests(unittest.TestCase):
    def test_clean_bundle_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir()
            (root / "assets/app.js").write_text("console.log('ok');", encoding="utf-8")
            self.assertEqual(scan_staff_bundle.scan_directory(root), [])

    def test_detects_forbidden_files_assignments_and_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".dev.vars").write_text("x=1", encoding="utf-8")
            (root / "bundle.js").write_text(
                'const s = { TERUISI_DJANGO_INTERNAL_SECRET: "super-secret-value-123456" };',
                encoding="utf-8",
            )
            (root / "cert.key").write_text("-----BEGIN PRIVATE KEY-----\nabc", encoding="utf-8")
            findings = scan_staff_bundle.scan_directory(
                root, [("MY_TOKEN", "unique-token-value-987654")],
            )
            rules = {f["rule"] for f in findings}
            self.assertIn("forbidden_file:.dev.vars", rules)
            self.assertIn("secret_assignment:TERUISI_DJANGO_INTERNAL_SECRET", rules)
            self.assertIn("forbidden_suffix:.key", rules)

    def test_disabled_by_default_and_never_fails_caller(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            layout = stack_layout.Layout(
                app_root=base / "app",
                pg_root=base / "pg",
                source_repo=base / "src",
                support_dir=base / "support",
                home=base / "home",
            )
            self.assertIsNone(staff_entry_control.enabled_config(layout))
            self.assertEqual(staff_entry_control.ensure_running(layout), (True, "disabled"))
            self.assertEqual(staff_entry_control.update_after_publish(layout, "abcdef123456"), (True, "disabled"))
            # Even when enabled with missing config, returns (False, reason) instead of raising.
            layout.runtime_dir.mkdir(parents=True)
            (layout.runtime_dir / "staff-entry-enabled.json").write_text(
                json.dumps({"enabled": True, "gatewayConfigPath": str(base / "missing.json")}),
                encoding="utf-8",
            )
            ok, reason = staff_entry_control.ensure_running(layout)
            self.assertFalse(ok)
            self.assertEqual(reason, "gateway_config_missing")

    def test_ensure_running_starts_both_entry_and_gateway_and_update_rolls_back_on_scan_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            layout = stack_layout.Layout(
                app_root=base / "app",
                pg_root=base / "pg",
                source_repo=base / "src",
                support_dir=base / "support",
                home=base / "home",
            )
            layout.runtime_dir.mkdir(parents=True)
            cfg_dir = layout.runtime_dir / "config"
            cfg_dir.mkdir(parents=True)
            gw_cfg = cfg_dir / "gw.json"
            gw_cfg.write_text("{}", encoding="utf-8")
            entry_env = cfg_dir / "staff-entry.env"
            entry_env.write_text("TERUISI_ENTRY_MODE=staff\n", encoding="utf-8")
            entry_env.chmod(0o600)
            node_dir = layout.node_bin_dir
            node_dir.mkdir(parents=True)
            (node_dir / "node").write_text("#!/bin/sh\n", encoding="utf-8")
            (layout.runtime_dir / "staff-entry-enabled.json").write_text(
                json.dumps({
                    "enabled": True,
                    "gatewayConfigPath": str(gw_cfg),
                    "entryEnvPath": str(entry_env),
                    "entryPort": 3100,
                    "inspectorPort": 9231,
                    "gatewayPort": 8443,
                }),
                encoding="utf-8",
            )
            old_rel = staff_entry_control._releases_dir(layout) / "oldcommit000"
            old_rel.mkdir(parents=True)
            pointer = staff_entry_control._current_release_file(layout)
            pointer.write_text(json.dumps({"commit": "oldcommit000", "path": str(old_rel)}), encoding="utf-8")

            spawned = []

            class FakeProc:
                def __init__(self, pid):
                    self.pid = pid

            def fake_popen(cmd, **_kwargs):
                spawned.append(cmd)
                return FakeProc(10000 + len(spawned))

            ok, detail = staff_entry_control.ensure_running(layout, popen=fake_popen, command_line_fn=lambda _pid: "")
            self.assertTrue(ok, detail)
            self.assertEqual(len(spawned), 2)
            self.assertIn("--inspector-port", spawned[0])
            self.assertIn("9231", spawned[0])
            self.assertIn("3100", spawned[0])
            self.assertTrue(any("staff_gateway.mjs" in part for part in spawned[1]))

            # update_after_publish rejects leaked secret and keeps previous release pointer untouched
            def bad_export(_src, _commit, dst):
                dst.mkdir(parents=True, exist_ok=True)
                (dst / ".dev.vars").write_text("SECRET=1", encoding="utf-8")

            ok2, detail2 = staff_entry_control.update_after_publish(
                layout, "badcommit1234", export_fn=bad_export, ensure_fn=lambda _l: (True, "ok"),
            )
            self.assertFalse(ok2)
            self.assertTrue(detail2.startswith("bundle_scan_failed:"))
            self.assertEqual(json.loads(pointer.read_text(encoding="utf-8"))["commit"], "oldcommit000")

            # Clean export updates pointer and keeps at most 2 releases
            def good_export(_src, commit, dst):
                dst.mkdir(parents=True, exist_ok=True)
                (dst / "ok.js").write_text(f"// {commit}", encoding="utf-8")

            for sha in ("goodcommit111", "goodcommit222", "goodcommit333"):
                ok3, _ = staff_entry_control.update_after_publish(
                    layout, sha, export_fn=good_export, ensure_fn=lambda _l: (True, "ok"),
                )
                self.assertTrue(ok3)
            self.assertLessEqual(len(list(staff_entry_control._releases_dir(layout).iterdir())), 2)
            self.assertEqual(json.loads(pointer.read_text(encoding="utf-8"))["commit"], "goodcommit333")

    def test_private_env_loader_rejects_insecure_or_symlink_files(self):
        import mac_verify_stack  # noqa: E402
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / "staff-login.env"
            env_file.write_text('TERUISI_DINGTALK_LOGIN_CORP_ID="corp-1"\nOTHER=ignored\n', encoding="utf-8")
            env_file.chmod(0o644)
            self.assertEqual(mac_verify_stack._load_private_env_file(env_file, ("TERUISI_DINGTALK_LOGIN_CORP_ID",)), {})
            env_file.chmod(0o600)
            self.assertEqual(
                mac_verify_stack._load_private_env_file(env_file, ("TERUISI_DINGTALK_LOGIN_CORP_ID",)),
                {"TERUISI_DINGTALK_LOGIN_CORP_ID": "corp-1"},
            )
            link = root / "link.env"
            link.symlink_to(env_file)
            self.assertEqual(mac_verify_stack._load_private_env_file(link, ("TERUISI_DINGTALK_LOGIN_CORP_ID",)), {})


if __name__ == "__main__":
    unittest.main()
