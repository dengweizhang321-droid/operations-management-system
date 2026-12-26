"""Unit tests do not start the real Chrome: on this Mac that can put a keychain dialog on the
user's screen, or open their daily profile.

The launch sites see no usable Chrome, as on a machine without it. A test that is about the launch
patches its own fake. Set TERUISI_TEST_REAL_CHROME=1 to also run the tests that really render.
"""
from __future__ import annotations

import os

import django
from django.test.runner import DiscoverRunner, ParallelTestSuite

REAL_CHROME = "TERUISI_TEST_REAL_CHROME"


def real_chrome_asked_for() -> bool:
    return os.environ.get(REAL_CHROME) == "1"


def hide_real_chrome(*_args) -> None:
    if real_chrome_asked_for():
        return
    django.setup()  # A parallel worker runs this before its own setup.
    from django.core.management.base import CommandError

    from ai_assistant import dingtalk_format, file_generator
    from workflow import weekly_report_image

    def no_chrome():
        raise CommandError("测试默认不启动真实 Chrome")

    dingtalk_format.MAC_CHROME_BIN = file_generator.MAC_CHROME_BIN = ""
    weekly_report_image.chrome_executable = no_chrome
    # Read at each call by the signed-in page screenshot.
    os.environ["TERUISI_DINGTALK_CHROME"] = "no-real-chrome-in-tests"


class _ParallelSuite(ParallelTestSuite):
    process_setup = hide_real_chrome


class NoRealChromeRunner(DiscoverRunner):
    parallel_test_suite = _ParallelSuite

    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        hide_real_chrome()
