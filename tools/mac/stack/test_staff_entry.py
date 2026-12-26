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


if __name__ == "__main__":
    unittest.main()
