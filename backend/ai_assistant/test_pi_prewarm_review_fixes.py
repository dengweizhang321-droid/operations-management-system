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
from .pi_models import PiControl, PiDispatch, PiOperation, PiSession, PiWorkspace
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
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety (round 6): execute_prewarm() now checks the
        # Runner's advertised capabilities before ever dispatching -- this
        # suite has no real Runner, so default that check to "supported".
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-review-fix-key-12"})
    def test_sweep_does_not_reselect_an_already_cleaned_session_and_does_not_grow_dispatches_unboundedly(self):
        # Round 3 (F1): the previous attempt used prewarm:request's own
        # status/error_code as the "already cleaned" marker, but
        # execute_prewarm() always resolves that dispatch to "completed"
        # on every outcome (round 2's own fix #3) -- so that marker could
        # never actually be written, and the session was cleaned (a fresh
        # generation bump + control:rotate dispatch) on every single sweep
        # pass forever. Fixed with a dedicated, independent dispatch kind.
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        # Review fix F2: the sweep only disposes a prewarm the Runner
        # actually registered a session for.
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake_create:
            fake_create.return_value = {"status": "idle", "state": {}, "skills": [], "events": [], "hasMore": False,
                "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            worker.execute_prewarm(claimed)
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        with patch("ai_assistant.pi_transport.command") as fake:
            fake.return_value = {"status": "disposed"}
            first_pass = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(first_pass, 1)
        dispatch_count_after_first_pass = PiDispatch.objects.count()
        generation_after_first_pass = PiSession.objects.get(pk=session_id).generation
        # The original bug (round 2): session.save(update_fields=
        # ["generation"]) never touched updated_at, so status="idle"/
        # operation_seq=1 kept matching forever -- simulate several more
        # sweep passes (the worker loop calls this every
        # PI_PREWARM_CLEANUP_SWEEP_SECONDS) and confirm neither the
        # dispatch count nor the session's own generation keeps growing.
        # Deliberately does NOT re-age updated_at between passes (round 3,
        # F1: updated_at is no longer bumped by a successful clean, so the
        # exclusion must hold purely on the dedicated marker, not on
        # updated_at drifting out of the idle window on its own).
        for _ in range(5):
            with patch("ai_assistant.pi_transport.command") as fake:
                fake.return_value = {"status": "disposed"}
                cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
            self.assertEqual(cleaned, 0)
        self.assertEqual(PiDispatch.objects.count(), dispatch_count_after_first_pass)
        self.assertEqual(PiSession.objects.get(pk=session_id).generation, generation_after_first_pass)
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        marker = PiDispatch.objects.get(operation=prewarm_op, kind=worker.PREWARM_CLEANUP_DISPATCH_KIND,
            request_id=worker.PREWARM_CLEANUP_REQUEST_ID)
        self.assertEqual(marker.status, "completed")
        self.assertEqual(json.loads(marker.response_json), {"disposed": True})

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


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmDispatchExclusionReviewFixTests(TestCase):
    """Review fix item 3: blockers()/eligible()/_quarantine_blocker must
    never see a session's own environment:prewarm dispatches as an
    unresolved reason to refuse compact/reclaim/quarantine, in any
    dispatch state (prepared/sent/unknown) -- on top of execute_prewarm()
    itself no longer ever leaving prewarm:request "unknown" to begin with.
    """
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety (round 6): see PrewarmIdleCleanupReviewFixTests.setUp.
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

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
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety (round 6): see PrewarmIdleCleanupReviewFixTests.setUp.
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

    def _age_claim(self, dispatch, seconds):
        """Round 3 (S1): the real claim time lives in response_json
        ("claimedAt", written by claim_prewarm() itself), not
        dispatch.created_at -- back-date it there instead."""
        old = timezone.now() - timedelta(seconds=seconds)
        PiDispatch.objects.filter(pk=dispatch.pk).update(response_json=json.dumps({"claimedAt": old.isoformat()}))

    def test_stale_sent_dispatch_is_recovered_on_the_next_claim_prewarm_pass(self):
        result = session_result(self.owner, prewarm=True)
        claimed = worker.claim_prewarm()
        self.assertEqual(claimed.status, "sent")
        self._age_claim(claimed, worker.PREWARM_SENT_LOST_SECONDS + 30)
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

    def test_slow_queue_before_claim_does_not_make_an_otherwise_fresh_claim_look_lost(self):
        # Round 3 (S1), the actual bug being fixed: created_at is stamped
        # at create_session() time, before this dispatch is ever claimed --
        # a dispatch that sat "prepared" in the queue a long time (e.g.
        # the worker was busy with other operations) before finally being
        # claimed must not be treated as "lost" just because created_at
        # alone is already past the threshold; only time since the real
        # claim matters.
        result = session_result(self.owner, prewarm=True)
        prewarm_op = PiOperation.objects.get(session_id=result["session"]["id"], kind="environment:prewarm")
        old = timezone.now() - timedelta(seconds=worker.PREWARM_SENT_LOST_SECONDS + 30)
        PiDispatch.objects.filter(operation=prewarm_op, kind=worker.PREWARM_DISPATCH_KIND).update(created_at=old)
        # Claimed just now -- claim_prewarm() itself stamps a fresh
        # claimedAt regardless of how old created_at already was.
        claimed = worker.claim_prewarm()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.status, "sent")
        # A second claim_prewarm() pass must not recover this freshly
        # claimed row just because its created_at is old.
        second = worker.claim_prewarm()
        self.assertIsNone(second)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "sent")

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-stale-execute-review-key-1"})
    def test_execute_prewarm_skips_a_dispatch_already_stale_by_the_time_it_runs(self):
        result = session_result(self.owner, prewarm=True)
        claimed = worker.claim_prewarm()
        self._age_claim(claimed, worker.PREWARM_STALE_EXECUTE_SECONDS + 30)
        claimed.refresh_from_db()  # .update() does not refresh the in-memory object.
        with patch("ai_assistant.pi_transport.command") as fake:
            worker.execute_prewarm(claimed)
        fake.assert_not_called()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "prewarm_dispatch_stale"})

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-stale-execute-review-key-2"})
    def test_execute_prewarm_does_not_skip_a_dispatch_claimed_recently_even_with_an_old_created_at(self):
        # Round 3 (S1), the actual bug being fixed, mirrored on the
        # execute_prewarm() side: created_at alone being old (e.g. the
        # dispatch sat "prepared" in the queue a long time) must not make
        # a dispatch claimed moments ago look stale.
        result = session_result(self.owner, prewarm=True)
        prewarm_op = PiOperation.objects.get(session_id=result["session"]["id"], kind="environment:prewarm")
        old = timezone.now() - timedelta(seconds=worker.PREWARM_STALE_EXECUTE_SECONDS + 30)
        PiDispatch.objects.filter(operation=prewarm_op, kind=worker.PREWARM_DISPATCH_KIND).update(created_at=old)
        claimed = worker.claim_prewarm()  # Stamps a fresh claimedAt now.
        with patch("ai_assistant.pi_transport.command") as fake:
            fake.return_value = {"status": "idle", "state": {}, "skills": [], "events": [], "hasMore": False,
                "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            worker.execute_prewarm(claimed)
        fake.assert_called_once()
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": False})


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


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmEndToEndChainReviewFixTests(TestCase):
    """Round 3 end-to-end chain (explicitly requested): create_session
    (prewarm) -> execute_prewarm (success and session_limit variants) ->
    several cleanup sweeps (clean at most once; the failed/session_limit
    variant never disposes) -> the real first prompt's own perform()
    succeeds without ever freezing the session.
    """
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety (round 6): see PrewarmIdleCleanupReviewFixTests.setUp.
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

    def _run_perform_create_prompt(self, session_id, *, create_result):
        """Runs worker.perform() for the real first prompt through to a
        normal settled completion, with heartbeat suppressed and
        runner_dispatch faked for exactly the two commands perform() sends
        (create, then prompt) -- the same pattern test_pi_runtime.py's own
        test_worker_prioritizes_abort_over_pending_bridge_and_continues_
        same_environment uses. Returns the real PiOperation row, refreshed
        after perform() returns.
        """
        from . import pi_worker as worker_module
        prompt_result = service.prompt(session_id, {"clientRequestId": "first-real-prompt", "message": "合成问题"}, self.owner)
        op = worker.claim()
        commands = []
        def runner(operation, command, payload, **kwargs):
            commands.append(command)
            if command == "create":
                return create_result
            self.assertEqual(command, "prompt")
            return {"status": "settled", "events": [{**worker_module.identity(op), "eventSeq": 1, "type": "agent_settled"}],
                "files": [], "filesCollected": True,
                "terminalReceipt": {"operationId": op.id, "status": "settled", "eventSeq": 1, "files": []}}
        with patch.object(worker_module, "heartbeat"), patch.object(worker_module, "runner_dispatch", side_effect=runner), \
                patch("ai_assistant.pi_transport.command", return_value={}):
            worker_module.perform(op)
        self.assertEqual(commands[0], "create")
        op.refresh_from_db()
        return op

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-e2e-chain-review-key-01"})
    def test_successful_prewarm_cleaned_once_then_first_prompt_succeeds_without_freeze(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")

        # Step 1: execute_prewarm, success variant.
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake_create:
            fake_create.return_value = {"status": "idle", "state": {}, "skills": [], "events": [], "hasMore": False,
                "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            worker.execute_prewarm(claimed)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": False})

        # Step 2: several cleanup sweeps -- must dispose/clean exactly once.
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        disposed_count = 0
        for _ in range(4):
            with patch("ai_assistant.pi_transport.command") as fake_dispose:
                fake_dispose.return_value = {"status": "disposed"}
                disposed_count += worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(disposed_count, 1)
        cleanup_marker = PiDispatch.objects.get(operation=prewarm_op, kind=worker.PREWARM_CLEANUP_DISPATCH_KIND,
            request_id=worker.PREWARM_CLEANUP_REQUEST_ID)
        self.assertEqual(json.loads(cleanup_marker.response_json), {"disposed": True})
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.generation, 2)
        self.assertEqual(session.status, "idle")  # Never frozen by the sweep itself.

        # Step 3: the real first prompt's own perform() -- its own
        # create()->dispose_environment(previous, current=op) step must
        # hit the cleanup sweep's own cached control:rotate dispatch, never
        # re-dispatch a real `dispose`, and the operation must settle
        # normally with no freeze anywhere in the chain.
        op = self._run_perform_create_prompt(session_id, create_result={"status": "idle", "state": {"commands": []},
            "skills": [], "events": [], "hasMore": False, "files": [], "filesCollected": False,
            "terminalReceipt": None, "pendingGatewayRequests": []})
        self.assertEqual(op.status, "succeeded")
        self.assertEqual(op.error_code, "")
        session.refresh_from_db()
        self.assertEqual(session.status, "idle")
        self.assertNotEqual(session.status, "unknown")
        self.assertNotEqual(session.status, "frozen")

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-e2e-chain-review-key-02"})
    def test_session_limit_prewarm_never_disposed_marked_done_then_first_prompt_succeeds_without_freeze(self):
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")

        # Step 1: execute_prewarm, session_limit (known rejection) variant
        # -- the Runner refuses before ever registering a session for this
        # workspace_key.
        from .pi_transport import SessionLimitRejected
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command", side_effect=SessionLimitRejected()):
            worker.execute_prewarm(claimed)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, "completed")
        self.assertEqual(json.loads(claimed.response_json), {"skipped": True, "reason": "prewarm_create_failed"})
        runner_create = PiDispatch.objects.get(operation=prewarm_op, kind="runner:create", request_id="prewarm-create")
        self.assertEqual(runner_create.status, "completed")
        self.assertEqual(runner_create.error_code, "pi_session_limit")

        # Step 2: several cleanup sweeps -- review fix F2: this prewarm was
        # never actually registered at the Runner, so the sweep must never
        # attempt a dispose (which would hit session_unavailable there and
        # leave an unknown control:rotate row for the real prompt to trip
        # on) -- just mark it done, no generation bump, no dispose call.
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        disposed_count = 0
        for _ in range(4):
            with patch("ai_assistant.pi_transport.command") as fake_dispose:
                disposed_count += worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
            fake_dispose.assert_not_called()
        self.assertEqual(disposed_count, 0)
        cleanup_marker = PiDispatch.objects.get(operation=prewarm_op, kind=worker.PREWARM_CLEANUP_DISPATCH_KIND,
            request_id=worker.PREWARM_CLEANUP_REQUEST_ID)
        self.assertEqual(json.loads(cleanup_marker.response_json), {"disposed": False})
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.generation, 1)  # Never bumped -- nothing real to dispose.
        self.assertEqual(session.status, "idle")

        # Step 3: the real first prompt's own perform() -- generation was
        # never bumped by the sweep, so this op's own create() dispatch
        # runs against generation 1 same as if the prewarm had never
        # existed; no dispose_environment(previous, ...) call happens at
        # all (no earlier generation exists), so there is nothing to trip
        # pi_cleanup_unknown on. Settles normally, no freeze.
        op = self._run_perform_create_prompt(session_id, create_result={"status": "idle", "state": {"commands": []},
            "skills": [], "events": [], "hasMore": False, "files": [], "filesCollected": False,
            "terminalReceipt": None, "pendingGatewayRequests": []})
        self.assertEqual(op.status, "succeeded")
        self.assertEqual(op.error_code, "")
        session.refresh_from_db()
        self.assertEqual(session.status, "idle")
        self.assertNotEqual(session.status, "unknown")
        self.assertNotEqual(session.status, "frozen")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class SessionCreatingRejectedWorkspaceInitReviewFixTests(TestCase):
    """Suggestion S2: pi_workspace.py's own workspace-init path (control()'s
    needs_init branch) and _rotate() must also treat SessionCreatingRejected
    as a known, retryable rejection -- routed through fail_before_prompt the
    same way SessionLimitRejected already is -- instead of falling through
    to the generic unknown/freeze branch.
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user

    def test_control_init_on_a_prewarmed_session_handles_session_creating_rejected_without_freezing(self):
        from .pi_transport import SessionCreatingRejected
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        # A prewarm-only session has a terminal environment:prewarm
        # operation but an "uninitialized" PiWorkspace row -- the exact
        # shape control()'s own needs_init branch treats as "needs a real
        # workspace:init create", the same path a workspace-panel read
        # (e.g. "tree") on a freshly prewarmed session would take.
        with patch.object(workspace, "_create_environment", side_effect=SessionCreatingRejected()):
            with self.assertRaises(SessionCreatingRejected):
                workspace.control(session_id, {"clientRequestId": "tree-1", "command": "tree", "payload": {}}, self.owner)
        session = PiSession.objects.get(pk=session_id)
        # Never frozen/unknown -- fail_before_prompt's own idle/active_
        # operation_id reset ran instead of the generic freeze() branch.
        self.assertNotEqual(session.status, "frozen")
        self.assertNotEqual(session.status, "unknown")

    def test_rotate_on_scope_change_handles_session_creating_rejected_without_freezing(self):
        from .pi_transport import SessionCreatingRejected
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        session = PiSession.objects.get(pk=session_id)
        pw, _ = PiWorkspace.objects.get_or_create(session=session, defaults={"generation": session.generation})
        pw.generation, pw.status = session.generation, "ready"
        pw.save(update_fields=["generation", "status"])
        operation = PiOperation.objects.filter(session=session, kind="environment:prewarm").first()
        row = PiControl.objects.create(id=uid("pi-control"), session=session, operation=operation,
            client_request_id="control-reset-1", request_digest=digest({"x": 1}), epoch=session.epoch,
            generation=session.generation, control_seq=1, command="reset", status="queued")
        # _rotate() disposes the *previous* generation's environment before
        # ever reaching _create_environment() for the new one -- a real
        # dispose round-trip for the prewarm op itself, unrelated to the
        # rejection under test here.
        with patch("ai_assistant.pi_transport.command", return_value={"status": "disposed"}), \
                patch.object(workspace, "_create_environment", side_effect=SessionCreatingRejected()):
            with self.assertRaises(SessionCreatingRejected):
                workspace._rotate(row, session, pw, operation, self.owner)
        session.refresh_from_db()
        self.assertNotEqual(session.status, "frozen")
        self.assertNotEqual(session.status, "unknown")
        self.assertEqual(row.status, "failed")
        self.assertEqual(row.error_code, "pi_session_creating")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PrewarmCleanupDisposeFailureReviewFixTests(TestCase):
    """Round 4 review fix (F1 residual): a cleanup dispose that itself
    raises/ends "unknown" (Runner restarted mid-dispose, a transport
    timeout) must still:
    - be marked done so the session is never reselected by a later sweep
      pass (no unbounded generation/dispatch growth), and
    - never freeze the user's real first prompt -- perform() retries the
      exact same dispose once and treats either "now disposed" or
      "Runner reports no such session" as cleaned.
    """
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # Release-order safety (round 6): see PrewarmIdleCleanupReviewFixTests.setUp.
        self.enterContext(patch("ai_assistant.pi_transport.runner_supports", return_value=True))

    def _prewarm_registered_session(self):
        """A prewarm session whose own runner:create already succeeded
        (review fix F2's own registration gate), ready for the idle
        cleanup sweep to actually attempt a dispose.
        """
        result = session_result(self.owner, prewarm=True)
        session_id = result["session"]["id"]
        prewarm_op = PiOperation.objects.get(session_id=session_id, kind="environment:prewarm")
        claimed = worker.claim_prewarm()
        with patch("ai_assistant.pi_transport.command") as fake_create:
            fake_create.return_value = {"status": "idle", "state": {}, "skills": [], "events": [], "hasMore": False,
                "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            worker.execute_prewarm(claimed)
        PiSession.objects.filter(pk=session_id).update(updated_at=timezone.now() - timedelta(minutes=16))
        return session_id, prewarm_op

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-failure-review-key-01"})
    def test_failed_cleanup_dispose_is_marked_done_and_never_regrows_generation_or_dispatches(self):
        session_id, prewarm_op = self._prewarm_registered_session()

        # First sweep pass: the dispose itself raises (e.g. the Runner
        # restarted mid-dispose) -- generation is bumped once (to 2) as
        # part of this same pass, then the dispose fails.
        with patch("ai_assistant.pi_transport.command", side_effect=RuntimeError("synthetic runner restart")):
            first_pass = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        self.assertEqual(first_pass, 0)  # Never counted -- the dispose did not actually succeed.
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.generation, 2)
        dispatch_count_after_first_pass = PiDispatch.objects.count()
        cleanup_marker = PiDispatch.objects.get(operation=prewarm_op, kind=worker.PREWARM_CLEANUP_DISPATCH_KIND,
            request_id=worker.PREWARM_CLEANUP_REQUEST_ID)
        self.assertEqual(cleanup_marker.status, "completed")
        self.assertEqual(json.loads(cleanup_marker.response_json), {"disposed": "unknown"})
        rotate_dispatch = PiDispatch.objects.get(operation=prewarm_op, kind="control:rotate", request_id="generation-2")
        self.assertEqual(rotate_dispatch.status, "unknown")

        # Round 4's actual bug being fixed: two more sweep passes must
        # neither reselect this session (the F1 dedicated marker, now
        # always written) nor bump generation again (the new generation=
        # F(...) exclusion, belt-and-suspenders with the marker) nor
        # create any further dispatch rows.
        for _ in range(2):
            with patch("ai_assistant.pi_transport.command") as fake:
                cleaned = worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
            fake.assert_not_called()
            self.assertEqual(cleaned, 0)
        self.assertEqual(PiSession.objects.get(pk=session_id).generation, 2)
        self.assertEqual(PiDispatch.objects.count(), dispatch_count_after_first_pass)

    def _run_first_prompt_after_stuck_cleanup(self, session_id, *, runner_dispose_response):
        """The real first prompt's own perform() -- its create() dispatch
        is faked directly (never reaches a real Runner); the dispose
        retry for the stuck prewarm cleanup goes through the real
        _resolve_stuck_prewarm_cleanup_dispose()/pi_transport.command
        path, faked only at the raw HTTP/transport boundary via
        runner_dispose_response (a callable: takes the request dict,
        returns a result dict or raises).
        """
        from . import pi_worker as worker_module
        prompt_result = service.prompt(session_id, {"clientRequestId": "first-real-prompt", "message": "合成问题"}, self.owner)
        op = worker.claim()
        commands = []
        def runner(operation, command, payload, **kwargs):
            commands.append(command)
            if command == "create":
                return {"status": "idle", "state": {"commands": []}, "skills": [], "events": [], "hasMore": False,
                    "files": [], "filesCollected": False, "terminalReceipt": None, "pendingGatewayRequests": []}
            self.assertEqual(command, "prompt")
            return {"status": "settled", "events": [{**worker_module.identity(op), "eventSeq": 1, "type": "agent_settled"}],
                "files": [], "filesCollected": True,
                "terminalReceipt": {"operationId": op.id, "status": "settled", "eventSeq": 1, "files": []}}
        with patch.object(worker_module, "heartbeat"), patch.object(worker_module, "runner_dispatch", side_effect=runner), \
                patch("ai_assistant.pi_transport.command", side_effect=runner_dispose_response):
            worker_module.perform(op)
        op.refresh_from_db()
        return op

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-failure-review-key-02"})
    def test_first_prompt_succeeds_without_freeze_when_runner_now_reports_disposed(self):
        session_id, prewarm_op = self._prewarm_registered_session()
        with patch("ai_assistant.pi_transport.command", side_effect=RuntimeError("synthetic runner restart")):
            worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        rotate_dispatch = PiDispatch.objects.get(operation=prewarm_op, kind="control:rotate", request_id="generation-2")
        self.assertEqual(rotate_dispatch.status, "unknown")

        def runner_dispose_response(request):
            self.assertEqual(request["command"], "dispose")
            self.assertEqual(request["operationId"], prewarm_op.id)
            return {"status": "disposed", **{k: request[k] for k in ("operationId", "ownerId", "conversationId", "epoch", "generation", "seq")}}

        op = self._run_first_prompt_after_stuck_cleanup(session_id, runner_dispose_response=runner_dispose_response)
        self.assertEqual(op.status, "succeeded")
        self.assertEqual(op.error_code, "")
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.status, "idle")
        rotate_dispatch.refresh_from_db()
        self.assertEqual(rotate_dispatch.status, "completed")

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-failure-review-key-03"})
    def test_first_prompt_succeeds_without_freeze_when_runner_reports_no_such_session(self):
        from .pi_transport import DisposeSessionUnavailable
        session_id, prewarm_op = self._prewarm_registered_session()
        with patch("ai_assistant.pi_transport.command", side_effect=RuntimeError("synthetic runner restart")):
            worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        rotate_dispatch = PiDispatch.objects.get(operation=prewarm_op, kind="control:rotate", request_id="generation-2")
        self.assertEqual(rotate_dispatch.status, "unknown")

        def runner_dispose_response(request):
            self.assertEqual(request["command"], "dispose")
            raise DisposeSessionUnavailable()

        op = self._run_first_prompt_after_stuck_cleanup(session_id, runner_dispose_response=runner_dispose_response)
        self.assertEqual(op.status, "succeeded")
        self.assertEqual(op.error_code, "")
        session = PiSession.objects.get(pk=session_id)
        self.assertEqual(session.status, "idle")
        rotate_dispatch.refresh_from_db()
        self.assertEqual(rotate_dispatch.status, "completed")

    @patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-prewarm-cleanup-failure-review-key-04"})
    def test_first_prompt_still_freezes_if_the_retry_itself_still_cannot_resolve(self):
        # Negative control: a genuinely still-unresolved retry (neither
        # disposed nor session_unavailable) must still fail closed exactly
        # like before this fix -- the narrow retry is not a blanket bypass.
        session_id, prewarm_op = self._prewarm_registered_session()
        with patch("ai_assistant.pi_transport.command", side_effect=RuntimeError("synthetic runner restart")):
            worker.cleanup_idle_unprompted_prewarm_sessions(idle_seconds=900, limit=8)
        rotate_dispatch = PiDispatch.objects.get(operation=prewarm_op, kind="control:rotate", request_id="generation-2")
        self.assertEqual(rotate_dispatch.status, "unknown")

        def runner_dispose_response(request):
            self.assertEqual(request["command"], "dispose")
            raise RuntimeError("still unreachable")

        op = self._run_first_prompt_after_stuck_cleanup(session_id, runner_dispose_response=runner_dispose_response)
        self.assertEqual(op.status, "unknown")
        rotate_dispatch.refresh_from_db()
        self.assertEqual(rotate_dispatch.status, "unknown")

    def test_resolve_stuck_dispose_is_a_no_op_for_a_non_prewarm_previous_operation(self):
        # Narrow-scope guard: a real prior generation (an operation the
        # user actually prompted) must never be treated as "equivalent to
        # disposed" just because the Runner reports no session -- only
        # ever applies to environment:prewarm.
        from . import pi_worker as worker_module
        from .pi_models import PiSession as SessionModel
        result = session_result(self.owner)
        session_id = result["session"]["id"]
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "合成问题"}, self.owner)
        real_op = PiOperation.objects.get(session_id=session_id, seq=1)
        with patch("ai_assistant.pi_transport.command") as fake:
            handled = worker_module._resolve_stuck_prewarm_cleanup_dispose(real_op, real_op)
        self.assertFalse(handled)
        fake.assert_not_called()
