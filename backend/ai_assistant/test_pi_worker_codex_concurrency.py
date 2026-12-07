"""Batch 2 item 2 (user decision): a Codex session's own collaborator-thread
model requests (gateway kind "codex_model") run through pi_worker.bridge()'s
own concurrent dispatch, backed by CodexBridgeConcurrency's thread pool --
never through pi_gateway.execute() directly, and never a provider/transport
call (pi_gateway.execute itself is patched out in every test here; its own
concurrency admission fence at the Django/PiDispatch layer is already
covered by test_pi_codex.py's test_fifth_concurrent_codex_model_dispatch_is_
admitted/test_sixth_concurrent_codex_model_dispatch_is_rejected). This file
only exercises pi_worker.bridge()/CodexBridgeConcurrency's own thread-pool
mechanics: real concurrency (proven with a controllable blocking fake),
in-flight de-duplication across repeated bridge() calls, per-request
immediate dispatch, exception propagation onto the main thread, and that a
Pi session's own single `model` dispatch stays fully synchronous/serial.
"""
import secrets
import threading
import time
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings

from . import pi_gateway as gateway, pi_service as service, pi_worker as worker
from . import test_pi_runtime as runtime_fixture
from . import tests as domain
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import AiError, canonical, mutation


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexBridgeConcurrencyUnitTests(runtime_fixture.PiRuntimeTests):
    """Drives CodexBridgeConcurrency/bridge() directly against a real,
    running Codex PiOperation (so identity(op) matches and runner_dispatch's
    own PiDispatch bookkeeping is real), without going through perform()'s
    whole polling loop -- the loop itself (calling bridge() once per pass,
    checking raise_first_error(), shutting the pool down in finally) is
    covered separately below by CodexBridgePerformIntegrationTests.
    """
    def codex_session(self, **kwargs):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        return self.session(engine="codex", **kwargs)

    def running_codex(self):
        session_id = self.codex_session()
        return self.running(session_id=session_id, modelId=self.model.id)

    def gateway_request(self, op, token, request_id, **kwargs):
        from . import pi_native
        return {**worker.identity(op), "kind": "codex_model", "requestId": request_id, "capability": token,
            "body": {"model": "operation-model", "input": []}, "admission": pi_native.admission(op), **kwargs}

    def test_five_requests_are_genuinely_concurrent_proven_with_a_blocking_fake(self):
        # A fake execute() that blocks on a shared Barrier until all 5 have
        # actually entered the call at once -- this can only ever unblock
        # if all 5 are truly running inside pi_gateway.execute() at the
        # same time (not merely queued/submitted), proving real concurrency
        # rather than just "5 futures exist".
        op, token = self.running_codex()
        barrier = threading.Barrier(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES, timeout=10)
        entered = []

        def fake_execute(payload, nonce):
            entered.append(payload["requestId"])
            barrier.wait()  # Raises BrokenBarrierError on timeout if fewer than 5 ever arrive together.
            return {"id": "resp", "events": [], "usage": {}}

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, f"req-{i}") for i in range(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)]
            with patch.object(gateway, "execute", side_effect=fake_execute), \
                    patch.object(worker, "runner_dispatch", return_value={}) as dispatched:
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                # All 5 futures were merely submitted by the line above (submit()
                # never blocks) -- wait for them all to actually finish (the
                # barrier itself already proved they were concurrent; this
                # join is just to observe the end state deterministically).
                concurrency.shutdown()
            self.assertEqual(sorted(entered), sorted(f"req-{i}" for i in range(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)))
            self.assertEqual(dispatched.call_count, gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        finally:
            concurrency.shutdown()

    def test_sixth_request_waits_for_a_free_pool_slot_rather_than_running_immediately(self):
        # The pool itself (not just the Django-layer admission fence,
        # already covered in test_pi_codex.py) is bounded at
        # CODEX_MAX_CONCURRENT_MODEL_DISPATCHES -- a 6th submission must
        # not start executing until one of the first 5 releases its slot.
        op, token = self.running_codex()
        release = threading.Event()
        started = []
        finished = []

        def fake_execute(payload, nonce):
            started.append(payload["requestId"])
            if payload["requestId"] != "req-5":
                release.wait(5)
            finished.append(payload["requestId"])
            return {"id": "resp", "events": [], "usage": {}}

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, f"req-{i}") for i in range(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES + 1)]
            with patch.object(gateway, "execute", side_effect=fake_execute), \
                    patch.object(worker, "runner_dispatch", return_value={}):
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                time.sleep(0.3)  # Let the first 5 actually enter fake_execute and block.
                self.assertEqual(len(started), gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES,
                    "the 6th must not have started while the pool's 5 slots are all still occupied")
                self.assertNotIn("req-5", started)
                release.set()
                concurrency.shutdown()
            self.assertIn("req-5", started)
        finally:
            release.set()
            concurrency.shutdown()

    def test_each_request_dispatches_back_immediately_on_its_own_completion_not_waiting_for_the_others(self):
        op, token = self.running_codex()
        slow_release = threading.Event()
        dispatch_order = []

        def fake_execute(payload, nonce):
            if payload["requestId"] == "slow":
                slow_release.wait(5)
            return {"id": "resp-" + payload["requestId"], "events": [], "usage": {}}

        def fake_dispatch(op_arg, command, dispatch_payload, **kwargs):
            dispatch_order.append(dispatch_payload["requestId"])
            return {}

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, "slow"), self.gateway_request(op, token, "fast")]
            with patch.object(gateway, "execute", side_effect=fake_execute), \
                    patch.object(worker, "runner_dispatch", side_effect=fake_dispatch):
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                # "fast" must dispatch back well before "slow" is released --
                # proves each worker thread calls runner_dispatch() for its
                # own result the moment it is ready, never waiting on the
                # others in the same batch.
                deadline = time.monotonic() + 5
                while "fast" not in dispatch_order and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertIn("fast", dispatch_order)
                self.assertNotIn("slow", dispatch_order)
                slow_release.set()
                concurrency.shutdown()
            self.assertEqual(dispatch_order, ["fast", "slow"])
        finally:
            slow_release.set()
            concurrency.shutdown()

    def test_same_requestid_is_never_submitted_twice_while_still_in_flight(self):
        # Models the real race this exists to prevent: the Runner's own
        # pendingGatewayRequests snapshot keeps listing a requestId until
        # its gateway_response dispatch is recorded -- perform()'s outer
        # while loop calls bridge() again on every ~0.5s poll, which would
        # otherwise see the same still-running requestId again.
        op, token = self.running_codex()
        release = threading.Event()
        call_count = {"n": 0}

        def fake_execute(payload, nonce):
            call_count["n"] += 1
            release.wait(5)
            return {"id": "resp", "events": [], "usage": {}}

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, "req-dup")]
            with patch.object(gateway, "execute", side_effect=fake_execute), \
                    patch.object(worker, "runner_dispatch", return_value={}):
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                time.sleep(0.2)  # Let the first submission actually enter fake_execute.
                # Second bridge() call, same still-in-flight requestId -- the
                # Runner's own state snapshot would legitimately look exactly
                # like this while the first thread is still running.
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                release.set()
                concurrency.shutdown()
            self.assertEqual(call_count["n"], 1, "pi_gateway.execute must never be called twice for the same still-in-flight requestId")
        finally:
            release.set()
            concurrency.shutdown()

    def test_an_exception_in_a_worker_thread_is_captured_and_reraised_by_raise_first_error(self):
        op, token = self.running_codex()

        def fake_execute(payload, nonce):
            raise AiError("合成失败", "pi_gateway_unknown", 503)

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, "req-fails")]
            with patch.object(gateway, "execute", side_effect=fake_execute):
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                concurrency.shutdown()
                with self.assertRaises(AiError) as caught:
                    concurrency.raise_first_error()
                self.assertEqual(caught.exception.code, "pi_gateway_unknown")
                # Popped: a second call finds nothing left to re-raise.
                concurrency.raise_first_error()
        finally:
            concurrency.shutdown()

    def test_raise_first_error_or_none_pops_and_returns_without_raising(self):
        # Suggestion item (2026-12-07 review): perform()'s own finally block
        # uses the non-raising variant (after shutdown() has already joined
        # every worker thread, the operation has already reached its own
        # terminal outcome and a raise there could no longer change it) --
        # this proves it pops the same captured error raise_first_error
        # itself pops (never returned twice), just without raising it.
        op, token = self.running_codex()

        def fake_execute(payload, nonce):
            raise AiError("合成失败", "pi_gateway_unknown", 503)

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, "req-fails-late")]
            with patch.object(gateway, "execute", side_effect=fake_execute):
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                concurrency.shutdown()
                late = concurrency.raise_first_error_or_none()
                self.assertIsInstance(late, AiError)
                self.assertEqual(late.code, "pi_gateway_unknown")
                self.assertIsNone(concurrency.raise_first_error_or_none(), "popped: a second call finds nothing left")
        finally:
            concurrency.shutdown()

    def test_cancellation_inside_a_worker_thread_sends_no_gateway_response_same_as_the_old_inline_call(self):
        op, token = self.running_codex()

        def fake_execute(payload, nonce):
            raise service.PiWorkCanceled()

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, "req-canceled")]
            with patch.object(gateway, "execute", side_effect=fake_execute), \
                    patch.object(worker, "runner_dispatch") as dispatched:
                worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                concurrency.shutdown()
            dispatched.assert_not_called()
            concurrency.raise_first_error()  # Must not raise: PiWorkCanceled is swallowed, not captured as first_error.
        finally:
            concurrency.shutdown()

    def test_submit_propagates_the_calling_threads_cancellation_contextvar_to_the_worker_thread(self):
        # Suggestion item (2026-12-07 review): ThreadPoolExecutor.submit does
        # not copy the calling thread's contextvars by itself -- without
        # CodexBridgeConcurrency.submit's own contextvars.copy_context().run
        # wrapper, transport._cancel_check (set for this operation's whole
        # lifetime by pi_worker.main's execute_operation on the thread
        # bridge() itself runs on) would read back as unset inside the pool
        # worker thread. Proven directly against transport's own ContextVar,
        # not pi_gateway.execute (already faked out in every other test in
        # this file), so a regression here is caught even if execute() is
        # swapped for something else later.
        from . import transport
        op, token = self.running_codex()
        observed = []

        def fake_execute(payload, nonce):
            observed.append(transport._cancel_check.get())
            return {"id": "resp", "events": [], "usage": {}}

        def marker_check():
            return False

        concurrency = worker.CodexBridgeConcurrency(gateway.CODEX_MAX_CONCURRENT_MODEL_DISPATCHES)
        try:
            pending = [self.gateway_request(op, token, "req-ctx")]
            with transport.request_cancellation(marker_check):
                with patch.object(gateway, "execute", side_effect=fake_execute), \
                        patch.object(worker, "runner_dispatch", return_value={}):
                    worker.bridge(op, {"pendingGatewayRequests": pending}, engine="codex", concurrency=concurrency)
                    concurrency.shutdown()
            self.assertEqual(observed, [marker_check], "the worker thread must see the submitting thread's own _cancel_check, not the ContextVar default")
        finally:
            concurrency.shutdown()

    def test_pi_session_model_dispatch_stays_fully_synchronous_no_concurrency_object_involved(self):
        # Zero-regression: a Pi session's own `model` kind must still run
        # through the exact old inline execute()-then-runner_dispatch()
        # call, never submitted to any thread pool -- bridge() is called
        # with engine="pi" (the default) and concurrency=None the same way
        # perform() only ever does for a Pi operation.
        op, token = self.running()
        from . import pi_native
        pending = [{**worker.identity(op), "kind": "model", "requestId": "pi-req-1", "capability": token,
            "messages": [{"role": "user", "content": "hi"}], "tools": [], "admission": pi_native.admission(op)}]
        calling_thread = []

        def fake_execute(payload, nonce):
            calling_thread.append(threading.get_ident())
            return {"id": "resp", "events": [], "usage": {}}

        with patch.object(gateway, "execute", side_effect=fake_execute), \
                patch.object(worker, "runner_dispatch", return_value={}) as dispatched:
            worker.bridge(op, {"pendingGatewayRequests": pending})  # engine/concurrency both default.
        self.assertEqual(calling_thread, [threading.get_ident()], "a Pi dispatch must run on the calling thread itself, never a worker thread")
        self.assertEqual(dispatched.call_count, 1)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexBridgePerformIntegrationTests(TransactionTestCase):
    """Drives the real perform() loop end to end for a Codex prompt
    operation with multiple concurrent codex_model requests queued at once,
    proving CodexBridgeConcurrency's full lifecycle (creation, per-pass
    raise_first_error(), shutdown() in finally) wired correctly into
    perform() itself -- transport mocked, pi_gateway.execute() faked (no
    Docker/provider calls), everything else real.

    Deliberately TransactionTestCase, not TestCase (same reasoning as
    test_pi_codex.py's own CodexMcpAuthorizeTransactionTests): TestCase
    wraps the whole test body in one outer transaction.atomic() on the
    *main* thread's own connection, which this project's own sqlite3 test
    database (an in-memory, cache=shared database -- confirmed by direct
    repro: a second, unrelated thread's own brand-new connection reading a
    row the main thread's TestCase-wrapper transaction has merely SELECTed,
    not even written, already raises "database is locked" under TestCase)
    cannot tolerate once a second real OS thread (any of CodexBridge
    Concurrency's own worker threads) opens its own separate connection
    against the same tables. TransactionTestCase commits each test's own
    writes directly and tears down by flushing tables instead, so there is
    no such outer-transaction-vs-worker-thread collision; the real target
    (PostgreSQL) was never affected by this at all (true row-level locking,
    not a single whole-database writer lock), so this is a test-harness
    choice only, not evidence of a difference in production behavior.
    """
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user
    call = domain.AiDomainTests.call
    session = runtime_fixture.PiRuntimeTests.session
    prompt = runtime_fixture.PiRuntimeTests.prompt
    running = runtime_fixture.PiRuntimeTests.running
    request = runtime_fixture.PiRuntimeTests.request

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        # runner_dispatch() encrypts every "create"/"prompt" dispatch
        # response at rest (pi_worker.py's own runner_dispatch, same as
        # every gateway dispatch) -- a real-shaped key is needed the same
        # way test_pi_codex_follow_up.py's own worker-driving test classes
        # already set one up for any test that reaches a completed
        # dispatch of any kind.
        key_patcher = patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "isolated-codex-concurrency-test-key-0123456789"})
        key_patcher.start()
        self.addCleanup(key_patcher.stop)

    def codex_session(self, **kwargs):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        return self.session(engine="codex", **kwargs)

    def test_perform_dispatches_multiple_concurrent_gateway_requests_and_settles_normally(self):
        # Drives the real perform() loop, real bridge()/CodexBridge
        # Concurrency wiring and real pi_native admission for 3 codex_model
        # requests submitted to the real thread pool at once -- proving
        # perform() wires the whole thing together correctly end to end
        # (thread-pool creation, concurrent submission, each worker's own
        # immediate dispatch on completion once fake_execute returns,
        # successful settle).
        #
        # runner_dispatch() itself is mocked here (not pi_gateway.execute,
        # which still runs for real against the fake_execute transport
        # stand-in below): real concurrent *execution* -- multiple requests
        # genuinely in flight inside pi_gateway.execute() at once -- is
        # already proven against a real connection-free path in
        # CodexBridgeConcurrencyUnitTests.test_five_requests_are_genuinely_
        # concurrent_proven_with_a_blocking_fake. Mocking runner_dispatch
        # here instead avoids a real multi-threaded write storm against
        # this project's own sqlite3 *test* database, which -- unlike the
        # real deployment's PostgreSQL -- uses one coarse whole-database
        # writer lock and cannot reliably tolerate 3 simultaneous real
        # writers (confirmed by direct, code-independent repro: a bare
        # threading.Thread reading an unrelated row while a second real
        # writer thread is mid-transaction already raises "database is
        # locked" on this test database, before any of pi_worker's own
        # code is even involved). This test's own job is perform()'s
        # wiring; it is not meant to re-prove either true concurrent
        # execution or real-database write correctness a second time.
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()
        request_ids = [f"concurrent-{i}" for i in range(3)]

        def transport(request, **kwargs):
            command = request["command"]
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            if command == "prompt":
                return {"status": "running", "state": {"pendingGatewayRequests": [
                    {**worker.identity(op), "kind": "codex_model", "requestId": rid, "capability": "tok",
                     "body": {}, "admission": {}} for rid in request_ids]}}
            if command == "ack":
                return {}
            # Settle once every request has had its own fake dispatch recorded.
            if all(rid in dispatched_ids for rid in request_ids):
                return {"status": "settled", "events": [{**worker.identity(op), "eventSeq": 1, "type": "agent_settled"}],
                    "files": [], "filesCollected": True,
                    "terminalReceipt": {"operationId": op.id, "status": "settled", "eventSeq": 1, "files": []}}
            return {"status": "running", "state": {"pendingGatewayRequests": [
                {**worker.identity(op), "kind": "codex_model", "requestId": rid, "capability": "tok",
                 "body": {}, "admission": {}} for rid in request_ids if rid not in dispatched_ids]}}

        barrier_entries = []
        dispatched_ids = set()
        dispatch_lock = threading.Lock()

        def fake_execute(payload, nonce):
            barrier_entries.append(payload["requestId"])
            return {"id": "resp-" + payload["requestId"], "events": [], "usage": {}}

        real_runner_dispatch = worker.runner_dispatch

        def fake_dispatch(op_arg, command, dispatch_payload, **kwargs):
            if command != "gateway_response":
                # "create"/"prompt"/"ack"/"abort" all run on the single main
                # loop thread (never concurrently with each other, so no
                # SQLite multi-writer hazard here) and need the real
                # function so it actually reaches the (also patched)
                # pi_transport.command transport stand-in above for its own
                # shaped response -- only the worker threads' own
                # gateway_response writes (the one call genuinely reachable
                # from 3 different threads at once here) are faked out.
                return real_runner_dispatch(op_arg, command, dispatch_payload, **kwargs)
            with dispatch_lock:
                dispatched_ids.add(dispatch_payload["requestId"])
            return {}

        with patch.object(worker, "heartbeat"), patch.object(gateway, "execute", side_effect=fake_execute), \
                patch.object(worker, "runner_dispatch", side_effect=fake_dispatch), \
                patch("ai_assistant.pi_transport.command", side_effect=transport):
            worker.perform(op)
        final_op = PiOperation.objects.get(pk=op.pk)
        self.assertEqual(final_op.status, "succeeded", f"error_code={final_op.error_code}")
        self.assertEqual(sorted(set(barrier_entries)), sorted(request_ids))
        self.assertEqual(dispatched_ids, set(request_ids))

    def test_perform_surfaces_a_worker_thread_exception_through_freeze(self):
        session_id = self.codex_session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "第一轮", "modelId": self.model.id}, self.owner)
        op = worker.claim()

        def transport(request, **kwargs):
            command = request["command"]
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            if command == "prompt":
                return {"status": "running", "state": {"pendingGatewayRequests": [
                    {**worker.identity(op), "kind": "codex_model", "requestId": "will-fail", "capability": "tok", "body": {}, "admission": {}}]}}
            return {"status": "running", "state": {"pendingGatewayRequests": []}}

        def fake_execute(payload, nonce):
            raise AiError("合成提供商故障", "pi_gateway_unknown", 503)

        with patch.object(worker, "heartbeat"), patch.object(gateway, "execute", side_effect=fake_execute), \
                patch("ai_assistant.pi_transport.command", side_effect=transport):
            worker.perform(op)
        final_op = PiOperation.objects.get(pk=op.pk)
        self.assertEqual(final_op.status, "unknown")
        self.assertEqual(final_op.error_code, "pi_gateway_unknown")
        self.assertEqual(PiSession.objects.get(pk=session_id).status, "unknown")

    def test_pi_session_perform_never_constructs_a_concurrency_pool(self):
        session_id = self.session()
        service.prompt(session_id, {"clientRequestId": "p-1", "message": "Pi 任务"}, self.owner)
        op = worker.claim()

        def transport(request, **kwargs):
            command = request["command"]
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            if command == "prompt":
                return {"status": "running", "state": {"pendingGatewayRequests": []}}
            if command == "ack":
                return {}
            return {"status": "settled", "events": [{**worker.identity(op), "eventSeq": 1, "type": "agent_settled"}],
                "files": [], "filesCollected": True,
                "terminalReceipt": {"operationId": op.id, "status": "settled", "eventSeq": 1, "files": []}}

        with patch.object(worker, "heartbeat"), patch.object(worker, "CodexBridgeConcurrency") as pool_class, \
                patch("ai_assistant.pi_transport.command", side_effect=transport):
            worker.perform(op)
        pool_class.assert_not_called()
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "succeeded")
