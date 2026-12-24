"""Browser tools: grant, catalog, dispatch, service client, offsets,
non-freezing failures, screenshot files and the settings endpoint. The browser
service is a fake HTTP server on a random loopback port; nothing leaves the
machine.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import browser_bridge, database_contract, models as m, pi_browser as browser, pi_codex, pi_gateway as gateway, pi_native
from . import pi_network as network, pi_service as service, pi_worker as worker, policy, tests as domain
from .pi_models import PiDispatch, PiEvent, PiFile, PiOperation, PiSession
from .policy import AiError, canonical, mutation

domain_headers = domain.signed_headers
SECRET = "synthetic-browser-secret-0123456789abcdef"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-image"


def utf16(value):
    return len(value.encode("utf-16-le", "surrogatepass")) // 2


class FakeService:
    """Records verified requests; `reply(command, body)` returns (status, json)."""

    def __init__(self):
        self.requests, self.headers = [], []
        self.reply = lambda command, body: (200, {"ok": True, "result": page()})
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                expected = hmac.new(SECRET.encode(), self.headers["X-Teruisi-Timestamp"].encode() + b"\n" + raw,
                    hashlib.sha256).hexdigest()
                if self.path != "/v1/browser" or self.headers["X-Teruisi-Signature"] != expected:
                    self.send_response(403)
                    self.end_headers()
                    return
                body = json.loads(raw)
                fake.requests.append(body)
                fake.headers.append(dict(self.headers))
                status, value = fake.reply(body["command"], body)
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def page(text="合成正文", offset=0, next_offset=None, **extra):
    return {"tabId": "tab-1", "url": "https://shop.example.com/item?id=1", "title": "合成标题", "text": text,
        "offset": offset, "nextOffset": next_offset, "totalCharacters": offset + utf16(text), "needsLogin": False,
        "needsVerification": False, **extra}


def error(code, **extra):
    return {"ok": False, "error": {"code": code, "message": "合成失败说明", **extra}}


def catalog_fake(principal, surface):
    if surface != "pi_business":
        return []
    return [{"name": name, "execution": {"mode": "background_job", "allowedSurfaces": ["pi_business"]},
        "allowedRoles": ["admin"], "scopePolicy": "unscoped_only", "risk": "external_network"}
        for name in ("web_search", "web_fetch", "image_generate", *sorted(browser.TOOLS))]


GRANT = {"search": False, "fetch": False, "image": False, "browser": True}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class BrowserCase(TestCase):
    """Users, a fake service and helpers; no tests (test_pi_browser_act reuses it)."""
    user = domain.AiDomainTests.user

    def call(self, path, payload=None, principal=None, method="POST", request_id=None):
        # signed_headers() signs POST; re-sign PATCH the way
        # test_customer_service_auto_analysis_settings does.
        def headers(*args):
            result = domain_headers(*args)
            if method == "PATCH":
                message = "\n".join(["v1", result["X-Teruisi-Timestamp"], result["X-Teruisi-Request-Id"], method,
                    path, "", result["X-Teruisi-Content-SHA256"], result["X-Teruisi-Principal"]])
                result["X-Teruisi-Signature"] = "v1=" + hmac.new(os.environ["TERUISI_DJANGO_INTERNAL_SECRET"].encode(),
                    message.encode(), hashlib.sha256).hexdigest()
            return result
        with patch("ai_assistant.tests.signed_headers", side_effect=headers):
            return domain.AiDomainTests.call(self, path, payload, principal, method, request_id)
    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.admin = self.user("browser-admin@example.invalid", "admin", None)
        self.scoped_admin = self.user("browser-scoped@example.invalid", "admin",
            {"warehouses": [], "channels": [], "platforms": ["京东"]})
        self.operator = self.user("browser-operator@example.invalid", "operator", None)
        self.fake = FakeService()
        self.addCleanup(self.fake.close)
        self.enterContext(patch.dict("os.environ", {"TERUISI_AI_BROWSER_URL": self.fake.url,
            "TERUISI_AI_BROWSER_SECRET": SECRET,
            # A system proxy must never be used for the loopback service.
            "http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"}))
        self.enterContext(patch.object(gateway.transport, "catalog", side_effect=catalog_fake))

    def session(self, actor=None, **kwargs):
        return service.create_session({"clientRequestId": secrets.token_hex(8), **kwargs}, actor or self.admin)["session"]["id"]

    def prompt(self, actor=None, *, network=None, session_id=None, **kwargs):
        actor = actor or self.admin
        return service.prompt(session_id or self.session(actor), {"clientRequestId": secrets.token_hex(8), "message": "合成任务",
            **({"network": network} if network is not None else {}), **kwargs}, actor)

    def running(self, *, network=GRANT, **kwargs):
        self.prompt(network=network, **kwargs)
        op = worker.claim()
        self.assertIsNotNone(op)
        return op

    def run_tool(self, op, name="browser_open", args=None):
        return browser.run_command(name, {"url": "https://shop.example.com/a?x=1"} if args is None else args,
            op, self.admin, "req-" + secrets.token_hex(4))

    def failure(self, op, name="browser_open", args=None):
        with self.assertRaises(AiError) as caught:
            self.run_tool(op, name, args)
        self.assertTrue(caught.exception.pre_dispatch)
        return caught.exception

    def audits(self, name="browser_open"):
        return list(m.AiToolAuditLogs.objects.filter(tool_name=name).order_by("created_at", "id"))

    def notices(self, op):
        return [json.loads(row.data_json) for row in
            PiEvent.objects.filter(operation=op, event_type="notice").order_by("event_seq")]


class PiBrowserTests(BrowserCase):
    # ---- grant ----------------------------------------------------------
    def stored(self, result):
        return json.loads(PiOperation.objects.get(pk=result["operation"]["id"]).payload_json).get("network")

    def test_browser_only_grant_is_valid_and_stored(self):
        self.assertEqual(self.stored(self.prompt(network=GRANT)), GRANT)

    def test_grants_without_browser_keep_their_old_stored_shape(self):
        old = {"search": True, "fetch": False, "image": False}
        self.assertEqual(self.stored(self.prompt(network=old)), old)
        self.assertEqual(self.stored(self.prompt(network={**old, "browser": False})), old)
        self.assertIsNone(self.stored(self.prompt(network={**old, "search": False, "browser": False})))

    def test_request_digest_is_over_the_unchanged_payload(self):
        session_id = self.session()
        payload = {"clientRequestId": "same", "message": "合成任务", "network": {"search": True, "fetch": False, "image": False}}
        first = service.prompt(session_id, payload, self.admin)
        second = service.prompt(session_id, payload, self.admin)
        self.assertTrue(second["replayed"])
        self.assertEqual(first["operation"]["id"], second["operation"]["id"])
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        self.assertEqual(op.request_digest, policy.digest({"payload": payload, "scope": None, "role": "admin",
            "shopSelection": json.loads(PiSession.objects.get(pk=session_id).selection_json)}))

    def test_old_and_malformed_stored_grants(self):
        op = self.running(network={"search": True, "fetch": False, "image": False})
        self.assertEqual(network.authorized(op)["browser"], False)
        self.assertNotIn("AI 专用浏览器", network.authorization_hint(op))
        self.assertIn("联网能力", network.authorization_hint(op))
        op.payload_json = canonical({"network": {**GRANT, "browser": "yes"}})
        self.assertFalse(network.authorized(op)["browser"])

    def test_grant_restrictions(self):
        for actor in (self.operator, self.scoped_admin):
            with self.assertRaises(AiError) as caught:
                self.prompt(actor, network=GRANT)
            self.assertEqual(caught.exception.code, "access_denied")
        with self.assertRaises(AiError):
            self.prompt(network={**GRANT, "browser": 1})
        with self.assertRaises(AiError):
            self.prompt(network={"browser": True})
        with self.assertRaises(AiError):
            network.validate_network_grant(GRANT, self.admin, shop_selection={"shop": "合成"})

    def test_plan_mode_rejects_browser_grant(self):
        session_id = self.session()
        with patch.object(pi_native, "state_for", return_value=type("State", (), {"mode": "plan"})()):
            with self.assertRaises(AiError) as caught:
                self.prompt(session_id=session_id, network=GRANT)
        self.assertEqual(caught.exception.code, "pi_plan_read_only")

    def test_hint_for_browser_only_grant_has_no_network_text(self):
        op = self.running()
        hint = network.authorization_hint(op)
        self.assertIn("AI 专用浏览器", hint)
        self.assertNotIn("联网能力", hint)
        self.assertEqual(network.authorization_hint(op, plan_mode=True), "")

    def test_queued_codex_follow_up_carries_the_grant(self):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        session_id = self.session(engine="codex")
        first = self.prompt(session_id=session_id, network=GRANT, modelId=self.model.id)
        self.assertTrue(self.prompt(session_id=session_id, network=GRANT)["queued"])
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        with mutation():
            PiOperation.objects.filter(pk=op.pk).update(status="succeeded")
            PiSession.objects.filter(pk=session_id).update(status="idle", active_operation_id="")
        worker._settle_codex_follow_up(PiOperation.objects.get(pk=op.pk), succeeded=True)
        resumed = PiOperation.objects.filter(session_id=session_id).exclude(pk=op.pk).get()
        self.assertEqual(json.loads(resumed.payload_json)["network"], GRANT)

    # ---- catalog and hiding ----------------------------------------------
    def test_catalog_admits_browser_tools_only_with_the_grant(self):
        op = self.running()
        _, readonly = gateway.catalog(self.admin, op)
        names = {entry["name"] for entry in readonly}
        self.assertTrue(browser.TOOLS <= names)
        self.assertFalse(names & network.TOOLS)
        self.assertTrue(browser.TOOLS <= {entry["name"] for entry in pi_codex.mcp_catalog(self.admin, op)})
        other = self.running(network={"search": True, "fetch": True, "image": False})
        self.assertFalse(browser.TOOLS & {entry["name"] for entry in gateway.catalog(self.admin, other)[1]})

    def test_codex_subagent_does_not_see_browser_tools(self):
        tools = [{"type": "namespace", "name": pi_codex.CODEX_MCP_NAMESPACE,
            "tools": [{"name": name} for name in (*sorted(browser.TOOLS), "web_fetch", "get_data_freshness")]}]
        self.assertEqual(pi_codex._strip_network_tools(tools)[0]["tools"], [{"name": "get_data_freshness"}])

    def test_without_grant_the_tool_is_refused_before_any_call(self):
        op = self.running(network={"search": True, "fetch": False, "image": False})
        self.assertEqual(self.failure(op).code, "access_denied")
        self.assertEqual(self.fake.requests, [])

    # ---- commands and client ----------------------------------------------
    def test_open_sends_a_signed_request_and_audits_without_url_or_text(self):
        op = self.running()
        self.fake.reply = lambda c, b: (200, {"ok": True, "result": page(text="机密正文内容", secretExtra="不可传给模型")})
        result = self.run_tool(op, args={"url": "https://shop.example.com/private/path?q=abc"})
        self.assertEqual(self.fake.requests[0], {"command": "open", "params": {"url": "https://shop.example.com/private/path?q=abc"},
            "holder": op.session_id, "operationId": op.id})
        self.assertNotIn("secretExtra", result)
        self.assertEqual((result["kind"], result["untrustedContent"], result["notice"]),
            ("browser_page", True, network.UNTRUSTED_NOTICE))
        rows = self.audits()
        self.assertEqual([row.status for row in rows], ["started", "succeeded"])
        self.assertEqual({row.invocation_id for row in rows}, {op.id})
        recorded = "".join(row.arguments_json for row in rows)
        for forbidden in ("private/path", "q=abc", "机密正文", "合成标题", "item?id"):
            self.assertNotIn(forbidden, recorded)
        done = json.loads(rows[1].arguments_json)
        self.assertEqual((done["host"], done["action"], done["characters"]), ("shop.example.com", "open", 6))
        self.assertEqual(done["urlDigest"], policy.digest("https://shop.example.com/item?id=1"))

    def test_read_and_tabs_parameters(self):
        op = self.running()
        self.run_tool(op, "browser_read", {"tabId": "tab-1", "action": "scroll_down", "offset": 5})
        self.assertEqual(self.fake.requests[-1]["params"], {"tabId": "tab-1", "action": "scroll_down", "offset": 5})
        self.fake.reply = lambda c, b: (200, {"ok": True, "result": {"tabs": [
            {"tabId": "tab-1", "url": "https://a.example.com/", "title": "甲", "cdpId": "x"}]}})
        result = self.run_tool(op, "browser_tabs", {"action": "list"})
        self.assertEqual(result["tabs"], [{"tabId": "tab-1", "url": "https://a.example.com/", "title": "甲"}])
        self.run_tool(op, "browser_tabs", {"action": "close", "tabId": "tab-1"})
        self.assertEqual(self.fake.requests[-1]["params"], {"action": "close", "tabId": "tab-1"})
        for name, args in (("browser_open", {}), ("browser_open", {"url": "https://a.example.com", "x": 1}),
                ("browser_read", {"tabId": "t", "action": "click"}), ("browser_read", {"tabId": "t", "offset": True}),
                ("browser_tabs", {"action": "close"}), ("browser_open", {"url": "\ud800"})):
            self.failure(op, name, args)

    def test_service_errors_are_known_and_keep_code_and_message(self):
        op = self.running()
        for status, code in ((403, "browser_url_blocked"), (409, "browser_disabled"), (504, "browser_timeout"),
                (502, "browser_page_failed"), (409, "browser_step_limit"), (404, "browser_tab_not_found")):
            self.fake.reply = lambda c, b, status=status, code=code: (status, error(code))
            failed = self.failure(op)
            self.assertEqual((failed.code, str(failed)), (code, "合成失败说明"))
        self.fake.reply = lambda c, b: (500, {"ok": False, "error": {"code": "weird", "message": "x"}})
        self.assertEqual(self.failure(op).code, "browser_unavailable")
        self.assertEqual(self.audits()[-1].error_code, "browser_unavailable")

    def test_redirect_oversize_and_malformed_responses(self):
        op = self.running()
        for reply in ((302, {}), (200, b"not json"), (200, {"ok": True, "result": []}),
                (200, {"ok": True, "result": page(needsLogin="no")}), (200, {"ok": True, "result": page(next_offset=0)}),
                (200, {"ok": True, "result": {"tabId": "t"}})):
            self.fake.reply = lambda c, b, reply=reply: reply
            self.assertIn(self.failure(op).code, {"browser_unavailable", "browser_page_failed"})
        with patch.object(browser_bridge, "MAX_RESPONSE_BYTES", 10):
            self.fake.reply = lambda c, b: (200, {"ok": True, "result": page()})
            self.assertEqual(self.failure(op).code, "browser_unavailable")

    def test_unconfigured_unreachable_and_non_loopback(self):
        op = self.running()
        for values in ({"TERUISI_AI_BROWSER_URL": ""}, {"TERUISI_AI_BROWSER_SECRET": "short"},
                {"TERUISI_AI_BROWSER_URL": "http://example.com:5793"}, {"TERUISI_AI_BROWSER_URL": "https://127.0.0.1:1"},
                {"TERUISI_AI_BROWSER_URL": "http://127.0.0.1:1"}):
            with patch.dict("os.environ", values):
                failed = self.failure(op)
            self.assertEqual(failed.code, "browser_unavailable")
            self.assertNotIn(SECRET, str(failed))
        self.assertEqual(self.fake.requests, [])

    def test_unexpected_exception_is_still_a_known_result(self):
        op = self.running()
        with patch.object(browser, "_dispatch", side_effect=RuntimeError("https://secret.example.com")):
            failed = self.failure(op)
        self.assertEqual(failed.code, "browser_unavailable")
        self.assertNotIn("secret.example", str(failed))

    def test_per_operation_per_tool_limit(self):
        op = self.running()
        for _ in range(browser.MAX_CALLS_PER_OPERATION):
            self.run_tool(op)
        self.assertEqual(self.failure(op).code, "tool_limit_exceeded")
        self.assertEqual(len(self.fake.requests), browser.MAX_CALLS_PER_OPERATION)
        self.run_tool(op, "browser_read", {"tabId": "tab-1"})
        self.run_tool(self.running())

    # ---- busy takeover ----------------------------------------------------
    def busy_once(self, holder, operation_id, *, times=1):
        seen = {"busy": 0}

        def reply(command, body):
            if command != "release" and seen["busy"] < times:
                seen["busy"] += 1
                return 409, error("browser_busy", holder=holder, operationId=operation_id)
            return 200, {"ok": True, "result": page()}
        self.fake.reply = reply

    def test_busy_with_finished_holder_releases_and_retries_once(self):
        op = self.running()
        self.busy_once("other-session", "finished-operation")
        self.run_tool(op)
        self.assertEqual([r["command"] for r in self.fake.requests], ["open", "release", "open"])
        self.assertEqual((self.fake.requests[1]["holder"], self.fake.requests[1]["operationId"]),
            ("other-session", "finished-operation"))
        self.fake.requests.clear()
        self.busy_once("other-session", "finished-operation", times=2)
        self.assertEqual(self.failure(op).code, "browser_busy")
        self.assertEqual(len(self.fake.requests), 3)

    def test_busy_with_running_holder_is_not_released(self):
        other = self.running()
        op = self.running()
        self.busy_once(other.session_id, other.id)
        failed = self.failure(op)
        self.assertEqual((failed.code, str(failed)), ("browser_busy", browser.BUSY_MESSAGE))
        self.assertEqual([r["command"] for r in self.fake.requests], ["open"])

    def test_retry_shares_one_time_budget_below_the_codex_timeout(self):
        self.assertLess(browser.TOTAL_TIMEOUT_SECONDS, 45)
        op = self.running()
        clock = {"now": 0.0}
        timeouts = []

        def call(command, params, *, holder, operation_id, timeout):
            timeouts.append(timeout)
            clock["now"] += timeout
            if len(timeouts) == 1:
                raise browser_bridge.BrowserBusy("忙", "other", "finished")
            return page()
        with patch.object(browser.time, "monotonic", side_effect=lambda: clock["now"]), \
                patch.object(browser_bridge, "call", side_effect=call):
            self.assertEqual(self.failure(op).code, "browser_timeout")
        self.assertEqual(timeouts, [25, 15])

    # ---- offsets and budget -----------------------------------------------
    def fake_document(self, document):
        """Serves UTF-16 slices of `document` exactly like the Node service."""
        encoded = document.encode("utf-16-le")
        total = len(encoded) // 2

        def reply(command, body):
            start = body["params"].get("offset", 0)
            end = min(total, start + 24_000)
            piece = encoded[start * 2:end * 2].decode("utf-16-le", "surrogatepass")
            return 200, {"ok": True, "result": page(piece, start, end if end < total else None, totalCharacters=total)}
        self.fake.reply = reply
        return total

    def read_all(self, op, document):
        total = self.fake_document(document)
        offset, parts = 0, []
        for _ in range(20):
            result = self.run_tool(op, "browser_read", {"tabId": "tab-1", "offset": offset})
            self.assertLessEqual(len(canonical(result).encode("utf-8")), browser.GATEWAY_RESULT_BUDGET)
            parts.append(result["text"])
            if result["nextOffset"] is None:
                self.assertFalse(result["truncated"])
                self.assertEqual(result["totalCharacters"], total)
                return parts
            self.assertTrue(result["truncated"])
            self.assertEqual(result["nextOffset"], offset + utf16(result["text"]))
            offset = result["nextOffset"]
        self.fail("未读完")

    def test_shortened_pages_continue_without_loss_for_non_bmp_text(self):
        document = ("中文😀与𠮷字\"\\\n" * 2500) + "结束"
        parts = self.read_all(self.running(), document)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), document)

    def test_surrogate_pair_split_by_the_service_is_not_lost(self):
        # The emoji straddles the service's 24,000-unit boundary; ASCII keeps
        # the page inside the byte budget so only the split is exercised.
        document = "a" * 23_999 + "😀" + "b" * 100
        parts = self.read_all(self.running(), document)
        self.assertEqual(parts[0], "a" * 23_999)
        self.assertEqual("".join(parts), document)

    def test_arbitrary_offset_inside_a_pair_does_not_break_encoding(self):
        op = self.running()
        self.fake_document("😀尾")
        result = self.run_tool(op, "browser_read", {"tabId": "tab-1", "offset": 1})
        self.assertEqual(result["text"], "\ufffd尾")
        canonical(result).encode("utf-8")

    # ---- screenshot --------------------------------------------------------
    def shot(self, data=PNG, **extra):
        return lambda c, b: (200, {"ok": True, "result": {"tabId": "tab-1", "url": "https://shop.example.com/x",
            "title": "合成", "mimeType": "image/png", "dataBase64": base64.b64encode(data).decode(),
            "width": 800, "height": 600, **extra}})

    def test_screenshot_is_saved_as_a_session_file(self):
        op = self.running()
        self.fake.reply = self.shot()
        result = self.run_tool(op, "browser_screenshot", {"tabId": "tab-1"})
        saved = PiFile.objects.get(pk=result["fileId"])
        self.assertEqual((bytes(saved.payload), saved.mime_type, saved.direction, saved.operation_id),
            (PNG, "image/png", "output", op.id))
        self.assertNotIn("dataBase64", result)
        self.assertEqual([row.status for row in self.audits("browser_screenshot")], ["started", "succeeded"])

    def test_bad_screenshot_is_refused(self):
        op = self.running()
        for reply in (self.shot(b"GIF89a"), self.shot(mimeType="image/jpeg"), self.shot(width="800"),
                self.shot(dataBase64="***"), self.shot(PNG + b"0" * browser.MAX_SCREENSHOT_BYTES)):
            self.fake.reply = reply
            self.failure(op, "browser_screenshot", {"tabId": "tab-1"})
        self.assertFalse(PiFile.objects.exists())

    def test_save_failure_does_not_freeze(self):
        op = self.running()
        self.fake.reply = self.shot()
        with patch.object(service, "save_file", side_effect=AiError("超过配额", "payload_too_large", 413)):
            self.assertEqual(self.failure(op, "browser_screenshot", {"tabId": "tab-1"}).code, "payload_too_large")
        self.assertEqual(self.audits("browser_screenshot")[-1].status, "failed")

    # ---- stop --------------------------------------------------------------
    def test_stop_during_the_call_propagates_and_saves_nothing(self):
        op = self.running()
        real = browser_bridge.call
        for command, name in (("screenshot", "browser_screenshot"), ("open", "browser_open")):
            self.fake.reply = self.shot() if command == "screenshot" else (lambda c, b: (200, {"ok": True, "result": page()}))

            def call(*args, **kwargs):
                value = real(*args, **kwargs)
                PiOperation.objects.filter(pk=op.pk).update(cancel_requested=True)
                return value
            PiOperation.objects.filter(pk=op.pk).update(cancel_requested=False)
            with patch.object(browser_bridge, "call", side_effect=call), self.assertRaises(service.PiWorkCanceled):
                self.run_tool(op, name, {"tabId": "tab-1"} if command == "screenshot" else None)
            self.assertEqual(self.audits(name)[-1].error_code, "pi_operation_canceled")
        self.assertFalse(PiFile.objects.exists())
        sent = len(self.fake.requests)
        with self.assertRaises(service.PiWorkCanceled):
            self.run_tool(op)
        self.assertEqual(len(self.fake.requests), sent)

    # ---- gateway dispatch ----------------------------------------------------
    def test_pi_gateway_returns_a_tool_error_without_freezing(self):
        op = self.running()
        self.fake.reply = lambda c, b: (502, error("browser_page_failed"))
        envelope, _, _ = gateway._tool({"name": "browser_open", "args": {"url": "https://a.example.com"},
            "requestId": "req-gateway"}, op, self.admin)
        self.assertEqual(envelope["details"], {"ok": False, "error": {"code": "browser_page_failed", "message": "合成失败说明"}})

    def test_codex_mcp_success_and_failure(self):
        op = self.running()
        payload = {"mcp": {"method": "tools/call", "params": {"name": "browser_open",
            "arguments": {"url": "https://a.example.com"}}}, "requestId": "req-mcp", "admission": None}
        with patch.object(pi_native, "authorize", return_value=None):
            result, _, _ = pi_codex.mcp(payload, op, self.admin)
            self.assertFalse(result["json"]["isError"])
            self.fake.reply = lambda c, b: (504, error("browser_timeout"))
            result, _, _ = pi_codex.mcp({**payload, "requestId": "req-mcp-2"}, op, self.admin)
        self.assertTrue(result["json"]["isError"])
        self.assertEqual(result["json"]["content"][0]["text"], "合成失败说明")

    def test_plan_mode_after_grant_is_a_soft_refusal(self):
        op = self.running()
        with patch.object(pi_native, "state_for", return_value=type("State", (), {"mode": "plan"})()):
            envelope, _, _ = gateway._tool({"name": "browser_open", "args": {"url": "https://a.example.com"},
                "requestId": "req-plan"}, op, self.admin)
        self.assertEqual(envelope["details"]["error"]["code"], "pi_plan_read_only")
        self.assertEqual(self.fake.requests, [])

    # ---- write fence -----------------------------------------------------
    def test_writes_are_inside_mutation_and_the_call_is_outside(self):
        op = self.running()
        checked = {"audit": 0, "file": 0, "call": 0}
        real_audit, real_save, real_call = browser.audit, service.save_file, browser_bridge.call

        def checked_audit(*args, **kwargs):
            checked["audit"] += 1
            self.assertGreater(policy._mutation_depth.get(), 0)
            return real_audit(*args, **kwargs)

        def checked_save(*args, **kwargs):
            checked["file"] += 1
            self.assertGreater(policy._mutation_depth.get(), 0)
            return real_save(*args, **kwargs)

        def checked_call(*args, **kwargs):
            checked["call"] += 1
            self.assertEqual(policy._mutation_depth.get(), 0)
            return real_call(*args, **kwargs)
        with patch.object(browser, "audit", side_effect=checked_audit), patch.object(service, "save_file", side_effect=checked_save), \
                patch.object(browser_bridge, "call", side_effect=checked_call):
            self.run_tool(op)
            self.fake.reply = self.shot()
            self.run_tool(op, "browser_screenshot", {"tabId": "tab-1"})
            self.fake.reply = lambda c, b: (502, error("browser_page_failed"))
            self.failure(op)
        self.assertEqual(checked, {"audit": 6, "file": 1, "call": 3})
        for table in (m.AiToolAuditLogs._meta.db_table, PiFile._meta.db_table):
            self.assertIn("INSERT", database_contract.WRITER_PRIVILEGES[table])

    # ---- notices for the page --------------------------------------------
    def reply_page(self, **extra):
        self.fake.reply = lambda c, b: (200, {"ok": True, "result": page(text="机密正文", **extra)})

    def test_login_and_verification_notices_name_only_the_host(self):
        op = self.running()
        self.reply_page(needsLogin=True, needsVerification=True)
        url = "https://Item.Example.com/secret/path?q=abc"
        self.run_tool(op, args={"url": url})
        self.run_tool(op, args={"url": url})
        self.assertEqual(self.notices(op), [{"code": "browser_needs_login", "host": "item.example.com",
            "message": "item.example.com 需要登录"}])
        # A read names the result's host; another host is a new notice.
        self.run_tool(op, "browser_read", {"tabId": "tab-1"})
        self.assertEqual(self.notices(op)[-1]["host"], "shop.example.com")
        self.reply_page(needsVerification=True)
        self.run_tool(op, "browser_read", {"tabId": "tab-1"})
        self.run_tool(op, "browser_read", {"tabId": "tab-1"})
        self.assertEqual(self.notices(op)[2:], [{"code": "browser_needs_verification", "host": "shop.example.com",
            "message": "shop.example.com 要求验证"}])
        rows = PiEvent.objects.filter(operation=op, event_type="notice")
        stored = "".join(row.data_json for row in rows)
        for forbidden in ("secret/path", "q=abc", "item?id", "机密正文", "合成标题", "https:"):
            self.assertNotIn(forbidden, stored)
        events = service.events(op.session_id, {}, self.admin)["items"]
        self.assertEqual(len([item for item in events if item["type"] == "notice" and item["operationId"] == op.id]), 3)
        self.assertEqual(len({item["eventSeq"] for item in events}), len(events))

    def test_busy_and_blocked_are_noticed_every_time(self):
        other = self.running()
        op = self.running()
        self.busy_once(other.session_id, other.id, times=2)
        self.failure(op, args={"url": "https://item.example.com/a"})
        self.failure(op, "browser_read", {"tabId": "tab-1"})
        self.fake.reply = lambda c, b: (403, error("browser_url_blocked"))
        self.failure(op, args={"url": "http://192.168.1.1:8080/admin"})
        self.failure(op, args={"url": "http://192.168.1.1:8080/admin"})
        self.assertEqual([(n["code"], n["host"], n["message"]) for n in self.notices(op)], [
            ("browser_busy", "item.example.com", browser.BUSY_MESSAGE),
            ("browser_busy", "", browser.BUSY_MESSAGE),
            ("browser_url_blocked", "192.168.1.1", "这个网址不允许 AI 打开"),
            ("browser_url_blocked", "192.168.1.1", "这个网址不允许 AI 打开")])

    def test_other_failures_and_plain_results_write_no_notice(self):
        op = self.running()
        self.run_tool(op)
        self.fake.reply = lambda c, b: (504, error("browser_timeout"))
        self.failure(op)
        self.assertEqual(self.notices(op), [])

    def test_notice_host(self):
        for url, host in (("https://A.Example.com:8443/x", "a.example.com"), ("https://中国.cn/", "xn--fiqs8s.cn"),
                ("https://evil.example.com\\@good.example.com/", "evil.example.com"), ("https://evil.example.com\\good", "evil.example.com"),
                ("https://u:p@example.com/", ""), ("example.com/path", ""), ("https://a b.com/", ""), ("https://[", ""), (None, "")):
            self.assertEqual(browser._notice_host(url), host, url)

    def test_stopped_operation_gets_no_notice(self):
        op = self.running()

        def reply(command, body):
            return 403, error("browser_url_blocked")
        self.fake.reply = reply
        real = browser_bridge.call
        for failing in (True, False):
            if not failing:
                self.reply_page(needsLogin=True)
            PiOperation.objects.filter(pk=op.pk).update(cancel_requested=False)

            def call(*args, **kwargs):
                try:
                    return real(*args, **kwargs)
                finally:
                    PiOperation.objects.filter(pk=op.pk).update(cancel_requested=True)
            with patch.object(browser_bridge, "call", side_effect=call), \
                    self.assertRaises(AiError if failing else service.PiWorkCanceled):
                self.run_tool(op)
        self.assertEqual(self.notices(op), [])

    def test_failing_to_write_the_notice_does_not_freeze(self):
        op = self.running()
        self.reply_page(needsLogin=True)
        with patch.object(service, "event", side_effect=RuntimeError("事件写入失败")):
            envelope, _, _ = gateway._tool({"name": "browser_open", "args": {"url": "https://a.example.com"},
                "requestId": "req-notice"}, op, self.admin)
            self.fake.reply = lambda c, b: (403, error("browser_url_blocked"))
            self.failure(op)
        self.assertEqual(envelope["details"]["error"]["code"], "browser_unavailable")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "running")
        self.assertEqual(self.notices(op), [])

    def test_codex_mcp_writes_the_same_notice(self):
        op = self.running()
        self.reply_page(needsLogin=True)
        payload = {"mcp": {"method": "tools/call", "params": {"name": "browser_open",
            "arguments": {"url": "https://item.example.com/"}}}, "requestId": "req-mcp-notice", "admission": None}
        with patch.object(pi_native, "authorize", return_value=None):
            result, _, _ = pi_codex.mcp(payload, op, self.admin)
        self.assertFalse(result["json"]["isError"])
        self.assertEqual([n["code"] for n in self.notices(op)], ["browser_needs_login"])

    def test_notice_is_written_under_the_mutation_and_the_session_lock(self):
        op = self.running()
        self.reply_page(needsLogin=True)
        locks, real_event, real_session = [], service.event, service.get_session

        def event(session, kind, data, operation=None):
            self.assertGreater(policy._mutation_depth.get(), 0)
            return real_event(session, kind, data, operation)

        def get_session(session_id, principal, *, lock=False):
            locks.append((lock, policy._mutation_depth.get() > 0))
            return real_session(session_id, principal, lock=lock)
        with patch.object(service, "event", side_effect=event), patch.object(service, "get_session", side_effect=get_session):
            self.run_tool(op)
        self.assertIn((True, True), locks)

    def test_show_with_host_is_validated_passed_on_and_audited(self):
        self.status_reply()
        shown = self.call(self.PATH, {"action": "show", "host": "Item.Example.com"}, principal=self.admin)
        self.assertEqual(shown.status_code, 200, shown.content)
        self.assertEqual(self.fake.requests[0]["command"], "show")
        self.assertEqual(self.fake.requests[0]["params"], {"host": "item.example.com"})
        self.assertEqual({json.loads(row.arguments_json)["host"] for row in self.audits("browser_settings")},
            {"item.example.com"})
        self.fake.requests.clear()
        for host in ("", None, 7, "jd", "jd.com.", "jd.com:443", "jd.com/x", "u@jd.com", "https://jd.com", "127.0.0.1",
                "0x7f.0.0.1", "[::1]", "localhost", "nas.local", "a.internal", "a.test", "中国.cn", "a b.com", "jd.com\n",
                "a" * 64 + ".com"):
            self.assertEqual(self.call(self.PATH, {"action": "show", "host": host}, principal=self.admin).status_code, 400,
                repr(host))
        self.assertEqual(self.call(self.PATH, {"enabled": True, "host": "jd.com"}, method="PATCH",
            principal=self.admin).status_code, 400)
        self.assertEqual(self.fake.requests, [])

    # ---- settings endpoint ---------------------------------------------------
    PATH = "/api/ai/browser-settings"

    def status_reply(self, **values):
        state = {"enabled": True, "running": False, "busy": False, "tabs": [], **values}
        self.fake.reply = lambda c, b: (200, {"ok": True, "result": state})

    def test_settings_get_patch_and_show(self):
        self.status_reply()
        read = self.call(self.PATH, method="GET", principal=self.admin)
        self.assertEqual(read.json(), {"configured": True, "reachable": True, "enabled": True, "running": False, "busy": False})
        saved = self.call(self.PATH, {"enabled": False}, method="PATCH", principal=self.admin)
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(self.fake.requests[-1]["command"], "set_enabled")
        self.assertEqual(self.fake.requests[-1]["params"], {"enabled": False})
        shown = self.call(self.PATH, {"action": "show"}, method="POST", principal=self.admin)
        self.assertEqual(shown.status_code, 200, shown.content)
        self.assertEqual([r["command"] for r in self.fake.requests[-2:]], ["show", "status"])
        rows = self.audits("browser_settings")
        self.assertEqual(sorted(row.status for row in rows), ["started", "started", "succeeded", "succeeded"])
        with override_settings(DJANGO_PROCESS_ROLE="ai_reader"), patch("ai_assistant.views.authority"):
            self.assertEqual(self.call(self.PATH, method="GET", principal=self.admin).status_code, 200)

    def test_settings_unreachable_unconfigured_and_failed_write(self):
        with patch.dict("os.environ", {"TERUISI_AI_BROWSER_URL": "http://127.0.0.1:1"}):
            read = self.call(self.PATH, method="GET", principal=self.admin)
            self.assertEqual((read.status_code, read.json()["configured"], read.json()["reachable"]), (200, True, False))
            failed = self.call(self.PATH, {"enabled": True}, method="PATCH", principal=self.admin, request_id="settings-failed")
            self.assertEqual((failed.status_code, failed.json()["code"]), (503, "browser_unavailable"))
        with patch.dict("os.environ", {"TERUISI_AI_BROWSER_URL": ""}):
            self.assertFalse(self.call(self.PATH, method="GET", principal=self.admin).json()["configured"])
        from .control_models import AiWriteReceipt
        self.assertEqual(AiWriteReceipt.objects.get(request_id="settings-failed").status, "completed")
        self.assertIn("failed", [row.status for row in self.audits("browser_settings")])

    def test_settings_strict_bodies_and_unscoped_admin_only(self):
        self.status_reply()
        for method, body in (("PATCH", {}), ("PATCH", {"enabled": 1}), ("PATCH", {"enabled": True, "x": 1}),
                ("POST", {"action": "hide"}), ("POST", {"enabled": True})):
            self.assertEqual(self.call(self.PATH, body, method=method, principal=self.admin).status_code, 400, body)
        for actor in (self.operator, self.scoped_admin):
            for method, body in (("GET", None), ("PATCH", {"enabled": True}), ("POST", {"action": "show"})):
                self.assertEqual(self.call(self.PATH, body, method=method, principal=actor).status_code, 403)
        self.assertEqual(self.fake.requests, [])
