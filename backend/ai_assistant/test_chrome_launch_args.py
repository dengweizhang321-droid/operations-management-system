"""How Chrome is started: a mock keychain only ever goes with a throwaway profile."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management.base import CommandError
from django.test import SimpleTestCase

from workflow import weekly_report_image

from . import dingtalk_format, file_generator, scheduled_page_capture
from .policy import AiError

MOCK_KEYCHAIN = "--use-mock-keychain"
CHART = {"metrics": [{"label": "净销售额", "value": "1 万元"}, {"label": "大毛利率", "value": "20%"}]}


def profile_of(command):
    return next((arg.split("=", 1)[1] for arg in command if arg.startswith("--user-data-dir=")), "")


class ChromeLaunchArgumentTests(SimpleTestCase):
    def assert_throwaway(self, command, existed):
        profile = profile_of(command)
        self.assertTrue(profile, "without its own profile Chrome opens the user's daily one")
        self.assertIn(MOCK_KEYCHAIN, command)
        self.assertEqual(Path(profile).resolve().parents[1], Path(tempfile.gettempdir()).resolve())
        self.assertFalse(Path(profile).exists(), "the profile is thrown away with its folder")
        self.assertTrue(existed, "the folder holding the profile must exist while Chrome runs")

    def launched_by(self, module, call):
        """The command ``call`` would start, and whether its profile's folder was there."""
        seen = []

        def run(command, **_):
            seen.append((list(command), Path(profile_of(command)).parent.is_dir()))
            return SimpleNamespace(returncode=1)

        with patch.object(module, "MAC_CHROME_BIN", "/fake/Google Chrome"), \
                patch.object(module.os.path, "isfile", return_value=True), \
                patch.object(module.os, "access", return_value=True), \
                patch.object(module.subprocess, "run", side_effect=run):
            call()
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_the_dingtalk_card_uses_a_throwaway_profile(self):
        command, existed = self.launched_by(
            dingtalk_format, lambda: dingtalk_format.render_executive_chart_png("快报", CHART))
        self.assert_throwaway(command, existed)

    def test_the_generated_pdf_uses_a_throwaway_profile(self):
        command, existed = self.launched_by(
            file_generator, lambda: file_generator.build_pdf_bytes("报告", "正文"))
        self.assert_throwaway(command, existed)

    def test_the_signed_in_screenshot_profile_never_gets_the_mock_keychain(self):
        started = []

        def popen(command, **_):
            started.append(list(command))
            raise OSError("not started in tests")

        with tempfile.TemporaryDirectory() as profile, tempfile.NamedTemporaryFile() as chrome:
            with patch.dict(os.environ, {"TERUISI_DINGTALK_SCREENSHOT_PROFILE": profile,
                                         "TERUISI_DINGTALK_CHROME": chrome.name}), \
                    patch.object(scheduled_page_capture.subprocess, "Popen", side_effect=popen):
                with self.assertRaises((AiError, OSError)):
                    scheduled_page_capture.capture(next(iter(scheduled_page_capture.PAGES)), "boss@example.invalid")
            self.assertEqual(len(started), 1, json.dumps(started))
            self.assertEqual(profile_of(started[0]), str(Path(profile).resolve()))
        self.assertNotIn(MOCK_KEYCHAIN, started[0])

    def test_unit_tests_start_no_real_chrome_unless_asked(self):
        if os.environ.get("TERUISI_TEST_REAL_CHROME") == "1":
            self.skipTest("real Chrome asked for")
        self.assertEqual((dingtalk_format.MAC_CHROME_BIN, file_generator.MAC_CHROME_BIN), ("", ""))
        with self.assertRaises(CommandError):
            weekly_report_image.chrome_executable()
        self.assertFalse(Path(os.environ.get("TERUISI_DINGTALK_CHROME", "/Applications")).exists())
