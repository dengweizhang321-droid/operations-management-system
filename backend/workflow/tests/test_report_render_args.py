"""出图用的 Chrome 启动参数。这里只看参数，不启动真实浏览器。"""
from __future__ import annotations

from pathlib import Path
import struct
import subprocess
import tempfile
from unittest.mock import patch

from django.test import SimpleTestCase

from workflow import weekly_report_image as image


class RenderArgumentTests(SimpleTestCase):
    def test_the_throwaway_profile_never_touches_the_keychain_and_nothing_else_changed(self):
        commands = []

        def run(command, **options):
            commands.append(command)
            target = next(part for part in command if part.startswith("--screenshot=")).split("=", 1)[1]
            Path(target).write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + struct.pack(">II", 800, 600) + b"\x00" * 2048)
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(image, "chrome_executable", return_value=Path("/fake/chrome")),
            patch.object(image.subprocess, "run", side_effect=run),
        ):
            output = Path(directory).resolve() / "a.png"
            image.render_html_to_png("<p>x</p>", output, width=800, height=600, scale_factor=2)

        (command,) = commands
        profile = command[2].split("=", 1)[1]
        self.assertIn("teruisi-chrome-profile-", profile)
        self.assertFalse(Path(profile).exists())  # 一次性配置，用完就删
        self.assertEqual(command, [
            "/fake/chrome",
            "--headless=new",
            f"--user-data-dir={profile}",
            "--no-default-browser-check",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--no-first-run",
            "--use-mock-keychain",
            "--hide-scrollbars",
            "--force-device-scale-factor=2",
            "--window-size=800,600",
            f"--screenshot={output}",
            output.with_suffix(".html").as_uri(),
        ])
