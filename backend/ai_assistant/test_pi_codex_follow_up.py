"""Batch 2 item 6 (user decision, queued follow-up A): a message sent while
a Codex session's operation is still active is queued instead of rejected
with pi_operation_active, and is automatically started as the next round
once the running operation settles. Covers pi_service._queue_codex_follow_up/
take_codex_follow_up and pi_worker._resume_codex_follow_up end to end
through the real perform()/complete() worker path (mocked transport only,
no Docker/provider calls) -- kept in its own file, same rationale as
test_pi_worker_stop_clear_queue.py, to avoid overlapping other in-flight
branches in test_pi_codex.py/test_pi_runtime.py.
"""
import secrets
from unittest.mock import patch

from django.test import override_settings

from . import pi_service as service, pi_worker as worker
from . import test_pi_runtime as runtime_fixture
from .pi_models import PiOperation, PiSession
from .policy import AiError, canonical, mutation


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexFollowUpQueueTests(runtime_fixture.PiRuntimeTests):
    """pi_service.prompt()'s queuing decision alone -- no worker involved."""

    def codex_session(self, **kwargs):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        return self.session(engine="codex", **kwargs)

    def test_message_while_active_is_queued_not_rejected(self):
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        self.assertFalse(first.get("queued"))
        second = service.prompt(session_id, {"clientRequestId": "p-2", "message": "第二轮"}, self.owner)
        self.assertTrue(second["queued"])
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)  # no second operation yet

    def test_second_queued_message_replaces_the_first(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息A"}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-3", "message": "排队消息B"}, self.owner)
        session = PiSession.objects.get(pk=session_id)
        queued = service.take_codex_follow_up(session)
        self.assertEqual(queued["payload"]["message"], "排队消息B")
        # Popped: a second take returns nothing left to replay.
        self.assertIsNone(service.take_codex_follow_up(PiSession.objects.get(pk=session_id)))

    def test_pi_session_active_still_rejects_with_pi_operation_active(self):
        # Zero-regression: a Pi (non-Codex) session keeps the original
        # reject-outright behavior; nothing is ever queued for it.
        session_id = self.session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮"}, self.owner)
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-2", "message": "第二轮"}, self.owner)
        self.assertEqual(caught.exception.code, "pi_operation_active")
        self.assertIsNone(service.take_codex_follow_up(PiSession.objects.get(pk=session_id)))

    def test_take_codex_follow_up_discards_entry_from_a_stale_generation(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        with mutation():
            PiSession.objects.filter(pk=session_id).update(generation=PiSession.objects.get(pk=session_id).generation + 1)
        self.assertIsNone(service.take_codex_follow_up(PiSession.objects.get(pk=session_id)))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexFollowUpWorkerResumeTests(runtime_fixture.PiRuntimeTests):
    """pi_worker._resume_codex_follow_up through the real perform()/complete()
    path -- transport mocked, everything else (gateway admission, principal
    checks, event recording) runs for real."""

    def setUp(self):
        super().setUp()
        # runner_dispatch() encrypts every dispatch response at rest
        # (pi_worker.py's own runner_dispatch); a real-shaped key is needed
        # the same way test_pi_codex.py's CodexModelRelayTests already sets
        # one up for any test that reaches a completed dispatch.
        key_patcher = patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-codex-follow-up-test-key-0123456789"})
        key_patcher.start()
        self.addCleanup(key_patcher.stop)

    def codex_session(self, **kwargs):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        return self.session(engine="codex", **kwargs)

    def _settle(self, op, *, terminal_status="settled"):
        """Drives perform() for a Codex prompt operation through create ->
        prompt -> a terminal state poll, exactly mirroring
        test_pi_worker_stop_clear_queue.py's driver shape but completing
        normally instead of aborting."""
        commands = []

        def transport(request, **kwargs):
            command = request["command"]
            commands.append(command)
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            if command == "prompt":
                return {"status": "running", "state": {"pendingGatewayRequests": []}}
            if command == "ack":
                return {}
            self.assertEqual(command, "state")
            return {"status": terminal_status,
                "events": [{**worker.identity(op), "eventSeq": 1, "type": "agent_settled"}],
                "files": [], "filesCollected": True,
                "terminalReceipt": {"operationId": op.id, "status": terminal_status, "eventSeq": 1, "files": []}}

        with patch.object(worker, "heartbeat"), patch.object(worker, "bridge"), \
                patch("ai_assistant.pi_transport.command", side_effect=transport):
            worker.perform(op)
        return commands

    def test_queued_follow_up_starts_automatically_once_operation_settles(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        queued = service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队的第二轮"}, self.owner)
        self.assertTrue(queued["queued"])
        self._settle(op)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "succeeded")
        session = PiSession.objects.get(pk=session_id)
        # A brand-new operation has been started for the queued message,
        # distinct from the one that just settled, carrying the queued text.
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 2)
        second_op = PiOperation.objects.filter(session_id=session_id).exclude(pk=op.pk).get()
        self.assertEqual(session.active_operation_id, second_op.id)
        self.assertIn("排队的第二轮", second_op.payload_json)

    def test_no_queued_message_does_not_start_a_second_operation(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "仅此一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        self._settle(op)
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)
        self.assertEqual(PiSession.objects.get(pk=session_id).active_operation_id, "")

    def test_pi_session_settlement_never_consults_the_follow_up_queue(self):
        # Zero-regression for Pi: _resume_codex_follow_up must never even be
        # attempted for a non-Codex operation settling.
        session_id = self.session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "Pi 任务"}, self.owner)
        op = worker.claim()
        with patch.object(worker, "_resume_codex_follow_up") as resume:
            self._settle(op)
        resume.assert_not_called()

    def test_frozen_session_drops_queued_follow_up_and_records_notice(self):
        # A session freeze that lands exactly between the triggering
        # operation settling and the follow-up resume attempt is a narrow
        # race (principal_for(), which both perform()'s own polling loop
        # and complete() already call on every pass, would itself reject
        # mid-flight if the session were frozen any earlier) -- tested here
        # as a unit on _resume_codex_follow_up directly, with a normal
        # settle first, matching that real ordering.
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "冻结前排队的消息"}, self.owner)
        # perform() would otherwise resume the follow-up automatically as
        # soon as this settles (the session is not frozen yet at that
        # point) -- suppressed here so the freeze can land in the gap
        # between settling and the resume attempt, then triggered once by
        # hand below, matching the real ordering this is a regression test
        # for.
        with patch.object(worker, "_resume_codex_follow_up"):
            self._settle(op)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "succeeded")
        with mutation():
            PiSession.objects.filter(pk=session_id).update(status="frozen")
        worker._resume_codex_follow_up(PiOperation.objects.get(pk=op.pk))
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)  # no second round started
        items = service.events(session_id, {"after": "0"}, self.owner)["items"]
        # A frozen session's events() returns an empty, "已隔离会话" view
        # (pi_service.events' own existing frozen branch) -- the notice was
        # still written (not silently skipped), just not visible through
        # this read path once frozen; confirmed by reading PiEvent directly.
        from .pi_models import PiEvent
        notices = [e for e in PiEvent.objects.filter(session_id=session_id, event_type="notice")]
        self.assertTrue(notices, "expected a notice event to be recorded for the dropped follow-up")
        self.assertIn("排队消息已丢弃", notices[0].data_json)

    def test_resume_failure_is_swallowed_and_does_not_fail_the_settled_operation(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "会导致异常的排队消息"}, self.owner)
        with patch.object(service, "take_codex_follow_up", side_effect=RuntimeError("synthetic failure")):
            self._settle(op)
        # The already-completed operation's own worker pass must still have
        # succeeded even though the follow-up resume attempt raised.
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "succeeded")
