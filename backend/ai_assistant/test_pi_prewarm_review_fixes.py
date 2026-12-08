"""Opus review fixes on the backend-driven pre-warm feature (2026-12-09):
admission cap time/liveness bound (item 1), idle-cleanup sweep durability
and file/control/workspace-activity guard (items 2, 4), dispatch exclusion
from blockers()/eligible()/_quarantine_blocker (item 3), and recovery of a
prewarm dispatch stuck "sent" after a worker kill (item 9), plus the
suggestion items (SessionCreatingRejected, execute_prewarm staleness skip).
No Docker, no real Runner -- pi_transport.command is always patched.
"""
import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import pi_context, pi_service as service, pi_worker as worker, pi_workspace as workspace
from .pi_models import PiDispatch, PiOperation, PiSession, PiWorkspace
from .policy import digest, uid
from . import tests as domain


def session_result(owner, actor=None, **kwargs):
    return service.create_session({"clientRequestId": secrets.token_hex(8), **kwargs}, actor or owner)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmAdmissionCapReviewFixTests(TestCase):
    """Review fix item 1: the global/owner admission cap must only count
    "live" unprompted prewarm sessions -- bounded by a recent time window
    and excluded once generation has moved past the prewarm operation's
    own generation (the only two things that ever change it: a
    scope-changing real prompt, or the 15-minute idle cleanup sweep, both
    of which mean this exact prewarm attempt is already resolved).
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_old_abandoned_prewarm_sessions_never_count_toward_the_global_cap_forever(self):
        # The original bug: two abandoned prewarm sessions (old enough that
        # the idle-cleanup window has long passed) used to disable prewarm
        # forever for every owner, even with the sweep never having run for
        # them (e.g. disabled, delayed). The admission cap itself must
        # still stop counting them once they age out.
        first_owner = self.user("first@example.invalid", "analyst", None)
        first = session_result(self.owner, actor=first_owner, prewarm=True)
        second_owner = self.user("second@example.invalid", "analyst", None)
        second = session_result(self.owner, actor=second_owner, prewarm=True)
        for result in (first, second):
            session_id = result["session"]["id"]
            old = timezone.now() - timedelta(seconds=service.PREWARM_ALIVE_WINDOW_SECONDS + 60)
            PiSession.objects.filter(pk=session_id).update(created_at=old, updated_at=old)
            PiOperation.objects.filter(session_id=session_id, kind="environment:prewarm").update(created_at=old)
        third_owner = self.user("third@example.invalid", "analyst", None)
        third = session_result(self.owner, actor=third_owner, prewarm=True)
        self.assertTrue(PiOperation.objects.filter(session_id=third["session"]["id"], kind="environment:prewarm").exists())

    def test_a_session_already_cleaned_by_the_idle_sweep_never_counts_toward_the_global_cap(self):
        # Even well inside the alive window, a session the 15-minute sweep
        # has already disposed (generation bumped past the prewarm
        # operation's own generation) must stop counting immediately -- the
        # fix must not depend purely on elapsed time.
        first_owner = self.user("first@example.invalid", "analyst", None)
        first = session_result(self.owner, actor=first_owner, prewarm=True)
        second_owner = self.user("second@example.invalid", "analyst", None)
        second = session_result(self.owner, actor=second_owner, prewarm=True)
        for result in (first, second):
            PiSession.objects.filter(pk=result["session"]["id"]).update(generation=2)
        third_owner = self.user("third@example.invalid", "analyst", None)
        third = session_result(self.owner, actor=third_owner, prewarm=True)
        self.assertTrue(PiOperation.objects.filter(session_id=third["session"]["id"], kind="environment:prewarm").exists())

    def test_live_recent_prewarm_sessions_still_count_toward_the_global_cap(self):
        # Negative control: the fix must not simply disable the cap outright.
        first_owner = self.user("first@example.invalid", "analyst", None)
        session_result(self.owner, actor=first_owner, prewarm=True)
        second_owner = self.user("second@example.invalid", "analyst", None)
        session_result(self.owner, actor=second_owner, prewarm=True)
        third_owner = self.user("third@example.invalid", "analyst", None)
        third = session_result(self.owner, actor=third_owner, prewarm=True)
        self.assertFalse(PiOperation.objects.filter(session_id=third["session"]["id"], kind="environment:prewarm").exists())


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmIdleCleanupReviewFixTests(TestCase):
    """Review fix items 2 and 4."""
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-review-fix-key-12"})
    def test_sweep_does_not_reselect_an_already_cleaned_session_and_does_not_grow_dispatches_unboundedly(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            fake.return_value = {"status": "disposed"}
            first_pass = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(first_pass, 1)
        dispatch_count_after_first_pass = PiDispatch.objects.count()
        # The original bug: session.save(update_fields=["generation"])
        # never touched updated_at, so status="idle"/operation_seq=1 kept
        # matching forever -- simulate several more sweep passes (the
        # worker loop calls this every PI_PREWARM_CLEANUP_SWEEP_SECONDS)
        # and confirm neither the dispatch count nor the session's own
        # generation keeps growing.
        for _ in range(5):
            with patch("ai_assistant.pi_transport.command") as fake:
                fake.return_value = {"status": "disposed"}
                cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
            self.assertEqual(cleaned, 0)
        self.assertEqual(PiDispatch.objects.count(), dispatch_count_after_first_pass)
        self.assertEqual(PiSession.objects.get(pk=session_id).generation, 2)
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        marker = PiDispatch.objects.get(operation=prewarm_op, kind="prewarm:request")
        self.assertEqual(marker.status, "completed")
        self.assertEqual(marker.error_code, worker.PREWARM_CLEANED_ERROR_CODE)

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-review-fix-key-34"})
    def test_sweep_skips_a_session_with_an_uploaded_file_on_the_current_generation(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        session = PiSession.objects.get(pk=session_id)
        from .pi_service import save_file
        save_file(session, None, "upload-1", "note.txt", "text/plain", b"hello", direction="input")
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 0)
        fake.assert_not_called()
        self.assertEqual(PiSession.objects.get(pk=session_id).generation, 1)

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-review-fix-key-56"})
    def test_sweep_skips_a_session_with_workspace_panel_activity_on_the_current_generation(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        session = PiSession.objects.get(pk=session_id)
        PiWorkspace.objects.create(session=session, generation=session.generation, status="ready")
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 0)
        fake.assert_not_called()

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-review-fix-key-78"})
    def test_sweep_proceeds_when_workspace_row_is_still_uninitialized(self):
        # Negative control: a PiWorkspace row at the model default
        # "uninitialized" is not "activity" -- _workspace()'s own
        # get_or_create leaves it exactly there until something real
        # touches the panel.
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            fake.return_value = {"status": "disposed"}
            cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(cleaned, 1)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmDispatchExclusionReviewFixTests(TestCase):
    """Review fix item 3: blockers()/eligible()/_quarantine_blocker must
    never see a session's own environment:prewarm dispatches as an
    unresolved reason to refuse compact/reclaim/quarantine, in any
    dispatch state (prepared/sent/unknown) -- on top of execute_prewarm()
    itself no longer ever leaving prewarm:request "unknown" to begin with.
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_quarantine_blocker_ignores_a_prewarm_runner_create_dispatch_left_unknown(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        # Simulate a genuinely unresolved runner:create under the prewarm
        # op directly, rather than depending on execute_prewarm()'s own
        # current behavior -- this is exactly the shape a real transport
        # failure leaves (runner_dispatch's own generic except branch).
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=prewarm_op, kind="runner:create",
            request_id="prewarm-create", request_digest=digest({"x": 1}), status="unknown", error_code="pi_runner_unknown")
        session = PiSession.objects.get(pk=session_id)
        self.assertIsNone(workspace._quarantine_blocker(session))

    def test_blockers_ignores_every_prewarm_dispatch_state_once_a_real_prompt_is_also_terminal(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        PiDispatch.objects.create(id=uid("pi-dispatch"), operation=prewarm_op, kind="runner:create",
            request_id="prewarm-create", request_digest=digest({"x": 1}), status="unknown", error_code="pi_runner_unknown")
        prompt_result = service.prompt(session_id, {"clientRequestId": "p-1", "message": "合成问题"}, self.owner)
        session = PiSession.objects.get(pk=session_id)
        pw, _ = PiWorkspace.objects.get_or_create(session=session, defaults={"generation": session.generation})
        pw.generation, pw.status = session.generation, "ready"
        pw.save(update_fields=["generation", "status"])
        session.status, session.active_operation_id = "idle", ""
        session.save(update_fields=["status", "active_operation_id"])
        PiOperation.objects.filter(pk=prompt_result["operation"]["id"]).update(status="succeeded")
        reasons = pi_context.blockers(session, pw)
        self.assertNotIn("dispatch_unresolved", reasons)

    def test_execute_prewarm_failure_leaves_quarantine_eligible_even_without_the_dispatch_exclusion(self):
        # Belt-and-suspenders: execute_prewarm() itself now resolves
        # prewarm:request to "completed" (never "unknown") on failure, so
        # quarantine eligibility holds even considering only that one row.
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command", side_effect=RuntimeError("synthetic")):
            worker.execute_prewarm(claimed)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        session = PiSession.objects.get(pk=session_id)
        self.assertIsNone(workspace._quarantine_blocker(session))


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmSentDispatchRecoveryReviewFixTests(TestCase):
    """Review fix item 9: a worker killed between claim_prewarm() marking a
    dispatch "sent" and execute_prewarm() ever resolving it must not leave
    that dispatch stuck "sent" forever. Also covers the matching suggestion
    item (execute_prewarm's own staleness skip).
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_stale_sent_dispatch_is_recovered_on_the_next_claim_prewarm_pass(self):
        result = session_result(self.owner, prewarm=True)
        claimed = worker.claim_prewarm()
        self.assertEqual(claimed.status, "sent")
        old = timezone.now() - timedelta(seconds=worker.PREWARM_SENT_LOST_SECONDS + 30)
        PiDispatch.objects.filter(pk=claimed.pk).update(created_at=old)
        # Simulate the worker being killed right here -- the next
        # claim_prewarm() call (from a fresh worker process) must recover
        # this stuck row before looking for new "prepared" work, and must
        # not find a *new* dispatch (there is only this one session).
        recovered = worker.claim_prewarm()
        self.assertIsNone(recovered)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "prewarm_worker_lost"})

    def test_recently_sent_dispatch_is_not_recovered_yet(self):
        result = session_result(self.owner, prewarm=True)
        claimed = worker.claim_prewarm()
        self.assertEqual(claimed.status, "sent")
        # Not yet past PREWARM_SENT_LOST_SECONDS -- a second claim_prewarm()
        # call must neither touch this row nor claim it again (no other
        # prepared work exists).
        second = worker.claim_prewarm()
        self.assertIsNone(second)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "sent")

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-stale-execute-review-key-1"})
    def test_execute_prewarm_skips_a_dispatch_already_stale_by_the_time_it_runs(self):
        result = session_result(self.owner, prewarm=True)
        claimed = worker.claim_prewarm()
        old = timezone.now() - timedelta(seconds=worker.PREWARM_STALE_EXECUTE_SECONDS + 30)
        PiDispatch.objects.filter(pk=claimed.pk).update(created_at=old)
        claimed.refresh_from_db()  # .update() does not refresh the in-memory object.
        with patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "prewarm_dispatch_stale"})


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class SessionCreatingRejectedReviewFixTests(TestCase):
    """Suggestion item: a real create's 45s wait on a racing prewarm that
    times out becomes a known, retryable SessionCreatingRejected -- marked
    "completed" (not "unknown") on the runner:create dispatch row, routed
    through fail_before_prompt (same shape as SessionLimitRejected) so the
    session is never frozen, and must not set needsImageUpgrade.
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_session_creating_rejected_is_a_known_rejection_not_unknown(self):
        from .pi_transport import SessionCreatingRejected
        from . import pi_worker as worker_module
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "合成问题"}, self.owner)
        # principal_for(op) (reached inside runner_dispatch) requires the
        # operation to actually be "running" with the session's own
        # active_operation_id pointed at it -- claim() is what performs
        # that real transition, same as every other direct runner_dispatch
        # test in this module's own family.
        op = worker.claim()
        with patch("ai_assistant.pi_transport.command", side_effect=SessionCreatingRejected()):
            with self.assertRaises(SessionCreatingRejected):
                worker_module.runner_dispatch(op, "create", {}, request_id="create")
        dispatch = PiDispatch.objects.get(operation=op, kind="runner:create", request_id="create")
        self.assertEqual(dispatch.status, "completed")
        self.assertEqual(dispatch.error_code, "pi_session_creating")

    def test_fail_before_prompt_handles_session_creating_rejected_without_freezing_or_image_upgrade(self):
        from .pi_transport import SessionCreatingRejected
        from . import pi_worker as worker_module
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        prompt_result = service.prompt(session_id, {"clientRequestId": "p-1", "message": "合成问题"}, self.owner)
        op = worker.claim()
        session = PiSession.objects.get(pk=session_id)
        PiWorkspace.objects.get_or_create(session=session, defaults={"generation": session.generation, "status": "ready"})
        handled = worker_module.fail_before_prompt(op, SessionCreatingRejected())
        self.assertTrue(handled)
        op.refresh_from_db()
        self.assertEqual(op.status, "failed")
        self.assertEqual(op.error_code, "pi_session_creating")
        session.refresh_from_db()
        self.assertEqual(session.status, "idle")
        self.assertEqual(session.active_operation_id, "")
        pw = PiWorkspace.objects.get(session=session)
        state = json.loads(pw.state_json)
        self.assertFalse(state.get("capabilities", {}).get("needsImageUpgrade"))
