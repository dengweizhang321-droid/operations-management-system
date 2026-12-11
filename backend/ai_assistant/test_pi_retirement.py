"""Read-only retirement of Pi sessions whose execution host was replaced.

Synthetic only: no Runner, Docker, model or production call.
"""
import base64
import json
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone
from sales.auth import Principal
from access_control.models import AppUser

from . import test_pi_runtime as runtime_tests
from . import pi_retirement, pi_service as service, pi_workspace as workspace
from .pi_models import PiDispatch, PiEvent, PiOperation, PiSession
from .policy import AiError, mutation


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiRetirementTests(runtime_tests.PiRuntimeTests):

    def legacy(self, op_status="succeeded", session_status="idle", title="志高旗舰店近30天分析"):
        """A finished legacy session with one prompt, one event stream and one file."""
        result = self.prompt()
        session_id, op_id = result["session"]["id"], result["operation"]["id"]
        service.rename_session(session_id, {"title": title}, self.owner)
        data = base64.b64encode("品类,销售额\n直饮机,100\n".encode()).decode()
        file_id = service.upload(session_id, {"clientRequestId": "f-1", "fileName": "分析.csv", "mimeType": "text/csv",
                                              "base64": data}, self.owner)["file"]["id"]
        with mutation():
            PiOperation.objects.filter(id=op_id).update(status=op_status)
            active = op_id if op_status == "unknown" else ""
            PiSession.objects.filter(pk=session_id).update(status=session_status, active_operation_id=active)
        return session_id, op_id, file_id, data

    def retire_all(self, request_id="retire-1"):
        cutoff = timezone.now()
        count = pi_retirement.observation(cutoff)["candidateCount"]
        return pi_retirement.retire(cutoff, request_id=request_id, confirm_count=count, host="windows-wsl")

    # -- observation -----------------------------------------------------------------

    def test_observation_writes_nothing(self):
        self.legacy()
        before = (PiSession.objects.filter(status="frozen").count(), PiEvent.objects.count())
        result = pi_retirement.observation(timezone.now())
        self.assertEqual(result["candidateCount"], 1)
        self.assertEqual(result["byStatus"], {"idle": 1})
        self.assertEqual(before, (PiSession.objects.filter(status="frozen").count(), PiEvent.objects.count()))

    # -- retirement keeps history readable ---------------------------------------------

    def test_retired_session_history_and_files_stay_readable(self):
        session_id, op_id, file_id, data = self.legacy()
        events_before = service.events(session_id, {}, self.owner)["items"]
        self.retire_all()
        row = PiSession.objects.get(pk=session_id)
        self.assertEqual(row.status, "frozen")
        detail = service.detail(session_id, self.owner)
        self.assertTrue(detail["session"]["retired"])
        self.assertEqual(detail["session"]["title"], "志高旗舰店近30天分析")
        self.assertEqual([op["id"] for op in detail["operations"]], [op_id])
        self.assertEqual([f["id"] for f in detail["files"]], [file_id])
        events = service.events(session_id, {}, self.owner)
        self.assertTrue(events["session"]["retired"])
        self.assertEqual([e["eventSeq"] for e in events["items"]][:len(events_before)], [e["eventSeq"] for e in events_before])
        self.assertEqual(events["items"][-1]["type"], pi_retirement.RETIRED_EVENT)
        self.assertEqual(service.download(file_id, self.owner, content=True)["base64"], data)
        listed = service.listing({}, self.owner)["items"][0]
        self.assertTrue(listed["retired"])
        self.assertEqual(listed["title"], "志高旗舰店近30天分析")
        self.assertEqual(listed["latestOperationStatus"], "succeeded")

    def test_retirement_never_queues_dispose_or_rewrites_unknown_outcomes(self):
        session_id, op_id, _, _ = self.legacy(op_status="unknown", session_status="unknown")
        dispatches = PiDispatch.objects.count()
        self.retire_all()
        self.assertEqual(PiDispatch.objects.count(), dispatches)
        self.assertFalse(PiDispatch.objects.filter(kind="control:freeze").exists())
        self.assertEqual(PiOperation.objects.get(pk=op_id).status, "unknown")
        marker = json.loads(PiEvent.objects.get(session_id=session_id, event_type=pi_retirement.RETIRED_EVENT).data_json)
        self.assertEqual(marker, {"reason": "host_retired", "host": "windows-wsl", "requestId": "retire-1",
                                  "previousStatus": "unknown"})

    # -- every write path stays closed -------------------------------------------------

    def test_retired_session_refuses_writes(self):
        session_id, _, _, _ = self.legacy()
        self.retire_all()
        with self.assertRaises(AiError):
            service.prompt(session_id, {"clientRequestId": "prompt-2", "message": "继续"}, self.owner)
        data = base64.b64encode(b"x").decode()
        with self.assertRaises(AiError):
            service.upload(session_id, {"clientRequestId": "f-2", "fileName": "b.txt", "mimeType": "text/plain", "base64": data}, self.owner)
        with self.assertRaises(AiError):
            service.rename_session(session_id, {"title": "新标题"}, self.owner)
        with self.assertRaises(AiError) as caught:
            workspace.close_codex_session(session_id, self.owner)
        self.assertEqual(caught.exception.code, "pi_environment_retired")
        with self.assertRaises(AiError) as caught:
            workspace.control(session_id, {"command": "pause", "clientRequestId": "w-1"}, self.owner)
        self.assertEqual(caught.exception.code, "pi_environment_retired")
        # The prompt above must not have revived the session into a new generation.
        row = PiSession.objects.get(pk=session_id)
        self.assertEqual((row.status, row.generation, row.title), ("frozen", 1, "志高旗舰店近30天分析"))
        self.assertFalse(PiDispatch.objects.filter(kind="control:freeze").exists())

    def test_http_writes_are_refused_centrally_but_settling_business_commands_pass(self):
        session_id, _, _, _ = self.legacy()
        self.retire_all()
        for name, payload in [("messages", {"clientRequestId": "p", "message": "x"}), ("abort", {"clientRequestId": "a"}),
                              ("workspace", {"command": "pause", "clientRequestId": "w"}),
                              ("business-actions", {"command": "confirm", "clientRequestId": "b", "actionId": "x"})]:
            with self.assertRaises(AiError) as caught:
                pi_retirement.refuse_write(session_id, self.owner, name=name, payload=payload)
            self.assertEqual(caught.exception.code, "pi_environment_retired", name)
        for command in ("cancel", "reconcile"):
            pi_retirement.refuse_write(session_id, self.owner, name="business-actions",
                                       payload={"command": command, "clientRequestId": "b", "actionId": "x"})
        # Through the real signed HTTP entry: refused with the retirement code,
        # and the session is not revived.
        response = self.call(f"/api/ai/pi/sessions/{session_id}/messages", {"clientRequestId": "p-http", "message": "继续"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("pi_environment_retired", response.content.decode())
        response = self.call(f"/api/ai/pi/sessions/{session_id}", method="GET")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["session"]["retired"])
        self.assertEqual(PiSession.objects.get(pk=session_id).generation, 1)

    # -- the read exception is narrow ------------------------------------------------

    def test_changed_scope_keeps_retired_session_hidden(self):
        session_id, _, file_id, _ = self.legacy()
        self.retire_all()
        narrower = {"warehouses": [], "channels": [], "platforms": ["京东"]}
        AppUser.objects.filter(email=self.owner.email).update(scope=narrower)
        actor = Principal(self.owner.email, "owner", self.owner.role, narrower)
        detail = service.detail(session_id, actor)
        self.assertEqual(detail["session"]["title"], "已隔离会话")
        self.assertNotIn("retired", detail["session"])
        self.assertEqual(detail["operations"], [])
        self.assertEqual(service.events(session_id, {}, actor)["items"], [])
        with self.assertRaises(AiError):
            service.download(file_id, actor, content=True)

    def test_other_account_cannot_read_retired_session(self):
        session_id, _, file_id, _ = self.legacy()
        self.retire_all()
        with self.assertRaises(AiError):
            service.detail(session_id, self.other)
        with self.assertRaises(AiError):
            service.download(file_id, self.other, content=True)

    def test_ordinary_frozen_session_stays_hidden(self):
        session_id, _, file_id, _ = self.legacy()
        with mutation():
            service._freeze(PiSession.objects.select_for_update().get(pk=session_id), reason="maintenance_quarantine")
        self.assertEqual(service.detail(session_id, self.owner)["session"]["title"], "已隔离会话")
        self.assertEqual(service.events(session_id, {}, self.owner)["items"], [])
        with self.assertRaises(AiError):
            service.download(file_id, self.owner, content=True)

    def test_already_frozen_legacy_session_becomes_readable_once_retired(self):
        session_id, _, file_id, data = self.legacy()
        with mutation():
            service._freeze(PiSession.objects.select_for_update().get(pk=session_id), reason="codex_session_closed")
        self.retire_all()
        self.assertTrue(service.detail(session_id, self.owner)["session"]["retired"])
        self.assertEqual(service.download(file_id, self.owner, content=True)["base64"], data)

    # -- apply guards ------------------------------------------------------------------

    def test_count_mismatch_changes_nothing(self):
        session_id, _, _, _ = self.legacy()
        with self.assertRaises(AiError) as caught:
            pi_retirement.retire(timezone.now(), request_id="retire-1", confirm_count=2, host="windows-wsl")
        self.assertEqual(caught.exception.code, "pi_retire_count_mismatch")
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "idle")
        self.assertFalse(PiEvent.objects.filter(event_type=pi_retirement.RETIRED_EVENT).exists())

    def test_live_operation_blocks_the_whole_batch(self):
        self.legacy()
        self.prompt()  # a second session whose operation is still queued
        cutoff = timezone.now()
        with self.assertRaises(AiError) as caught:
            pi_retirement.retire(cutoff, request_id="retire-1", confirm_count=2, host="windows-wsl")
        self.assertEqual(caught.exception.code, "pi_retire_live_operation")
        self.assertFalse(PiEvent.objects.filter(event_type=pi_retirement.RETIRED_EVENT).exists())

    def test_sessions_after_cutoff_are_untouched_and_reapply_is_idempotent(self):
        old_id, _, _, _ = self.legacy()
        cutoff = timezone.now()
        new_id = self.session()
        self.assertEqual(pi_retirement.retire(cutoff, request_id="retire-1", confirm_count=1, host="windows-wsl")["retired"], 1)
        self.assertEqual(PiSession.objects.get(pk=new_id).status, "idle")
        self.assertEqual(pi_retirement.observation(cutoff)["candidateCount"], 0)
        self.assertEqual(pi_retirement.retire(cutoff, request_id="retire-2", confirm_count=0, host="windows-wsl")["retired"], 0)
        self.assertEqual(PiEvent.objects.filter(session_id=old_id, event_type=pi_retirement.RETIRED_EVENT).count(), 1)

    def test_future_cutoff_is_refused(self):
        with self.assertRaises(AiError):
            pi_retirement.retire(timezone.now() + timezone.timedelta(days=1), request_id="r", confirm_count=0, host="windows-wsl")

    # -- command -----------------------------------------------------------------------

    def test_command_observes_by_default_and_applies_with_confirmation(self):
        session_id, _, _, _ = self.legacy()
        cutoff = timezone.now().isoformat()
        out = StringIO()
        call_command("pi_retire_host_sessions", "--created-before", cutoff, stdout=out)
        observed = json.loads(out.getvalue())
        self.assertEqual(observed["candidateCount"], 1)
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "idle")
        with self.assertRaises(CommandError):
            call_command("pi_retire_host_sessions", "--created-before", cutoff, "--apply", stdout=StringIO())
        out = StringIO()
        call_command("pi_retire_host_sessions", "--created-before", cutoff, "--apply", "--request-id", "retire-1",
                     "--confirm-count", "1", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["retired"], 1)
        with self.assertRaises(CommandError):
            call_command("pi_retire_host_sessions", "--created-before", "2026-12-11", stdout=StringIO())
