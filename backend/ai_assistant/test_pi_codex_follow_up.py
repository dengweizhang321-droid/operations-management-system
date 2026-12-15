"""Batch 2 item 6 (user decision, queued follow-up A): a message sent while
a Codex session's operation is still active is queued instead of rejected
with pi_operation_active, and is automatically started as the next round
once the running operation settles -- but only when that operation actually
succeeds. Every other outcome (canceled, failed, frozen/unknown) discards
the queued message instead, with a visible notice (second review item S1/
user decision). Covers pi_service._queue_codex_follow_up/take_codex_follow_up/
discard_codex_follow_up and pi_worker._settle_codex_follow_up end to end
through the real perform()/complete() worker path (mocked transport only,
no Docker/provider calls) -- kept in its own file, same rationale as
test_pi_worker_stop_clear_queue.py, to avoid overlapping other in-flight
branches in test_pi_codex.py/test_pi_runtime.py.
"""
import secrets
from unittest.mock import patch

from django.test import override_settings

from . import pi_service as service, pi_worker as worker, pi_gateway as gateway
from . import test_pi_runtime as runtime_fixture
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, mutation


def assert_consumed(case, operation):
    # The production role cannot delete or rebind the original dispatch.
    # A completed receipt has no readable message and cannot be replayed.
    row = PiDispatch.objects.get(operation=operation, kind=service.CODEX_FOLLOW_UP_DISPATCH_KIND)
    case.assertEqual((row.status, row.response_json), ("completed", "{}"))
    case.assertIsNotNone(row.completed_at)
    case.assertIsNone(service.take_codex_follow_up(operation))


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

    def test_queued_entry_is_stored_as_a_pidispatch_not_workspace_state(self):
        # Second review (S2): PiWorkspace.state_json is wholesale-overwritten
        # by pi_workspace.ingest() on every ordinary workspace poll, so a
        # queued entry stored there would be silently wiped by the next
        # poll. Pinned here as a storage-location regression guard: the
        # queued entry must be a PiDispatch row, never anything written to
        # PiWorkspace.state_json at all.
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        row = PiDispatch.objects.get(operation_id=first["operation"]["id"], kind=service.CODEX_FOLLOW_UP_DISPATCH_KIND,
            request_id=service.CODEX_FOLLOW_UP_REQUEST_ID)
        self.assertIn("排队消息", row.response_json)
        from .pi_models import PiWorkspace
        workspace = PiWorkspace.objects.filter(session_id=session_id).first()
        if workspace:
            self.assertNotIn("排队消息", workspace.state_json)
            self.assertNotIn("pendingCodexFollowUp", workspace.state_json)

    def test_queued_entry_survives_a_workspace_ingest_that_would_have_wiped_state_json(self):
        # Second review (S2) end-to-end: simulates the exact routine
        # condition that wiped the old state_json-based queue -- an
        # ordinary workspace poll reporting any workspace/pendingUi shape --
        # and proves the queued PiDispatch row is completely unaffected.
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        from . import pi_workspace
        pi_workspace.ingest(PiSession.objects.get(pk=session_id), pi_workspace._workspace(PiSession.objects.get(pk=session_id)), op,
            {"workspace": {"terminals": [], "pendingUi": [], "controls": []}})
        row = PiDispatch.objects.filter(operation_id=op.id, kind=service.CODEX_FOLLOW_UP_DISPATCH_KIND,
            request_id=service.CODEX_FOLLOW_UP_REQUEST_ID).first()
        self.assertIsNotNone(row, "queued follow-up must survive a routine workspace ingest")
        self.assertIn("排队消息", row.response_json)

    def test_edit_cancel_and_requeue_reject_stale_tabs(self):
        sid = self.codex_session()
        service.prompt(sid, {"clientRequestId": "primary", "message": "开始", "modelId": self.model.id}, self.owner)
        old = service.prompt(sid, {"clientRequestId": "follow", "message": "原文"}, self.owner)["queuedFollowUp"]
        new = service.edit_follow_up(sid, {"action": "replace", "message": "修订", "version": old["version"]},
                                     self.owner)["queuedFollowUp"]
        self.assertNotEqual(old["version"], new["version"])
        with self.assertRaises(AiError) as stale:
            service.edit_follow_up(sid, {"action": "cancel", "version": old["version"]}, self.owner)
        self.assertEqual(stale.exception.code, "conflict")
        self.assertEqual(service.detail(sid, self.owner)["queuedFollowUp"]["message"], "修订")
        self.assertIsNone(service.edit_follow_up(sid, {"action": "cancel", "version": new["version"]},
                                                 self.owner)["queuedFollowUp"])
        again = service.prompt(sid, {"clientRequestId": "again", "message": "重新排队"}, self.owner)
        self.assertFalse(again["replaced"])
        self.assertEqual(again["queuedFollowUp"]["message"], "重新排队")

    def test_retried_post_cannot_revive_a_canceled_or_replaced_message(self):
        sid = self.codex_session()
        service.prompt(sid, {"clientRequestId": "root", "message": "起始", "modelId": self.model.id}, self.owner)
        first = {"clientRequestId": "one", "message": "一"}
        second = {"clientRequestId": "two", "message": "二"}
        current = service.prompt(sid, first, self.owner)["queuedFollowUp"]
        retry = service.prompt(sid, first, self.owner)
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["queuedFollowUp"], current)
        with self.assertRaises(AiError):
            service.prompt(sid, {**first, "message": "新内容"}, self.owner)
        newer = service.prompt(sid, {**second, "queueVersion": current["version"]}, self.owner)["queuedFollowUp"]
        service.edit_follow_up(sid, {"action": "cancel", "version": newer["version"]}, self.owner)
        for old in (first, second):
            with self.assertRaises(AiError) as err:
                service.prompt(sid, old, self.owner)
            self.assertEqual(err.exception.code, "conflict")
        self.assertIsNone(service.detail(sid, self.owner)["queuedFollowUp"])
        service.abort(sid, {"clientRequestId": "stop"}, self.owner)
        with self.assertRaises(AiError):
            service.prompt(sid, first, self.owner)
        self.assertEqual(PiOperation.objects.filter(session_id=sid).count(), 1)

    def test_queue_checks_files_and_environment_before_acceptance(self):
        sid = self.codex_session()
        service.prompt(sid, {"clientRequestId": "root", "message": "起始", "modelId": self.model.id}, self.owner)
        for changes in ({"fileIds": ["no-such-file"]}, {"shopSelection": {"platform": "京东", "shop": "新店"}}):
            with self.assertRaises(AiError):
                service.prompt(sid, {"clientRequestId": "follow", "message": "测试", **changes}, self.owner)
        self.assertIsNone(service.detail(sid, self.owner)["queuedFollowUp"])

    def test_abort_binds_request_to_original_turn_and_does_not_stop_next(self):
        sid = self.codex_session()
        first = service.prompt(sid, {"clientRequestId": "first", "message": "起始", "modelId": self.model.id},
                               self.owner)["operation"]["id"]
        stop = {"clientRequestId": "stop", "operationId": first}
        service.abort(sid, stop, self.owner)
        second = service.prompt(sid, {"clientRequestId": "second", "message": "继续", "modelId": self.model.id},
                                self.owner)["operation"]["id"]
        with patch("ai_assistant.pi_native.cancel_tree") as cancel_tree:
            replay = service.abort(sid, stop, self.owner)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["operation"]["id"], first)
            for invalid in ({**stop, "operationId": second}, {**stop, "clientRequestId": "late"}):
                with self.assertRaises(AiError) as stale:
                    service.abort(sid, invalid, self.owner)
                self.assertEqual(stale.exception.code, "conflict")
            cancel_tree.assert_not_called()
        self.assertEqual(PiOperation.objects.get(pk=second).status, "queued")
        self.assertEqual(service.abort(sid, {"clientRequestId": "legacy"}, self.owner)["operation"]["id"], second)

    def test_stop_immediately_retires_the_running_turn_queue(self):
        sid = self.codex_session()
        service.prompt(sid, {"clientRequestId": "root", "message": "起始", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        follow = {"clientRequestId": "follow", "message": "排队"}
        item = service.prompt(sid, follow, self.owner)["queuedFollowUp"]
        service.abort(sid, {"clientRequestId": "stop", "operationId": op.pk}, self.owner)
        assert_consumed(self, op)
        self.assertIsNone(service.detail(sid, self.owner)["queuedFollowUp"])
        with self.assertRaises(AiError):
            service.edit_follow_up(sid, {"action": "replace", "message": "修改", "version": item["version"]}, self.owner)
        with self.assertRaises(AiError):
            service.prompt(sid, follow, self.owner)

    def test_second_queued_message_replaces_the_first(self):
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        second = service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息A"}, self.owner)
        replacement = {"clientRequestId": "p-3", "message": "排队消息B"}
        with self.assertRaises(AiError) as missing_version:
            service.prompt(session_id, replacement, self.owner)
        self.assertEqual(missing_version.exception.code, "conflict")
        third = service.prompt(session_id, {**replacement, "queueVersion": second["queuedFollowUp"]["version"]}, self.owner)
        # Suggestion item (2026-12-07 review): "replaced" lets the frontend
        # show "已替换上一条排队消息" instead of a generic "已排队" -- False
        # only for the first-ever queue attempt behind this operation, True
        # for every subsequent one that overwrites it.
        self.assertFalse(second["replaced"])
        self.assertTrue(third["replaced"])
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        # Exactly one dispatch row for this operation, never two.
        self.assertEqual(PiDispatch.objects.filter(operation=op, kind=service.CODEX_FOLLOW_UP_DISPATCH_KIND).count(), 1)
        queued = service.take_codex_follow_up(op)
        self.assertEqual(queued["payload"]["message"], "排队消息B")
        self.assertEqual(queued["clientRequestId"], "p-3")
        # The stored entry no longer carries scope/shopSelection (suggestion
        # item: they were unused dead data -- _settle_codex_follow_up only
        # ever reads "payload"/"clientRequestId").
        self.assertNotIn("scope", queued)
        self.assertNotIn("shopSelection", queued)
        # Popped: a second take returns nothing left to replay.
        self.assertIsNone(service.take_codex_follow_up(PiOperation.objects.get(pk=op.pk)))

    def test_pi_session_active_still_rejects_with_pi_operation_active(self):
        # Zero-regression: a Pi (non-Codex) session keeps the original
        # reject-outright behavior; nothing is ever queued for it.
        session_id = self.session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮"}, self.owner)
        with self.assertRaises(AiError) as caught:
            service.prompt(session_id, {"clientRequestId": "p-2", "message": "第二轮"}, self.owner)
        self.assertEqual(caught.exception.code, "pi_operation_active")
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        self.assertIsNone(service.take_codex_follow_up(op))

    def test_take_codex_follow_up_scoped_to_the_exact_operation_it_was_queued_behind(self):
        # A queued entry attached to operation A is never visible through
        # operation B, even on the same session -- replaces the old
        # generation-based staleness check (no longer needed: a generation
        # rotation always means a *different* operation, which this
        # operation-scoped lookup naturally never matches).
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        with mutation():
            op = PiOperation.objects.select_for_update().get(pk=first["operation"]["id"])
            op.status = "succeeded"
            op.save()
            session = PiSession.objects.select_for_update().get(pk=session_id)
            session.status, session.active_operation_id = "idle", ""
            session.save()
        # A brand-new, unrelated operation on the same session must never
        # see the queue entry that belongs to the first one.
        other = service.prompt(session_id, {"clientRequestId": "p-other", "message": "另一轮"}, self.owner)
        other_op = PiOperation.objects.get(pk=other["operation"]["id"])
        self.assertIsNone(service.take_codex_follow_up(other_op))
        # The original operation's own entry is still there, untouched.
        self.assertIsNotNone(service.take_codex_follow_up(PiOperation.objects.get(pk=first["operation"]["id"])))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexFollowUpWorkerResumeTests(runtime_fixture.PiRuntimeTests):
    """pi_worker._settle_codex_follow_up through the real perform()/complete()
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

    def test_resumed_operation_carries_the_original_clientrequestid_not_a_freshly_minted_one(self):
        # First-review fix (S1): the frontend's pending-request ledger
        # (app/ai-pi-agent-view.tsx's reconcilePiPending) can only ever
        # clear a pending entry by matching the exact clientRequestId it
        # generated for the original POST against a PiOperation.
        # client_request_id it later observes -- minting a fresh uid() here
        # instead left that pending entry (and the composer it locks)
        # permanently stuck. The resumed operation's own client_request_id
        # must be exactly the one the original queuing POST carried.
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        service.prompt(session_id, {"clientRequestId": "the-exact-original-id", "message": "排队的第二轮"}, self.owner)
        self._settle(op)
        second_op = PiOperation.objects.filter(session_id=session_id).exclude(pk=op.pk).get()
        self.assertEqual(second_op.client_request_id, "the-exact-original-id")

    def test_stale_resume_cannot_attach_to_new_operation_or_be_replayed(self):
        sid = self.codex_session()
        service.prompt(sid, {"clientRequestId": "primary", "message": "开始", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        original = {"clientRequestId": "follow", "message": "追问"}
        service.prompt(sid, original, self.owner)
        with patch.object(worker, "_settle_codex_follow_up"):
            self._settle(op)
        with self.assertRaises(AiError):
            service.prompt(sid, original, self.owner)
        service.prompt(sid, {"clientRequestId": "next", "message": "新提交", "modelId": self.model.id}, self.owner)
        worker._settle_codex_follow_up(op, succeeded=True)
        worker._settle_codex_follow_up(op, succeeded=True)
        assert_consumed(self, op)
        self.assertEqual(PiOperation.objects.filter(session_id=sid).count(), 2)
        self.assertIsNone(service.detail(sid, self.owner)["queuedFollowUp"])
        discarded = [e for e in service.events(sid, {}, self.owner)["items"]
                     if e["data"].get("discardedClientRequestId") == "follow"]
        self.assertEqual(len(discarded), 1)

    def test_no_queued_message_does_not_start_a_second_operation(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "仅此一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        self._settle(op)
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)
        self.assertEqual(PiSession.objects.get(pk=session_id).active_operation_id, "")

    def test_pi_session_settlement_never_consults_the_follow_up_queue(self):
        # Zero-regression for Pi: _settle_codex_follow_up must never even be
        # attempted for a non-Codex operation settling.
        session_id = self.session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "Pi 任务"}, self.owner)
        op = worker.claim()
        with patch.object(worker, "_settle_codex_follow_up") as settle:
            self._settle(op)
        settle.assert_not_called()

    def test_a_failed_turn_discards_the_queued_follow_up_with_a_notice_never_auto_continues(self):
        # User decision: only a `succeeded` completion ever auto-continues a
        # queued follow-up. A `failed` completion must discard it instead,
        # with a visible notice, same as every other non-succeeded path.
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "本轮失败前排队的消息"}, self.owner)
        self._settle(op, terminal_status="failed")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "failed")
        # No second operation was ever started for the queued message.
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)
        assert_consumed(self, op)
        notices = [e for e in service.events(session_id, {"after": "0"}, self.owner)["items"] if e["type"] == "notice"]
        self.assertTrue(notices, "expected a notice event for the discarded follow-up")
        self.assertIn("排队消息已丢弃", notices[-1]["data"]["message"])

    def test_an_aborted_turn_discards_the_queued_follow_up_with_a_notice(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "停止前排队的消息"}, self.owner)
        self._settle(op, terminal_status="aborted")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "canceled")
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)
        notices = [e for e in service.events(session_id, {"after": "0"}, self.owner)["items"] if e["type"] == "notice"]
        self.assertTrue(notices, "expected a notice event for the discarded follow-up")
        self.assertIn("排队消息已丢弃", notices[-1]["data"]["message"])

    def test_frozen_session_drops_queued_follow_up_and_records_notice(self):
        # A session freeze that lands exactly between the triggering
        # operation settling and the follow-up resume attempt is a narrow
        # race (principal_for(), which both perform()'s own polling loop
        # and complete() already call on every pass, would itself reject
        # mid-flight if the session were frozen any earlier) -- tested here
        # as a unit on _settle_codex_follow_up directly, with a normal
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
        with patch.object(worker, "_settle_codex_follow_up"):
            self._settle(op)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "succeeded")
        with mutation():
            PiSession.objects.filter(pk=session_id).update(status="frozen")
        worker._settle_codex_follow_up(PiOperation.objects.get(pk=op.pk), succeeded=True)
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 1)  # no second round started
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


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexFollowUpDiscardPathTests(runtime_fixture.PiRuntimeTests):
    """Every other path (not perform()'s own complete()-based success path)
    that ends a Codex operation must also discard a queued follow-up with a
    visible notice: user decision, explicit discard-path enumeration
    (queued->canceled inside abort() itself, fail_before_prompt, the
    pi_canceled_before_prompt except branch, and freeze()/unknown)."""

    def codex_session(self, **kwargs):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        return self.session(engine="codex", **kwargs)

    def _notices(self, session_id):
        return [e for e in service.events(session_id, {"after": "0"}, self.owner)["items"] if e["type"] == "notice"]

    def test_abort_of_a_still_queued_operation_discards_the_follow_up_synchronously(self):
        # This is the one terminal transition that never reaches
        # pi_worker.complete() at all: a `queued` (not yet claimed by the
        # worker) operation is canceled synchronously inside abort() itself.
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "停止前排队的消息"}, self.owner)
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        self.assertEqual(op.status, "queued")
        service.abort(session_id, {"clientRequestId": "abort-1"}, self.owner)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "canceled")
        assert_consumed(self, op)
        notices = self._notices(session_id)
        self.assertTrue(notices, "expected a notice for the discarded follow-up")
        self.assertIn("排队消息已丢弃", notices[-1]["data"]["message"])

    def test_fail_before_prompt_discards_the_queued_follow_up_on_a_genuine_failure(self):
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        op = worker.claim()
        error = AiError("镜像升级要求", "pi_native_image_upgrade_required", 409)
        self.assertTrue(worker.fail_before_prompt(op, error))
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "failed")
        assert_consumed(self, op)
        notices = self._notices(session_id)
        self.assertTrue(notices, "expected a notice for the discarded follow-up")
        self.assertIn("排队消息已丢弃", notices[-1]["data"]["message"])

    def test_fail_before_prompt_capacity_requeue_carries_the_queued_follow_up_forward_instead_of_discarding(self):
        # Not a genuine failure from the user's own point of view -- op
        # never actually ran (fail_before_prompt only fires before any
        # runner:prompt/model dispatch exists) and is transparently retried
        # as a new operation. The queued follow-up must move along with the
        # retry, not be discarded and reported as lost for something the
        # user never even saw fail.
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        op = worker.claim()
        from . import pi_transport
        error = pi_transport.SessionLimitRejected()
        error.reclaimed = True
        with mutation():
            from .pi_models import PiDispatch as _PiDispatch
            from .policy import uid, digest
            _PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="runner:create", request_id="create",
                status="completed", error_code=error.code, response_json="{}", request_digest=digest({}))
        self.assertTrue(worker.fail_before_prompt(op, error))
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "failed")
        self.assertEqual(PiOperation.objects.filter(session_id=session_id).count(), 2)
        requeued = PiOperation.objects.filter(session_id=session_id).exclude(pk=op.pk).get()
        row = PiDispatch.objects.filter(operation=requeued, kind=service.CODEX_FOLLOW_UP_DISPATCH_KIND).first()
        self.assertIsNotNone(row, "the queued follow-up must have moved onto the requeued operation")
        self.assertIn("排队消息", row.response_json)
        assert_consumed(self, op)

    def test_freeze_discards_the_queued_follow_up_with_a_notice(self):
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        op = worker.claim()
        token = "isolated-capability-"+"y"*48
        from datetime import timedelta
        from django.utils import timezone
        with mutation():
            op.capability_hash = __import__("hashlib").sha256(token.encode()).hexdigest()
            op.capability_expires_at = timezone.now()+timedelta(hours=1)
            op.save()
        gateway.freeze(op, "pi_gateway_unknown")
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "unknown")
        assert_consumed(self, op)
        notices = self._notices(session_id)
        self.assertTrue(notices, "expected a notice for the discarded follow-up")
        self.assertIn("排队消息已丢弃", notices[-1]["data"]["message"])

    def test_freeze_no_op_when_operation_is_no_longer_active_never_touches_an_unrelated_queue_entry(self):
        # freeze()'s own early return (op already inactive/unknown, or no
        # longer the session's active operation) must never discard a
        # queued follow-up that is still legitimately pending behind
        # whatever is now actually active.
        session_id = self.codex_session()
        first = service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        service.prompt(session_id, {"clientRequestId": "p-2", "message": "排队消息"}, self.owner)
        op = PiOperation.objects.get(pk=first["operation"]["id"])
        with mutation():
            op.status = "succeeded"
            op.save()
        gateway.freeze(op, "pi_gateway_unknown")  # no-op: op.status is already terminal
        row = PiDispatch.objects.filter(operation=op, kind=service.CODEX_FOLLOW_UP_DISPATCH_KIND).first()
        self.assertIsNotNone(row, "an unrelated freeze no-op must never discard a still-pending queue entry")
