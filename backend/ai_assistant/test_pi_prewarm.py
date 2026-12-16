"""Backend-driven pre-warm (design doc 2026-12-09): create_session's
"prewarm" boolean, detail()/listing()'s environment:prewarm filtering,
engine_for() reading a prewarm-only session, the owner-cooldown/global-limit
admission gate, and pi_worker.claim_prewarm()/execute_prewarm()'s own
pre-checks and terminal-dispatch discipline. No Docker, no real Runner --
runner_dispatch's own HTTP call (pi_transport.command) is always patched.
"""
import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import pi_codex, pi_service as service, pi_worker as worker, pi_workspace as workspace
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError
from . import tests as domain


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmCreateSessionTests(TestCase):
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def session_result(self, actor=None, **kwargs):
        return service.create_session({"clientRequestId": secrets.token_hex(8), **kwargs}, actor or self.owner)

    def test_prewarm_true_creates_terminal_environment_prewarm_operation_and_dispatch(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        op = PiOperation.objects.get(session_id=session_id, seq=1)
        self.assertEqual(op.kind, "environment:prewarm")
        self.assertEqual(op.status, "succeeded")
        payload = json.loads(op.payload_json)
        self.assertEqual(payload["engine"], "pi")
        self.assertIs(payload["prewarm"], True)
        self.assertIn("shopSelection", payload)
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.operation_seq, 1)
        self.assertEqual(session.active_operation_id, "")
        self.assertEqual(session.status, "idle")
        dispatch = PiDispatch.objects.get(operation=op, kind="prewarm:request")
        self.assertEqual(dispatch.status, "prepared")
        self.assertEqual(dispatch.request_id, "prewarm")

    def test_prewarm_operation_writes_no_event(self):
        from .pi_models import PiEvent
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        kinds = set(PiEvent.objects.filter(session_id=session_id).values_list("event_type", flat=True))
        self.assertEqual(kinds, {"session_created"})

    def test_prewarm_false_or_omitted_creates_no_prewarm_operation(self):
        for kwargs in ({}, {"prewarm": False}):
            with self.subTest(kwargs=kwargs):
                result = self.session_result(**kwargs)
                session_id = result["session"]["id"]
                self.assertFalse(PiOperation.objects.filter(session_id=session_id).exists())
                self.assertEqual(PiSession.objects.get(pk=session_id).operation_seq, 0)

    def test_prewarm_non_bool_rejected(self):
        with self.assertRaises(AiError):
            self.session_result(prewarm="true")

    def test_prewarm_participates_in_replay_binding_digest(self):
        key = secrets.token_hex(8)
        first = service.create_session({"clientRequestId": key, "prewarm": True}, self.owner)
        self.assertFalse(first["replayed"])
        # Same clientRequestId, same prewarm value: ordinary idempotent replay.
        replay = service.create_session({"clientRequestId": key, "prewarm": True}, self.owner)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["session"]["id"], first["session"]["id"])
        # Same clientRequestId, different prewarm value: conflicting body.
        with self.assertRaises(AiError) as caught:
            service.create_session({"clientRequestId": key, "prewarm": False}, self.owner)
        self.assertEqual(caught.exception.code, "conflict")

    def test_engine_for_reads_prewarm_only_session_before_any_real_prompt(self):
        result = self.session_result(prewarm=True, engine="pi")
        session = PiSession.objects.get(pk=result["session"]["id"])
        self.assertEqual(pi_codex.engine_for(session), "pi")

    def test_first_real_prompt_gets_seq_2_and_backfills_title(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        prompt_result = service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        self.assertEqual(prompt_result["operation"]["seq"], 2)
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.operation_seq, 2)
        self.assertEqual(session.title, "合成问题")
        self.assertEqual(session.active_operation_id, prompt_result["operation"]["id"])
        self.assertEqual(session.status, "queued")

    def test_detail_excludes_prewarm_operation(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        detail = service.detail(session_id, self.owner)
        self.assertEqual(detail["operations"], [])
        service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        detail = service.detail(session_id, self.owner)
        self.assertEqual(len(detail["operations"]), 1)
        self.assertEqual(detail["operations"][0]["kind"], "prompt")

    def test_listing_excludes_prewarm_from_latest_operation_status(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        item = service.listing({}, self.owner)["items"][0]
        self.assertEqual(item["id"], session_id)
        # The key is always present (listing() sets it unconditionally for a
        # non-frozen session); its value must be None, never the prewarm
        # operation's own "succeeded", until a real prompt exists.
        self.assertIsNone(item["latestOperationStatus"])
        service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        item = service.listing({}, self.owner)["items"][0]
        self.assertEqual(item["latestOperationStatus"], "queued")

    def test_owner_cooldown_skips_second_prewarm_within_30_minutes(self):
        first = self.session_result(prewarm=True)
        self.assertTrue(PiOperation.objects.filter(session_id=first["session"]["id"], kind="environment:prewarm").exists())
        second = self.session_result(prewarm=True)
        self.assertFalse(PiOperation.objects.filter(session_id=second["session"]["id"], kind="environment:prewarm").exists())
        # create_session() itself never fails or raises for the caller --
        # the session is created normally either way, only the backend
        # optimization is skipped.
        self.assertEqual(PiSession.objects.get(pk=second["session"]["id"]).operation_seq, 0)

    def test_owner_cooldown_expires_after_30_minutes(self):
        first = self.session_result(prewarm=True)
        op = PiOperation.objects.get(session_id=first["session"]["id"], kind="environment:prewarm")
        PiSession.objects.filter(pk=first["session"]["id"]).update(created_at=timezone.now()-timedelta(minutes=31))
        second = self.session_result(prewarm=True)
        self.assertTrue(PiOperation.objects.filter(session_id=second["session"]["id"], kind="environment:prewarm").exists())

    def test_global_limit_skips_a_third_unprompted_prewarm_session(self):
        first = self.session_result(prewarm=True)
        PiSession.objects.filter(pk=first["session"]["id"]).update(created_at=timezone.now()-timedelta(minutes=31))
        second_actor = self.user("second@example.invalid", "analyst", None)
        second = self.session_result(actor=second_actor, prewarm=True)
        PiSession.objects.filter(pk=second["session"]["id"]).update(created_at=timezone.now()-timedelta(minutes=31))
        third_actor = self.user("third@example.invalid", "analyst", None)
        third = self.session_result(actor=third_actor, prewarm=True)
        self.assertFalse(PiOperation.objects.filter(session_id=third["session"]["id"], kind="environment:prewarm").exists())

    def test_a_real_prompted_session_never_counts_toward_global_limit(self):
        # Already-prompted prewarm sessions must not keep occupying the
        # global unprompted-prewarm slot forever.
        first = self.session_result(prewarm=True)
        service.prompt(first["session"]["id"], {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        PiSession.objects.filter(pk=first["session"]["id"]).update(created_at=timezone.now()-timedelta(minutes=31))
        second_actor = self.user("second@example.invalid", "analyst", None)
        second = self.session_result(actor=second_actor, prewarm=True)
        PiSession.objects.filter(pk=second["session"]["id"]).update(created_at=timezone.now()-timedelta(minutes=31))
        third_actor = self.user("third@example.invalid", "analyst", None)
        third = self.session_result(actor=third_actor, prewarm=True)
        self.assertTrue(PiOperation.objects.filter(session_id=third["session"]["id"], kind="environment:prewarm").exists())


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ClaimPrewarmTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety: execute_prewarm() now checks the Runner's
        # advertised capabilities before ever dispatching -- this suite has
        # no real Runner, so default that check to "supported" the same way
        # pi_transport.command is already patched per-test below. The one
        # dedicated negative test overrides this with its own nested patch.
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

    def session_result(self, actor=None, **kwargs):
        return service.create_session({"clientRequestId": secrets.token_hex(8), **kwargs}, actor or self.owner)

    def test_claim_prewarm_marks_dispatch_sent_and_is_fifo(self):
        first = self.session_result(prewarm=True)
        claimed = worker.claim_prewarm()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.operation.session_id, first["session"]["id"])
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "sent")

    def test_claim_prewarm_returns_none_when_no_work_pending(self):
        self.assertIsNone(worker.claim_prewarm())

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-create-dispatch-cache-key-1"})
    def test_execute_prewarm_success_resolves_dispatch_completed(self):
        result = self.session_result(prewarm=True)
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake:
            fake.return_value = {"status": "idle", "state": {}, "skills": [], "events": [], "hasMore": False,
                "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            worker.execute_prewarm(claimed)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": False})
        fake.assert_called_once()
        sent = fake.call_args[0][0]
        self.assertEqual(sent["command"], "create")
        self.assertIs(sent["payload"]["prewarm"], True)
        self.assertEqual(sent["payload"]["skillIds"], [])
        self.assertNotIn("gateway", sent["payload"])
        self.assertNotIn("model", sent["payload"])
        # The prewarm operation itself stays terminal/untouched; no freeze.
        session = PiSession.objects.get(pk=result["session"]["id"])
        self.assertEqual(session.status, "idle")
        self.assertEqual(session.active_operation_id, "")

    def test_execute_prewarm_skipped_when_runner_does_not_advertise_prewarm_support(self):
        # Release-order safety: a combined release deploys this (new)
        # Django ahead of the Runner's own PiNative upgrade -- during that
        # window health() has no 'capabilities' key at all (an old Runner
        # predates this field), so runner_supports("prewarm") reads False
        # and execute_prewarm must never reach pi_transport.command at all,
        # the same way it already skips for prewarm_superseded/frozen.
        result = self.session_result(prewarm=True)
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.runner_supports", return_value=False), \
                patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "runner_prewarm_unsupported"})
        session = PiSession.objects.get(pk=result["session"]["id"])
        self.assertEqual(session.status, "idle")
        self.assertEqual(session.active_operation_id, "")

    def test_execute_prewarm_failure_never_freezes_and_marks_dispatch_completed_not_unknown(self):
        # Review fix (item 3): the prewarm:request bookkeeping dispatch
        # itself must never be left "unknown" -- that would permanently
        # poison blockers()/eligible()/_quarantine_blocker for this
        # session's own operations unless each of those happens to apply
        # its own environment:prewarm exclusion. The real Runner failure is
        # still recorded on the separate runner:create dispatch row.
        result = self.session_result(prewarm=True)
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command", side_effect=RuntimeError("synthetic runner failure")):
            worker.execute_prewarm(claimed)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "prewarm_create_failed"})
        runner_create = PiDispatch.objects.get(operation=claimed.operation, kind="runner:create")
        self.assertEqual(runner_create.status, "unknown")
        session = PiSession.objects.get(pk=result["session"]["id"])
        # Never frozen, never given an active operation -- a failed prewarm
        # is purely a missed optimization.
        self.assertEqual(session.status, "idle")
        self.assertEqual(session.active_operation_id, "")
        op = PiOperation.objects.get(session=session, kind="environment:prewarm")
        self.assertEqual(op.status, "succeeded")

    def test_execute_prewarm_skipped_when_session_frozen(self):
        result = self.session_result(prewarm=True)
        from .pi_models import PiSession as Model
        session = Model.objects.get(pk=result["session"]["id"])
        session.status = "frozen"
        session.save(update_fields=["status"])
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "prewarm_superseded"})

    def test_execute_prewarm_skipped_when_real_prompt_already_advanced_operation_seq(self):
        result = self.session_result(prewarm=True)
        # Simulate a real first prompt racing ahead of the worker claim.
        service.prompt(result["session"]["id"], {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json)["reason"], "prewarm_superseded")

    def test_execute_prewarm_skipped_when_generation_rotated(self):
        result = self.session_result(prewarm=True)
        from .pi_models import PiSession as Model
        session = Model.objects.get(pk=result["session"]["id"])
        session.generation += 1
        session.save(update_fields=["generation"])
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")

    def test_execute_prewarm_missing_session_marks_completed_not_unknown(self):
        # PiOperation.session is on_delete=PROTECT, so a real PiSession row
        # can never actually be deleted out from under its own prewarm
        # operation -- this exercises execute_prewarm's defensive
        # PiSession.DoesNotExist branch directly instead, the same way a
        # future schema change (or a row already gone through some other
        # path) would be handled: never raise, just resolve the claimed
        # dispatch as a known "completed" skip (review fix item 3: never
        # "unknown" on this bookkeeping row) without dispatching anything.
        result = self.session_result(prewarm=True)
        claimed = worker.claim_prewarm()
        op = claimed.operation
        op.session_id = "pi-session-does-not-exist"
        with patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "session_missing"})


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmIdleCleanupTests(TestCase):
    """Task brief item 5: the 15-minute unprompted-prewarm idle sweep, and
    the cache-key alignment that lets a later real first prompt's own
    perform() dispose call hit the same cached Runner dispatch instead of
    re-dispatching a real `dispose` against a session this sweep already
    removed.
    """
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety: see ClaimPrewarmTests.setUp for why this is
        # defaulted to "supported" in every suite with no real Runner.
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

    def session_result(self, actor=None, **kwargs):
        return service.create_session({"clientRequestId": secrets.token_hex(8), **kwargs}, actor or self.owner)

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-idle-cleanup-cache-key-1"})
    def test_idle_sweep_bumps_generation_and_disposes_with_a_key_the_real_first_prompt_later_reuses(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        # Review fix F2: the sweep only disposes a prewarm the Runner
        # actually registered a session for -- run execute_prewarm() to a
        # real success first (same as a worker pass actually would) so
        # its own runner:create dispatch exists and is "completed".
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake_create:
            fake_create.return_value = {"status": "idle", "state": {}, "skills": [], "events": [], "hasMore": False,
                "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            worker.execute_prewarm(claimed)
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))

        with patch("ai_assistant.pi_transport.command") as fake:
            fake.return_value = {"status": "disposed"}
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 1)
        fake.assert_called_once()
        sent = fake.call_args[0][0]
        self.assertEqual(sent["command"], "dispose")

        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.epoch, 2)
        self.assertEqual(session.generation, 2)
        dispose_dispatch = PiDispatch.objects.get(operation=prewarm_op, kind="control:rotate", request_id="generation-2")
        self.assertEqual(dispose_dispatch.status, "completed")

        # The real first prompt now runs: its own operation inherits the
        # already-bumped generation (prompt() always stamps the *current*
        # session.generation onto the new operation, not only on an
        # explicit rotation).
        prompt_result = service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        self.assertEqual(prompt_result["operation"]["generation"], 2)
        real_op = PiOperation.objects.get(pk=prompt_result["operation"]["id"])
        self.assertEqual(real_op.generation, 2)

        # perform()'s own "dispose the previous generation's environment"
        # step must hit the cached dispatch row above -- no second real
        # dispose call to the Runner for an environment this sweep already
        # tore down.
        previous = PiOperation.objects.filter(session_id=session_id, generation__lt=real_op.generation).order_by("-generation", "-seq").first()
        self.assertEqual(previous.pk, prewarm_op.pk)
        with patch("ai_assistant.pi_transport.command") as fake_again:
            worker.dispose_environment(previous, current=real_op)
        fake_again.assert_not_called()

    def test_idle_sweep_skips_sessions_not_yet_idle_15_minutes(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=5))
        with patch("ai_assistant.pi_transport.command") as fake:
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 0)
        fake.assert_not_called()
        self.assertEqual(PiSession.objects.get(pk=session_id).generation, 1)

    def test_idle_sweep_skips_a_session_that_already_has_a_real_prompt(self):
        result = self.session_result(prewarm=True)
        session_id = result["session"]["id"]
        service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题"}, self.owner)
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 0)
        fake.assert_not_called()

    def test_idle_sweep_skips_non_prewarm_sessions(self):
        result = self.session_result()
        session_id = result["session"]["id"]
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 0)
        fake.assert_not_called()


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmCodexInteractionTests(TestCase):
    """Task brief item 6: close_codex_session works on a prewarm (never
    prompted) Codex session -- active_operation_id is empty and the latest
    operation is the terminal environment:prewarm row itself, the exact
    shape close_codex_session's own "freeze with no active operation still
    queues dispose" branch (test_pi_codex.py's own
    test_close_queues_dispose_for_a_session_frozen_without_an_active_
    operation) already has to handle for other reasons.
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_close_codex_session_freezes_an_unprompted_prewarm_session_and_queues_dispose(self):
        session_id = service.create_session(
            {"clientRequestId": secrets.token_hex(8), "engine": "codex", "prewarm": True}, self.owner)["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        result = workspace.close_codex_session(session_id, self.owner)
        self.assertEqual(result["session"]["status"], "frozen")
        self.assertFalse(result["alreadyClosed"])
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "frozen")
        self.assertTrue(PiDispatch.objects.filter(operation=prewarm_op, kind="control:freeze", request_id="dispose").exists())
        # Idempotent: a second close on the now-frozen session never
        # duplicates the dispose dispatch.
        before = list(PiDispatch.objects.filter(kind="control:freeze").values_list("id", flat=True))
        again = workspace.close_codex_session(session_id, self.owner)
        self.assertTrue(again["alreadyClosed"])
        after = list(PiDispatch.objects.filter(kind="control:freeze").values_list("id", flat=True))
        self.assertEqual(before, after)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmScopeChangeRotationTests(TestCase):
    """Task brief item 6: a scope/shop change on the first real prompt after
    a prewarm still goes through prompt()'s own existing rotate_root_
    environment path -- nothing here is prewarm-aware; this only confirms
    the pre-existing rotation logic still fires correctly when the
    session's only prior operation is the terminal environment:prewarm row,
    and that the generation gap it leaves behind is exactly what perform()'s
    own dispose_environment(previous, current=op) call later targets.
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_scope_change_on_first_prompt_rotates_generation_past_the_prewarm_operation(self):
        result = service.create_session({"clientRequestId": secrets.token_hex(8), "prewarm": True}, self.owner)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        self.assertEqual(prewarm_op.generation, 1)
        new_scope = {"warehouses": [], "channels": [], "platforms": ["京东"]}
        prompt_result = service.prompt(session_id, {"clientRequestId": "prompt-1", "message": "合成问题", "scope": new_scope}, self.owner)
        real_op = PiOperation.objects.get(pk=prompt_result["operation"]["id"])
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.epoch, 2)
        self.assertEqual(session.generation, 2)
        self.assertEqual(real_op.generation, 2)
        # perform()'s own "dispose the previous generation" scan must find
        # exactly the prewarm operation, the same shape the 15-minute idle
        # cleanup sweep's own dispose-cache-key alignment relies on.
        previous = PiOperation.objects.filter(session_id=session_id, generation__lt=real_op.generation).order_by("-generation", "-seq").first()
        self.assertEqual(previous.pk, prewarm_op.pk)
