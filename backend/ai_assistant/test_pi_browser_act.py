"""browser_act and its confirmation card. The service is faked at
browser_bridge.call; nothing leaves the machine.
"""
import base64
import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone

from . import action_drafts, browser_bridge, dingtalk, dingtalk_schedules, models as m, pi_browser as browser
from . import pi_codex, pi_full_auto, pi_gateway as gateway, pi_native, pi_network as network, pi_service as service, policy
from . import test_pi_browser as base
from .pi_models import PiEvent, PiFile, PiOperation, PiSession
from .policy import AiError, canonical, mutation
from .project_models import ACTION_DRAFT_KINDS, AiConfirmedActionDraft

KIND = "browser_action_draft"
SECRET_TEXT = "机密网页文字"
FINGERPRINT = "ab" * 32
CLICK = [{"action": "click", "ref": "e2"}]


def proposal(steps=CLICK, **extra):
    return {"proposalId": "prop-1", "fingerprint": FINGERPRINT, "expiresAt": "2030-01-01T00:00:00Z",
        "host": "shop.example.com", "url": "https://shop.example.com/form", "title": SECRET_TEXT,
        "steps": [{"action": step["action"], "role": "button", "name": "提交\n\u202e" + SECRET_TEXT,
            "value": step.get("value", ""), "context": SECRET_TEXT, "box": {"x": 1, "y": 2.5, "width": 10, "height": 4}}
            for step in steps],
        "formHost": None, "screenshot": {"tabId": "tab-1", "url": "https://shop.example.com/form", "title": "t",
            "mimeType": "image/png", "dataBase64": base64.b64encode(base.PNG).decode(), "width": 800, "height": 600},
        **extra}


def performed(page=None, **extra):
    return {"performed": True, "page": base.page() if page is None else page, "dialogs": [], "popupBlocked": False,
        "note": None, **extra}


class BrowserActTests(base.BrowserCase):

    def setUp(self):
        super().setUp()
        self.calls = []
        self.answers = {}
        self.enterContext(patch.object(browser_bridge, "call", side_effect=self.bridge))

    def bridge(self, command, params, *, holder, operation_id, timeout=25):
        self.calls.append((command, params, holder, operation_id, policy._mutation_depth.get()))
        answer = self.answers.get(command)
        if answer is None:
            answer = ({"performed": False, "proposal": proposal(params["steps"])} if command == "act"
                else performed())
        if callable(answer):
            answer = answer(params)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def act(self, op, steps=CLICK):
        return self.run_tool(op, "browser_act", {"tabId": "tab-1", "steps": steps})

    def card(self, op=None, steps=CLICK):
        op = op or self.running()
        return AiConfirmedActionDraft.objects.get(pk=self.act(op, steps)["draftId"]), op

    def finish(self, op):
        PiOperation.objects.filter(pk=op.pk).update(status="succeeded")
        PiSession.objects.filter(pk=op.session_id).update(status="idle", active_operation_id="")

    def post(self, row, action="confirm", principal=None, request_id=None, **extra):
        body = {"action": action, "id": row.id, **({"expectedDigest": row.payload_digest} if action == "confirm" else {}), **extra}
        response = self.call("/api/ai/action-drafts", body, principal or self.admin, request_id=request_id)
        return response.status_code, response.json()

    def performs(self):
        return [call for call in self.calls if call[0] == "perform"]

    def fail_with(self, code, message="合成说明"):
        return AiError(message, code, browser_bridge.ERRORS.get(code, (502, ""))[0])

    # ---- direct ----------------------------------------------------------
    def test_direct_returns_the_page_and_audits_without_page_text(self):
        op = self.running()
        self.answers["act"] = performed(base.page(text=SECRET_TEXT), dialogs=[{"type": "alert", "message": "弹窗" * 200}],
            popupBlocked=True)
        result = self.act(op, [{"action": "fill", "ref": "e1", "value": "  关键词  "}, {"action": "press", "ref": "e1", "value": "Enter"}])
        self.assertEqual((result["kind"], result["performed"], result["popupBlocked"], result["untrustedContent"]),
            ("browser_page", True, True, True))
        self.assertEqual(len(result["dialogs"][0]["message"]), 200)
        self.assertLessEqual(len(canonical(result).encode()), browser.GATEWAY_RESULT_BUDGET)
        command, params, holder, operation_id, depth = self.calls[0]
        self.assertEqual((command, holder, operation_id, depth), ("act", op.session_id, op.id, 0))
        self.assertEqual(params["steps"][0]["value"], "  关键词  ")
        self.assertNotIn("requireConfirmation", params)
        rows = self.audits("browser_act")
        self.assertEqual([row.status for row in rows], ["started", "succeeded"])
        self.assertEqual(json.loads(rows[1].arguments_json), {"action": "act", "steps": ["fill", "press"], "count": 2,
            "host": "shop.example.com", "level": "direct"})
        self.assertNotIn("关键词", "".join(row.arguments_json for row in rows))
        self.assertFalse(AiConfirmedActionDraft.objects.exists())

    def test_large_direct_page_stays_in_budget_and_page_may_be_absent(self):
        op = self.running()
        self.answers["act"] = performed(base.page(text="长" * 24000), dialogs=[{"type": "a", "message": "x" * 200}] * 9)
        result = self.act(op)
        self.assertEqual(len(result["dialogs"]), 5)
        self.assertLessEqual(len(canonical(result).encode()), browser.GATEWAY_RESULT_BUDGET)
        self.assertEqual(result["nextOffset"], len(result["text"]))
        self.answers["act"] = {"performed": True, "page": None, "dialogs": [], "popupBlocked": False, "note": "到了别处"}
        self.assertEqual(self.act(op)["note"], "到了别处")

    def test_personal_data_only_raises_the_level(self):
        op = self.running()
        for value, expected in (("13800138000", True), ("１３８００１３８０００", True), ("a@example.com", True),
                ("11010119900101123X", True), ("普通文字", False)):
            self.act(op, [{"action": "fill", "ref": "e1", "value": value}])
            self.assertEqual(self.calls[-1][1].get("requireConfirmation", False), expected, value)

    def test_bad_steps_never_reach_the_service(self):
        op = self.running()
        for steps in ([], CLICK * 21, [{"action": "drag", "ref": "e"}], [*CLICK, {"action": "fill", "ref": "e", "value": "x"}],
                [{"action": "click", "ref": "e", "value": "x"}], [{"action": "press", "ref": "e", "value": "Tab"}],
                [{"action": "check", "ref": "e", "value": "yes"}], [{"action": "fill", "ref": "e"}],
                [{"action": "fill", "ref": "e", "value": "x" * 2001}], [{"action": "fill", "ref": "e", "value": "\ud800"}]):
            self.failure(op, "browser_act", {"tabId": "tab-1", "steps": steps})
        self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK, "requireConfirmation": False})
        self.assertEqual(self.calls, [])

    def test_forbidden_writes_a_fixed_notice_and_no_card(self):
        op = self.running()
        self.answers["act"] = self.fail_with("browser_action_forbidden")
        self.assertEqual(self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK}).code, "browser_action_forbidden")
        self.assertEqual(self.notices(op), [{"code": "browser_action_forbidden", "host": "", "message": "这一步需要你自己操作"}])
        self.assertFalse(AiConfirmedActionDraft.objects.exists())

    def test_forbidden_notice_names_the_site_only_when_it_is_a_plain_host(self):
        for sent, shown in (("shop.example.com", "shop.example.com"), ("a.example.com/path?x=1", "a.example.com"),
                ("user@evil.example", ""), ("机密 文字<b>", ""), (7, "")):
            raw = canonical({"ok": False, "error": {"code": "browser_action_forbidden", "message": "请自己操作", "host": sent}})
            error = browser_bridge._service_error(raw.encode())
            self.assertEqual((error.code, error.status), ("browser_action_forbidden", 403))
            op = self.running()
            self.answers["act"] = error
            self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK})
            self.assertEqual(self.notices(op)[-1]["host"], shown, sent)
            self.finish(op)

    def test_act_takes_over_a_finished_holder(self):
        op = self.running()
        answers = [browser_bridge.BrowserBusy("忙", "other", "finished"), {"performed": False, "proposal": proposal()}]
        self.answers["act"] = lambda params: answers.pop(0)
        self.answers["release"] = {}
        self.act(op)
        self.assertEqual([call[0] for call in self.calls], ["act", "release", "act"])

    # ---- the card --------------------------------------------------------
    def test_card_holds_validated_content_and_the_tool_result_no_page_text(self):
        op = self.running()
        steps = [{"action": "fill", "ref": "e1", "value": "a"}, {"action": "click", "ref": "e2"}]
        result = self.act(op, steps)
        self.assertEqual(set(result), {"schemaVersion", "kind", "performed", "draftId", "expiresAt", "message"})
        self.assertNotIn(SECRET_TEXT, canonical(result))
        row = AiConfirmedActionDraft.objects.get(pk=result["draftId"])
        payload = json.loads(row.payload_json)
        self.assertEqual(set(payload), {"sessionId", "operationId", "tabId", "proposalId", "fingerprint", "host", "url",
            "pageTitle", "formHost", "steps", "screenshotFileId", "screenshotWidth", "screenshotHeight"})
        self.assertEqual((payload["sessionId"], payload["operationId"], payload["steps"][0]["value"]), (op.session_id, op.id, "a"))
        self.assertEqual((row.action_kind, row.risk_level, row.confirm_code, row.status, row.source_channel),
            (KIND, "high", "", "draft", "web"))
        self.assertTrue(row.title.startswith("填写 1 项并点击「提交 机密"))
        self.assertNotIn("\u202e", row.title)
        self.assertNotIn(SECRET_TEXT, row.summary)
        self.assertAlmostEqual((row.expires_at - row.created_at).total_seconds(), 300, delta=1)
        self.assertEqual(PiFile.objects.get(pk=payload["screenshotFileId"]).session_id, op.session_id)
        rows = self.audits("browser_act")
        self.assertEqual(json.loads(rows[-1].arguments_json)["level"], "confirm")
        self.assertNotIn(SECRET_TEXT, "".join(row.arguments_json for row in rows))
        self.assertEqual(self.notices(op), [])

    def test_invalid_service_replies_and_a_failed_screenshot_make_no_card(self):
        op = self.running()
        bad_step = proposal()
        bad_step["steps"][0]["value"] = "别的内容"
        for value in (bad_step, proposal(steps=CLICK * 2), proposal(fingerprint="zz"), proposal(host="a b"),
                proposal(formHost=5), proposal(proposalId=""), proposal(screenshot=None),
                proposal(screenshot={**proposal()["screenshot"], "dataBase64": "AAAA"}), None):
            self.answers["act"] = {"performed": False, "proposal": value}
            self.assertEqual(self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK}).code, "browser_page_failed")
        for box in ({"x": float("nan"), "y": 0, "width": 1, "height": 1}, {"x": 0, "y": 0, "width": -1, "height": 1}, "box"):
            value = proposal()
            value["steps"][0]["box"] = box
            self.answers["act"] = {"performed": False, "proposal": value}
            self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK})
        self.answers.clear()
        with patch.object(service, "save_file", side_effect=AiError("超过配额", "payload_too_large", 413)):
            self.assertEqual(self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK}).code, "payload_too_large")
        self.assertFalse(AiConfirmedActionDraft.objects.exists())
        self.assertFalse(PiFile.objects.exists())

    def test_new_card_supersedes_only_this_conversations_pending_one(self):
        other, _ = self.card()
        first, op = self.card()
        second, _ = self.card(op)
        for row in (other, first, second):
            row.refresh_from_db()
        self.assertEqual((other.status, first.status, first.error_message, second.status),
            ("draft", "rejected", "已被新的操作替代", "draft"))

    # ---- confirm ---------------------------------------------------------
    def test_confirm_after_the_operation_finished_runs_once_outside_any_lock(self):
        row, op = self.card()
        self.finish(op)
        self.answers["perform"] = performed(base.page(text=SECRET_TEXT, needsLogin=True),
            dialogs=[{"type": "alert", "message": SECRET_TEXT}])
        status, body = self.post(row, request_id="confirm-1")
        self.assertEqual((status, body["replayed"], body["item"]["status"]), (200, False, "executed"))
        command, params, holder, operation_id, depth = self.performs()[0]
        self.assertEqual((params, holder, operation_id, depth),
            ({"proposalId": "prop-1", "fingerprint": FINGERPRINT}, op.session_id, op.id, 0))
        self.assertEqual(body["item"]["receipt"], {"channel": "ai_browser", "host": "shop.example.com", "navigated": True,
            "needsLogin": True, "needsVerification": False, "dialogCount": 1, "note": ""})
        self.assertEqual(self.notices(op), [{"code": "browser_action_done", "host": "shop.example.com",
            "message": "已确认的网页操作已执行"}])
        audit = m.AiToolAuditLogs.objects.get(tool_name="browser_confirm")
        self.assertNotIn(SECRET_TEXT, audit.arguments_json)
        # Same request: stored receipt. New request: replay. Neither runs again.
        self.assertEqual(self.post(row, request_id="confirm-1")[0], 200)
        status, body = self.post(row)
        self.assertEqual((status, body["replayed"]), (200, True))
        self.assertEqual(len(self.performs()), 1)

    def test_concurrent_confirm_and_reject_while_running_are_refused(self):
        row, _ = self.card()
        seen = []

        def reenter(params):
            seen.append(self.post(row)[0])
            seen.append(self.post(row, "reject")[0])
            return performed()
        self.answers["perform"] = reenter
        self.assertEqual(self.post(row)[0], 200)
        # 503 for confirm: "it may be running", never "not executed".
        self.assertEqual(seen, [503, 409])
        self.assertEqual(len(self.performs()), 1)

    def test_failures_are_stored_and_never_left_confirmed(self):
        unknown = action_drafts.BROWSER_RESULT_UNKNOWN
        for outcome, code, message in (
                (self.fail_with("browser_result_unknown"), "browser_result_unknown", unknown),
                (self.fail_with("browser_timeout"), "browser_result_unknown", unknown),
                (self.fail_with("browser_unavailable"), "browser_result_unknown", unknown),
                (self.fail_with("browser_disabled"), "browser_disabled", "合成说明"),
                (RuntimeError("x"), "browser_result_unknown", unknown),
                ({"performed": False}, "browser_result_unknown", unknown),
                ({"performed": True, "page": "x", "dialogs": []}, "browser_result_unknown", unknown),
                (self.fail_with("browser_element_changed"), "browser_element_changed", "合成说明"),
                (self.fail_with("browser_proposal_expired"), "browser_proposal_expired", "合成说明"),
                (self.fail_with("browser_action_forbidden"), "browser_action_forbidden", "合成说明"),
                (browser_bridge.BrowserBusy("忙", "other", "finished"), "browser_busy", "忙")):
            row, op = self.card()
            self.answers["perform"] = outcome
            before = len(self.performs())
            status, body = self.post(row, request_id="f-" + secrets.token_hex(4))
            row.refresh_from_db()
            expected = 503 if message == unknown else 409
            self.assertEqual((status, body["code"], body["error"], row.status, row.error_message, body["item"]["status"]),
                (expected, code, message, "failed", message if message == unknown else "未执行：" + message, "failed"),
                repr(outcome))
            self.assertEqual(self.notices(op)[-1]["code"], "browser_action_failed")
            self.assertEqual(self.post(row)[0], expected)
            # Never releases or takes over another conversation.
            self.assertEqual(len(self.performs()), before + 1)
            self.assertNotIn("release", [call[0] for call in self.calls])

    def test_a_failing_record_does_not_undo_the_result(self):
        row, _ = self.card()
        with patch.object(browser, "card_notice", side_effect=RuntimeError("x")):
            self.assertEqual(self.post(row)[0], 200)
        row.refresh_from_db()
        self.assertEqual(row.status, "executed")

    def test_expired_wrong_digest_and_wrong_actor(self):
        row, op = self.card()
        status, body = self.post(row, expectedDigest="0" * 64)
        self.assertEqual((status, body["code"]), (409, "digest_mismatch"))
        for actor in (self.operator, self.scoped_admin, self.user("browser-other@example.invalid", "admin", None)):
            self.assertIn(self.post(row, principal=actor)[0], (403, 404))
            self.assertIn(self.post(row, "reject", principal=actor)[0], (403, 404))
        AiConfirmedActionDraft.objects.filter(pk=row.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        status, body = self.post(row)
        self.assertEqual((status, body["code"]), (409, "draft_expired"))
        self.assertIn("5 分钟", body["error"])
        row.refresh_from_db()
        self.assertEqual(row.status, "draft")
        self.assertEqual(self.performs(), [])

    def test_frozen_session_or_forged_binding_is_refused(self):
        row, op = self.card()
        PiSession.objects.filter(pk=op.session_id).update(status="frozen")
        self.assertEqual(self.post(row)[0], 403)
        row, op = self.card()
        _, other = self.card()
        payload = {**json.loads(row.payload_json), "operationId": other.id}
        AiConfirmedActionDraft.objects.filter(pk=row.pk).update(payload_json=canonical(payload),
            payload_digest=policy.digest({"actionKind": KIND, "title": row.title, "payload": payload}))
        row.refresh_from_db()
        self.assertEqual(self.post(row)[0], 403)
        self.assertEqual(self.performs(), [])

    def test_unconfigured_service_leaves_the_card_pending(self):
        row, _ = self.card()
        with patch.object(browser_bridge, "configured", return_value=False):
            self.assertEqual(self.post(row)[0], 503)
        row.refresh_from_db()
        self.assertEqual(row.status, "draft")

    def test_reject_writes_a_notice_and_blocks_confirm(self):
        row, op = self.card()
        self.finish(op)
        status, body = self.post(row, "reject", reason="不要")
        self.assertEqual((status, body["item"]["status"]), (200, "rejected"))
        self.assertEqual(self.notices(op)[-1], {"code": "browser_action_rejected", "host": "shop.example.com",
            "message": "已取消网页操作"})
        self.assertEqual(self.post(row)[0], 409)
        self.assertEqual(self.performs(), [])

    # ---- every other route is closed -------------------------------------
    def test_no_other_route_creates_confirms_or_rejects(self):
        row, _ = self.card()
        payload = json.loads(row.payload_json)
        body = {"actionKind": KIND, "title": "伪造", "payload": payload}
        for attempt in (lambda: action_drafts.create_draft(body, self.admin),
                lambda: action_drafts.handle_post({"action": "create", **body}, self.admin),
                lambda: dingtalk_schedules._create_schedule_draft(action_kind=KIND, title="伪造", summary="",
                    payload=payload, principal=self.admin)):
            with self.assertRaises(AiError) as caught:
                attempt()
            self.assertEqual(caught.exception.code, "access_denied")
        response = self.call("/api/ai/action-drafts", {"action": "create", **body}, self.admin)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AiConfirmedActionDraft.objects.count(), 1)
        # Even a row that somehow carried a code is not found by code.
        AiConfirmedActionDraft.objects.filter(pk=row.pk).update(confirm_code="WXYZ")
        for attempt in (action_drafts.confirm_by_code, action_drafts.reject_by_code):
            with self.assertRaises(AiError) as caught:
                attempt("WXYZ", self.admin, conversation_type="2", conversation_id="g")
            self.assertEqual(caught.exception.code, "not_found")
        with self.assertRaises(AiError) as caught:
            action_drafts.handle_post({"action": "confirm", "id": row.id, "expectedDigest": row.payload_digest}, self.admin)
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(dingtalk._pending_drafts_footer(self.admin.email, row.created_at), "")
        row.refresh_from_db()
        self.assertEqual((row.status, self.performs()), ("draft", []))

    def test_full_auto_and_prepare_dingtalk_action_draft_cannot_make_or_run_it(self):
        self.assertNotIn(KIND, pi_full_auto.FULL_AUTO_ALLOWED_DRAFT_KINDS)
        self.assertIn(KIND, ACTION_DRAFT_KINDS)
        session_id = self.session(executionAuthorization="full_auto")
        op = self.running(session_id=session_id)
        self.assertTrue(pi_full_auto.is_operation_full_auto(op, self.admin))
        result = self.act(op)
        self.assertEqual((result["kind"], result["performed"]), ("browser_confirmation", False))
        self.assertEqual(AiConfirmedActionDraft.objects.get().status, "draft")
        self.assertEqual(self.performs(), [])
        with patch.object(action_drafts, "dispatch_action_payload") as dispatch:
            with self.assertRaises(AiError) as caught:
                pi_full_auto.run_command(pi_full_auto.DINGTALK_DRAFT_TOOL_NAME,
                    {"actionKind": KIND, "title": "直通", "payload": {}}, op, self.admin, "req-fa")
            dispatch.assert_not_called()
        self.assertEqual((caught.exception.status, caught.exception.pre_dispatch), (403, True))
        self.assertEqual(AiConfirmedActionDraft.objects.count(), 1)

    # ---- hint, dispatch, visibility --------------------------------------
    def test_hint_reports_state_time_and_host_only(self):
        row, op = self.card()
        for status, word in (("draft", "等待用户确认"), ("executed", "已确认并执行"), ("failed", "结果不确定"),
                ("rejected", "没有执行")):
            AiConfirmedActionDraft.objects.filter(pk=row.pk).update(status=status)
            hint = network.authorization_hint(op)
            self.assertIn(word, hint)
            self.assertIn("shop.example.com", hint)
            self.assertIn("先用 browser_read", hint)
            self.assertNotIn(SECRET_TEXT, hint)
            self.assertNotIn("提交", hint.split("最近一次")[1])
        self.assertNotIn("最近一次", network.authorization_hint(self.running()))
        AiConfirmedActionDraft.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        self.assertNotIn("最近一次", network.authorization_hint(op))

    def test_pi_and_codex_dispatch_soft_fail_and_plan_mode(self):
        op = self.running()
        request = {"name": "browser_act", "args": {"tabId": "tab-1", "steps": CLICK}, "requestId": "req-g"}
        envelope, _, _ = gateway._tool(request, op, self.admin)
        self.assertEqual(envelope["details"]["kind"], "browser_confirmation")
        self.answers["act"] = self.fail_with("browser_element_changed")
        envelope, _, _ = gateway._tool({**request, "requestId": "req-g2"}, op, self.admin)
        self.assertEqual(envelope["details"]["error"]["code"], "browser_element_changed")
        payload = {"mcp": {"method": "tools/call", "params": {"name": "browser_act", "arguments": request["args"]}},
            "requestId": "req-mcp", "admission": None}
        with patch.object(pi_native, "authorize", return_value=None):
            result, _, _ = pi_codex.mcp(payload, op, self.admin)
            self.assertTrue(result["json"]["isError"])
            self.answers.clear()
            result, _, _ = pi_codex.mcp({**payload, "requestId": "req-mcp-2"}, op, self.admin)
            self.assertFalse(result["json"]["isError"])
        sent = len(self.calls)
        with patch.object(pi_native, "state_for", return_value=type("State", (), {"mode": "plan"})()):
            envelope, _, _ = gateway._tool({**request, "requestId": "req-plan"}, op, self.admin)
        self.assertEqual((envelope["details"]["error"]["code"], len(self.calls)), ("pi_plan_read_only", sent))
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")

    def test_act_needs_the_grant_and_is_hidden_from_subagents(self):
        self.assertIn("browser_act", browser.TOOLS)
        op = self.running(network={"search": True, "fetch": False, "image": False})
        self.assertEqual(self.failure(op, "browser_act", {"tabId": "tab-1", "steps": CLICK}).code, "access_denied")
        tools = [{"type": "namespace", "name": pi_codex.CODEX_MCP_NAMESPACE, "tools": [{"name": "browser_act"}]}]
        self.assertNotIn("browser_act", canonical(pi_codex._strip_network_tools(tools)))
