from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

from django.test import SimpleTestCase

from inventory import dingtalk_sync
from inventory.dingtalk_sync import (
    DwsCli,
    MAX_DWS_OUTPUT_BYTES,
    MIN_DWS_INTERVAL_SECONDS,
    READ_RETRY_DELAYS,
    load_target,
)
from inventory.errors import InventoryApiError


class DwsCliFailureTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        dingtalk_sync._DWS_LAST_CALL_MONOTONIC = 0.0

    def run_result(
        self,
        stdout: str,
        stderr: str = "",
        returncode: int = 0,
        *,
        command: tuple[str, ...] = ("aitable", "table", "get", "--base-id", "test-base"),
        expected_calls: int = 1,
    ):
        cli = DwsCli(load_target(), sleep=lambda _: None)
        result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
            "inventory.dingtalk_sync.subprocess.run", return_value=result,
        ) as runner:
            try:
                return cli.run(*command)
            finally:
                self.assertEqual(runner.call_count, expected_calls)

    def test_stderr_only_legacy_auth_failure_has_actionable_redacted_message(self):
        diagnostic = (
            "Error: resolve access token: 旧版登录态已无法由当前认证服务刷新; "
            "MCP token exchange failed: invalidParameter.authCode.notFound; "
            "access_token=secret-sentinel profile=private-profile"
        )
        with self.assertLogs("inventory.dingtalk_sync", level="WARNING") as logs:
            with self.assertRaisesMessage(InventoryApiError, "钉钉登录授权已失效") as caught:
                self.run_result("", diagnostic, 1)
        self.assertEqual(caught.exception.status, 503)
        self.assertIn("重新授权", str(caught.exception))
        self.assertIn("原备货计划", str(caught.exception))
        self.assertIn("command=aitable table get category=auth_required exit_code=1", logs.output[0])
        for sentinel in ("secret-sentinel", "private-profile", "test-base", "access_token"):
            self.assertNotIn(sentinel, str(caught.exception) + "".join(logs.output))

    def test_structured_errors_in_either_stream_are_classified(self):
        cases = [
            ({"success": False, "error": {"reason": "invalid_grant"}}, "登录授权已失效", 1),
            ({"status": "error", "error": {"code": "permission_denied"}}, "访问权限不足", 1),
            ({"success": False, "error": {"reason": "rate_limit"}}, "请求过于频繁", 3),
            ({"success": False, "error": {"reason": "confirmation_required"}}, "操作需要确认", 1),
            ({"error": {"message": "context deadline exceeded"}}, "网络异常", 3),
            ({"error": {"message": "MCP token exchange failed: context deadline exceeded"}}, "网络异常", 3),
        ]
        for payload, message, expected_calls in cases:
            for stream in ("stdout", "stderr"):
                with self.subTest(payload=payload, stream=stream):
                    output = json.dumps(payload)
                    with self.assertRaisesMessage(InventoryApiError, message):
                        self.run_result(
                            output if stream == "stdout" else "",
                            output if stream == "stderr" else "",
                            0 if stream == "stdout" else 1,
                            expected_calls=expected_calls,
                        )

    def test_unknown_failure_does_not_blame_login_or_expose_output(self):
        with self.assertRaisesMessage(InventoryApiError, "钉钉请求失败") as caught:
            self.run_result("", "unknown failure: secret-sentinel", 2, expected_calls=3)
        self.assertNotIn("登录授权已失效", str(caught.exception))
        self.assertNotIn("secret-sentinel", str(caught.exception))

    def test_extended_rate_limit_keywords_classify_as_rate_limited(self):
        for signal in ("throttling", "QPS exceeded", "Too Many requests", "system busy", "系统繁忙", "flow control", "rate limit", "HTTP 429"):
            with self.subTest(signal=signal):
                with self.assertRaisesMessage(InventoryApiError, "请求过于频繁"):
                    self.run_result(
                        "",
                        signal,
                        1,
                        command=("aitable", "record", "create"),
                        expected_calls=1,
                    )

    def test_numeric_ids_containing_429_are_not_misclassified_as_rate_limited(self):
        for signal in ("error code 14290", "trace_id=94291", "recordId=rec4298"):
            with self.subTest(signal=signal):
                with self.assertRaisesMessage(InventoryApiError, "钉钉请求失败") as caught:
                    self.run_result(
                        "",
                        signal,
                        1,
                        command=("aitable", "record", "create"),
                        expected_calls=1,
                    )
                self.assertNotIn("请求过于频繁", str(caught.exception))

    def test_success_with_stderr_warning_is_not_reclassified(self):
        payload = {"success": True, "data": {"value": "invalid_token"}, "error": {}}
        self.assertEqual(self.run_result(json.dumps(payload), "warning: timeout default changed"), payload)

    def test_nonzero_exit_cannot_be_overridden_by_success_json(self):
        with self.assertRaisesMessage(InventoryApiError, "登录授权已失效"):
            self.run_result('{"success":true}', "invalidParameter.authCode.notFound", 1)

    def test_empty_stdout_with_auth_diagnostic_even_on_zero_exit(self):
        with self.assertRaisesMessage(InventoryApiError, "登录授权已失效"):
            self.run_result("", "invalidParameter.authCode.notFound")

    def test_invalid_or_nonobject_success_response_is_rejected(self):
        for stdout in ("", "not-json", "[]", "null", "[" * 1100):
            with self.subTest(stdout=stdout[:12]):
                with self.assertRaisesMessage(InventoryApiError, "返回内容无效"):
                    self.run_result(stdout)

    def test_combined_output_limit_includes_stderr_and_whitespace(self):
        for stdout, stderr in ((" " * MAX_DWS_OUTPUT_BYTES + "{}", ""), ("{}", "x" * MAX_DWS_OUTPUT_BYTES)):
            with self.assertRaisesMessage(InventoryApiError, "超过安全上限"):
                self.run_result(stdout, stderr)

    def test_process_failures_are_safe_and_never_retried(self):
        failures = [
            (subprocess.TimeoutExpired(["dws", "secret-sentinel"], 35), "请求超时"),
            (OSError("secret-sentinel"), "无法启动"),
            (UnicodeError("secret-sentinel"), "响应编码异常"),
        ]
        for failure, message in failures:
            with self.subTest(message=message):
                cli = DwsCli(load_target(), sleep=lambda _: None)
                with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
                    "inventory.dingtalk_sync.subprocess.run", side_effect=failure,
                ) as runner:
                    with self.assertRaisesMessage(InventoryApiError, message) as caught:
                        cli.run("aitable", "record", "create")
                runner.assert_called_once()
                self.assertNotIn("secret-sentinel", str(caught.exception))
                self.assertTrue(caught.exception.__suppress_context__)


class DwsCliRetryAndThrottleTests(SimpleTestCase):
    def setUp(self):
        super().setUp()
        dingtalk_sync._DWS_LAST_CALL_MONOTONIC = 0.0

    def test_readonly_command_retries_twice_and_succeeds_with_redacted_logs(self):
        sleeps: list[float] = []
        cli = DwsCli(load_target(), sleep=sleeps.append)
        responses = [
            subprocess.CompletedProcess([], 1, "", "HTTP 429 rate limit access_token=secret-1"),
            subprocess.TimeoutExpired(["dws", "secret-2"], 35),
            subprocess.CompletedProcess([], 0, json.dumps({"success": True, "data": {"ok": 1}}), ""),
        ]
        with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
            "inventory.dingtalk_sync.subprocess.run", side_effect=responses,
        ) as runner, self.assertLogs("inventory.dingtalk_sync", level="WARNING") as logs:
            result = cli.run("contact", "user", "get", "--ids", "user-123")
        self.assertEqual(result, {"success": True, "data": {"ok": 1}})
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(sleeps, list(READ_RETRY_DELAYS))
        self.assertIn("dws_sync_read_retry command=contact user get attempt=1 category=rate_limited", logs.output[0])
        self.assertIn("dws_sync_read_retry command=contact user get attempt=2 category=timeout", logs.output[1])
        combined_logs = "".join(logs.output)
        for sentinel in ("secret-1", "secret-2", "user-123", "access_token"):
            self.assertNotIn(sentinel, combined_logs)

    def test_readonly_command_fails_after_three_attempts(self):
        sleeps: list[float] = []
        cli = DwsCli(load_target(), sleep=sleeps.append)
        failure = subprocess.CompletedProcess([], 1, "", "系统繁忙")
        with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
            "inventory.dingtalk_sync.subprocess.run", return_value=failure,
        ) as runner:
            with self.assertRaisesMessage(InventoryApiError, "请求过于频繁"):
                cli.run("aitable", "record", "query", "--base-id", "b")
        self.assertEqual(runner.call_count, 3)
        self.assertEqual(sleeps, list(READ_RETRY_DELAYS))

    def test_readonly_command_never_retries_non_retryable_errors(self):
        cases = [
            subprocess.CompletedProcess([], 1, "", "auth_required"),
            subprocess.CompletedProcess([], 1, "", "permission_denied"),
            subprocess.CompletedProcess([], 1, "", "confirmation_required"),
            subprocess.CompletedProcess([], 0, "x" * (MAX_DWS_OUTPUT_BYTES + 1), ""),
            OSError("missing binary"),
        ]
        for effect in cases:
            with self.subTest(effect=type(effect).__name__):
                dingtalk_sync._DWS_LAST_CALL_MONOTONIC = 0.0
                sleeps: list[float] = []
                cli = DwsCli(load_target(), sleep=sleeps.append)
                with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
                    "inventory.dingtalk_sync.subprocess.run", side_effect=[effect],
                ) as runner:
                    with self.assertRaises(InventoryApiError):
                        cli.run("aitable", "table", "get", "--base-id", "b")
                self.assertEqual(runner.call_count, 1)
                self.assertEqual(sleeps, [])

    def test_write_commands_strictly_zero_retries_even_on_transient_errors(self):
        write_commands = (
            ("aitable", "record", "create", "--records", "[]"),
            ("aitable", "record", "update", "--records", "[]"),
            ("aitable", "attachment", "upload", "--file-name", "a.png"),
            ("aitable", "workflow", "run", "--workflow-id", "wf-1"),
        )
        transient_effects = (
            subprocess.CompletedProcess([], 1, "", "HTTP 429 rate limit"),
            subprocess.CompletedProcess([], 1, "", "context deadline exceeded"),
            subprocess.CompletedProcess([], 1, "", "unknown transient error"),
            subprocess.TimeoutExpired(["dws"], 35),
        )
        for cmd in write_commands:
            for effect in transient_effects:
                with self.subTest(cmd=cmd[:3], effect=type(effect).__name__):
                    dingtalk_sync._DWS_LAST_CALL_MONOTONIC = 0.0
                    sleeps: list[float] = []
                    cli = DwsCli(load_target(), sleep=sleeps.append)
                    with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
                        "inventory.dingtalk_sync.subprocess.run", side_effect=[effect],
                    ) as runner:
                        with self.assertRaises(InventoryApiError):
                            cli.run(*cmd)
                    self.assertEqual(runner.call_count, 1)
                    self.assertEqual(sleeps, [])

    def test_throttle_spaces_back_to_back_process_calls(self):
        sleeps: list[float] = []
        cli = DwsCli(load_target(), sleep=sleeps.append)
        ok = subprocess.CompletedProcess([], 0, json.dumps({"success": True, "data": {}}), "")
        with patch.object(cli, "_command_prefix", return_value=["node", "dws.js"]), patch(
            "inventory.dingtalk_sync.subprocess.run", return_value=ok,
        ), patch("inventory.dingtalk_sync.time.monotonic", side_effect=[100.0, 100.1]):
            cli.run("aitable", "table", "get")
            cli.run("aitable", "table", "get")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], MIN_DWS_INTERVAL_SECONDS - 0.1, places=3)
