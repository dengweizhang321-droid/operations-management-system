"""Backend-driven pre-warm (design doc 2026-12-09), Runner side: Broker.create's
prewarm/existing/wait/rebuild branches. Pure Python -- no real Docker, no real
Linux rootless broker. Session.start/bind/image_labels and every
docker-facing Broker method are stubbed; Broker.create() itself (the exact
logic under test) and the real Ledger/workspace_values plumbing are not.

Broker.__init__ itself requires posix/non-root/a real docker binary and
cannot be constructed here (see server.py's own os.name/getuid checks) --
FakeBroker below never calls it; it is a bare object carrying just the
attributes/methods create() actually touches, and Broker.create is invoked
as Broker.create(fake_broker, job), the same unbound-call technique
test_codex.py's own make_broker() fixture already relies on for Session/
CodexSession.
"""
import hashlib
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .protocol import decode, encode, workspace_key
from .server import Broker, Ledger, Session
from .workspace import init_ledger, value_get, value_set


def identity(**overrides):
    base = {'operationId': 'op-' + uuid.uuid4().hex, 'ownerId': 'fixture@example.invalid',
            'conversationId': 'conv-' + uuid.uuid4().hex, 'epoch': 1, 'generation': 1, 'seq': 1}
    base.update(overrides)
    return base


ADMISSION = {'mode': 'execute', 'modeRevision': 1, 'admissionEpoch': 1,
    'rootSessionId': 'root-fixture', 'treeVersion': 1, 'scopeSha256': 'a' * 64}
IMAGE_LABELS = {'teruisi.pi.workspace': '2', 'teruisi.pi.native-capabilities': '1', 'teruisi.pi.local-restore': '1'}


class PrewarmCreateTestCase(unittest.TestCase):
    """Common fixture: a real (tiny) Ledger in a private temp dir, wired into
    a FakeBroker whose every docker-facing method is a deterministic stub.
    Session.start/bind/image_labels are patched per-test (never real
    subprocess/RPC) so only Broker.create's own prewarm branching is
    exercised.
    """

    def make_broker(self, *, max_sessions=8, managed=None):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = Ledger(tmp / 'ledger.sqlite3')
        self.addCleanup(ledger.db.close)
        init_ledger(ledger)
        managed_ids = list(managed or [])
        existing_containers = set()  # Holds both the container name and its derived "<name>-id" form.

        def docker_command(args, raw=None, timeout=15, maximum=None):
            if args[0] == 'volume' and args[1] == 'ls':
                return b''
            if args[0] == 'volume' and args[1] == 'create':
                return b''
            if args[0] == 'create':
                name = args[args.index('--name') + 1]
                existing_containers.add(name)
                existing_containers.add(name + '-id')
                return (name + '-id').encode()
            if args[0] == 'rm':
                target = args[-1]
                existing_containers.discard(target)
                if target.endswith('-id'):
                    existing_containers.discard(target.removesuffix('-id'))
                else:
                    existing_containers.discard(target + '-id')
                return b''
            return b''

        def container_exists(name, by_id=False):
            return name in existing_containers

        def inspect(session):
            # The real Broker.inspect() has the side effect of setting
            # session.container_id -- replicated here since create()'s own
            # code (and the review-fix race checks) depend on it actually
            # being populated after this call, the same way it is in the
            # real flow.
            session.container_id = session.container + '-id'
            return {'Id': session.container_id}

        # schemaVersion 2 with zero skills avoids validate_manifest's
        # schemaVersion==1 hardcoded skill-id set check (protocol.py) --
        # this fixture never exercises skill selection itself.
        manifest = {'schemaVersion': 2, 'version': '1.0.0', 'skills': []}

        def transfer(session, payload):
            if payload.get('action') == 'manifest':
                return manifest
            return {'files': []}

        broker = SimpleNamespace(
            ledger=ledger, image='sha256:' + 'a' * 64, state=tmp,
            gateway_url='http://127.0.0.1:8112/api/ai/pi/gateway',
            namespace='pi-test', sessions={}, lock=threading.RLock(),
            limits={'workspaceBytes': 268435456, 'workspaceFiles': 5000, 'idleSeconds': 1800, 'maxSessions': max_sessions},
            skill_bundles={'1.0.0': manifest},
            docker_command=docker_command,
            container_exists=container_exists,
            managed_containers=lambda: list(managed_ids),
            save_session=lambda session: None,
            inspect=inspect,
            transfer=transfer,
            container_args=lambda session: ['create', '--name', session.container],
            update_skills=lambda session, version, selected, force=False: None,
        )
        # _discard_unknown_prewarm_and_rebuild is exactly the logic under
        # test in PrewarmUnknownRebuildTests -- bound for real (not
        # stubbed), the same unbound-descriptor-get technique as calling
        # Broker.create(broker, job) itself.
        broker._discard_unknown_prewarm_and_rebuild = Broker._discard_unknown_prewarm_and_rebuild.__get__(broker, Broker)
        # workspace_unresolved is pure ledger-querying logic (no docker
        # calls) -- bound for real so review-fix tests (item 6) can assert
        # on it directly.
        broker.workspace_unresolved = Broker.workspace_unresolved.__get__(broker, Broker)
        # _resolve_unknown_prewarm_dispose (review round 6, F1/F2) is the
        # exact logic PrewarmDisposeLedgerUnknownReviewFixTests exercises,
        # called from execute()'s own dispose branch -- bound for real,
        # same technique as the two methods above.
        broker._resolve_unknown_prewarm_dispose = Broker._resolve_unknown_prewarm_dispose.__get__(broker, Broker)
        return broker, existing_containers, managed_ids

    def job(self, **overrides):
        return {**identity(**overrides)}

    def create_job(self, *, prewarm=False, engine='pi', **overrides):
        return {**identity(**overrides), 'command': 'create',
            'payload': {'engine': engine, 'skillVersion': '1.0.0', 'skillIds': [],
                'admission': ADMISSION, **({'prewarm': True} if prewarm else {}), **overrides.get('payload', {})}}


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmBasicCreateTests(PrewarmCreateTestCase):
    def test_prewarm_create_builds_idle_session_without_bind_and_sets_marker(self):
        broker, containers, _ = self.make_broker()
        job = self.create_job(prewarm=True)
        bound = []
        with patch.object(Session, 'bind', lambda self, *a, **k: bound.append(True)):
            session = Broker.create(broker, job)
        self.assertEqual(session.phase, 'idle')
        self.assertEqual(bound, [])  # prewarm never binds a gateway/model.
        self.assertTrue(value_get(session, 'prewarmUnprompted'))
        self.assertIn(session.container, containers)

    def test_normal_create_binds_and_does_not_set_prewarm_marker(self):
        broker, containers, _ = self.make_broker()
        bound = []
        with patch.object(Session, 'bind', lambda self, *a, **k: bound.append(True)):
            job = self.create_job(prewarm=False, payload={'gateway': {'url': broker.gateway_url, 'capability': 'x' * 20}})
            session = Broker.create(broker, job)
        self.assertEqual(len(bound), 1)
        self.assertFalse(value_get(session, 'prewarmUnprompted', False))

    def test_prewarm_reserves_one_fewer_slot_than_maxsessions(self):
        broker, _, managed = self.make_broker(max_sessions=2)
        managed.append('some-other-container')  # one slot already used.
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            with self.assertRaises(ValueError) as caught:
                Broker.create(broker, self.create_job(prewarm=True))
        self.assertEqual(str(caught.exception), 'session_limit')

    def test_normal_create_still_allowed_at_the_same_occupancy_prewarm_would_reject(self):
        broker, _, managed = self.make_broker(max_sessions=2)
        managed.append('some-other-container')
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            job = self.create_job(prewarm=False, payload={'gateway': {'url': broker.gateway_url, 'capability': 'x' * 20}})
            session = Broker.create(broker, job)
        self.assertEqual(session.phase, 'idle')

    def test_prewarm_on_an_already_existing_session_is_a_pure_no_op(self):
        broker, _, _ = self.make_broker()
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            job = self.create_job(prewarm=False, payload={'gateway': {'url': broker.gateway_url, 'capability': 'x' * 20}})
            first = Broker.create(broker, job)
            first.skills = ['sentinel']
            # Same workspace_key (owner/conversation/epoch/generation
            # unchanged), a second call now carrying prewarm=true must never
            # touch skills/admission/bind -- just hand back the same object.
            second = Broker.create(broker, {**job, 'operationId': 'op-' + uuid.uuid4().hex,
                'payload': {**job['payload'], 'prewarm': True}})
        self.assertIs(second, first)
        self.assertEqual(second.skills, ['sentinel'])

    def test_first_real_prompt_create_clears_prewarm_marker_on_existing_session(self):
        broker, _, _ = self.make_broker()
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            prewarm_job = self.create_job(prewarm=True)
            prewarmed = Broker.create(broker, prewarm_job)
            self.assertTrue(value_get(prewarmed, 'prewarmUnprompted'))
            real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
                'payload': {**prewarm_job['payload'], 'gateway': {'url': broker.gateway_url, 'capability': 'x' * 20}}}
            del real_job['payload']['prewarm']
            resumed = Broker.create(broker, real_job)
        self.assertIs(resumed, prewarmed)
        self.assertFalse(value_get(resumed, 'prewarmUnprompted', False))


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmRaceWaitTests(PrewarmCreateTestCase):
    def test_real_create_waits_for_in_flight_prewarm_then_reuses_it(self):
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        key = workspace_key(prewarm_job)
        release = threading.Event()
        started = threading.Event()

        def slow_start(self, labels=None):
            started.set()
            release.wait(5)

        results = {}
        def run_prewarm():
            with patch.object(Session, 'start', slow_start):
                results['prewarm'] = Broker.create(broker, prewarm_job)
        thread = threading.Thread(target=run_prewarm)
        thread.start()
        started.wait(5)
        self.assertTrue(broker.sessions[key].prewarm_in_progress)
        self.assertEqual(broker.sessions[key].phase, 'creating')

        def run_real():
            with patch.object(Session, 'start', lambda self, labels=None: None), \
                    patch.object(Session, 'bind', lambda self, *a, **k: results.setdefault('bound', True)):
                real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
                    'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
                real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
                results['real'] = Broker.create(broker, real_job)
        real_thread = threading.Thread(target=run_real)
        real_thread.start()
        time.sleep(.2)  # Give run_real a moment to actually reach wait_event.wait().
        release.set()
        thread.join(timeout=5)
        real_thread.join(timeout=5)
        self.assertIs(results['real'], results['prewarm'])
        self.assertTrue(results.get('bound'))

    def test_dispose_racing_a_slow_prewarm_start_wins_and_prewarm_never_resurrects_idle(self):
        """Review fix item 7: session.start() runs entirely outside
        self.lock. A scope-change dispose (Django's own real create() path
        hitting this exact in-memory Session's `dispose` command) racing
        this exact prewarm could set phase='disposed', remove the
        container and pop this key out of self.sessions while start() was
        still running. The fix re-checks under lock right after start()
        returns: if that happened, the prewarm thread must stop the
        now-orphaned container and return without ever persisting
        phase='idle' (which would otherwise leave a ledger row claiming an
        idle, container-backed session that no longer exists).
        """
        broker, containers, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        key = workspace_key(prewarm_job)
        release = threading.Event()
        started = threading.Event()

        def slow_start(self, labels=None):
            started.set()
            release.wait(5)

        results = {}
        def run_prewarm():
            with patch.object(Session, 'start', slow_start):
                results['prewarm'] = Broker.create(broker, prewarm_job)
        thread = threading.Thread(target=run_prewarm)
        thread.start()
        started.wait(5)
        with broker.lock:
            session = broker.sessions[key]
            self.assertEqual(session.phase, 'creating')
            # Simulate the real dispose command's own effect on this exact
            # in-memory Session object (Broker.execute's own 'dispose'
            # branch): phase -> 'disposed', container removed, popped out
            # of self.sessions -- all while start() is still running.
            session.phase = 'disposed'
            broker.docker_command(['rm', '--force', session.container])
            broker.sessions.pop(key, None)
        release.set()
        thread.join(timeout=5)
        prewarmed_session = results['prewarm']
        self.assertIs(prewarmed_session, session)
        # Never resurrected: phase must stay 'disposed', never flipped back
        # to 'idle', and the container the dispose already removed must
        # stay removed (not silently left running by a prewarm that lost
        # the race).
        self.assertEqual(prewarmed_session.phase, 'disposed')
        self.assertNotIn(session.container, containers)
        self.assertIsNone(broker.sessions.get(key))

    def test_dispose_racing_a_slow_prewarm_start_stops_the_container_if_still_present(self):
        """Review fix item 7 (the other half): if the race instead left
        self.sessions[key] pointing at a *different* object (e.g. a rebuild
        already happened) by the time start() returns, this exact prewarm
        Session instance must still never resurrect phase='idle' for
        itself, and must clean up whatever container it itself was
        building (by its own real, inspect()-verified container_id) if
        that container is still around.
        """
        broker, containers, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        key = workspace_key(prewarm_job)
        release = threading.Event()
        started = threading.Event()

        def slow_start(self, labels=None):
            started.set()
            release.wait(5)

        results = {}
        def run_prewarm():
            with patch.object(Session, 'start', slow_start):
                results['prewarm'] = Broker.create(broker, prewarm_job)
        thread = threading.Thread(target=run_prewarm)
        thread.start()
        started.wait(5)
        with broker.lock:
            session = broker.sessions[key]
            # By this point in the real flow, self.inspect(session) has
            # already run (inside the earlier with self.lock: block, before
            # start()) and populated container_id for real -- reproduced
            # here directly since this fixture's own inspect() stub is a
            # fixed lambda, not state-tracking.
            self.assertIsNotNone(session.container_id)
            other = object.__new__(Session)
            broker.sessions[key] = other  # Different object now owns this key.
        release.set()
        thread.join(timeout=5)
        self.assertIs(results['prewarm'], session)
        self.assertEqual(session.phase, 'creating')  # Never flipped to 'idle'.
        self.assertNotIn(session.container_id, containers)
        self.assertIs(broker.sessions.get(key), other)

    def test_wait_times_out_and_then_rejects_as_known_retryable_session_creating(self):
        # A prewarm session stuck 'creating' forever (never sets its own
        # prewarm_done) must not hang this test for the real 45s -- patch
        # Event.wait itself to return immediately, simulating a timeout.
        # Review suggestion: this exact timeout shape (still 'creating'
        # after the one wait already happened) is now a distinct, known,
        # retryable 'session_creating' rejection -- not the generic
        # 'session_unavailable' every other busy/unknown/frozen cause
        # still uses (see PrewarmUnknownRebuildTests etc.), so pi_worker
        # never freezes the user's own session over a prewarm that was
        # simply still warming up.
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = Session(broker, prewarm_job, broker.namespace + '-' + workspace_key(prewarm_job)[:32], 'vol', [])
        session.prewarm_in_progress = True
        session.phase = 'creating'
        broker.sessions[workspace_key(prewarm_job)] = session
        with patch.object(session.prewarm_done, 'wait', lambda timeout=None: False):
            real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
                'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
            real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
            with self.assertRaises(ValueError) as caught:
                Broker.create(broker, real_job)
        self.assertEqual(str(caught.exception), 'session_creating')


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmUnknownRebuildTests(PrewarmCreateTestCase):
    def _unknown_prewarm_session(self, broker, prewarm_job):
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, prewarm_job)
        session.phase = 'unknown'
        session.container_id = session.container + '-id'
        return session

    def test_unknown_last_seq_zero_prewarm_is_discarded_and_rebuilt(self):
        broker, containers, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = self._unknown_prewarm_session(broker, prewarm_job)
        self.assertIn(session.container, containers)
        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        bound = []
        with patch.object(Session, 'bind', lambda self, *a, **k: bound.append(True)):
            rebuilt = Broker.create(broker, real_job)
        self.assertIsNot(rebuilt, session)
        self.assertEqual(rebuilt.phase, 'idle')
        self.assertEqual(len(bound), 1)
        self.assertIn(rebuilt.container, containers)

    def test_unknown_prewarm_with_real_prompt_history_is_never_discarded(self):
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = self._unknown_prewarm_session(broker, prewarm_job)
        session.last_seq = 1  # A real prompt ran before this session went unknown.
        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        with self.assertRaises(ValueError) as caught:
            Broker.create(broker, real_job)
        self.assertEqual(str(caught.exception), 'session_unavailable')

    def test_unknown_non_prewarm_session_is_never_discarded(self):
        broker, _, _ = self.make_broker()
        job = self.create_job(prewarm=False, payload={'gateway': {'url': 'http://127.0.0.1:8112/api/ai/pi/gateway', 'capability': 'x' * 20}})
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, job)
        session.phase = 'unknown'
        session.container_id = session.container + '-id'
        with self.assertRaises(ValueError) as caught:
            Broker.create(broker, {**job, 'operationId': 'op-' + uuid.uuid4().hex})
        self.assertEqual(str(caught.exception), 'session_unavailable')

    def test_unknown_prewarm_with_retained_shell_marker_is_never_discarded(self):
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = self._unknown_prewarm_session(broker, prewarm_job)
        value_set(session, 'retainedShell', {'sentinel': True})
        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        with self.assertRaises(ValueError) as caught:
            Broker.create(broker, real_job)
        self.assertEqual(str(caught.exception), 'session_unavailable')

    def test_discard_with_empty_container_id_still_removes_a_same_named_container_by_name(self):
        """Review fix item 5: a crash between a real `docker create`
        returning an id and this broker ever persisting it leaves
        container_id empty in the ledger row while a same-named container
        still exists on the host. The old (buggy) code only ever removed
        by container_id, so an empty one skipped `rm` entirely and then
        deleted the ledger row anyway -- orphaning that container for the
        rebuilt session's own `docker create` to collide with. The rebuilt
        session's own later `docker create` call under the identical name
        would otherwise either collide with the still-present old
        container or silently adopt it -- this asserts the old one was
        actually removed by name before the new one was ever created, not
        merely that a container exists again afterwards (which is true
        either way once the rebuild succeeds).
        """
        broker, containers, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = self._unknown_prewarm_session(broker, prewarm_job)
        session.container_id = None  # The crash-before-persisted-id shape.
        self.assertIn(session.container, containers)
        rm_calls = []
        original_docker_command = broker.docker_command
        def recording_docker_command(args, raw=None, timeout=15, maximum=None):
            if args[0] == 'rm':
                rm_calls.append(args[-1])
            return original_docker_command(args, raw=raw, timeout=timeout, maximum=maximum)
        broker.docker_command = recording_docker_command
        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            rebuilt = Broker.create(broker, real_job)
        self.assertIsNot(rebuilt, session)
        self.assertEqual(rebuilt.phase, 'idle')
        # The old (buggy) code never removed anything at all when
        # container_id was empty -- the fix must call `rm` by the exact
        # container *name* in that case.
        self.assertIn(session.container, rm_calls)

    def test_discard_fails_closed_when_the_container_cannot_be_verified_absent(self):
        """Review fix item 5 (negative control): if removal/verification
        genuinely fails (e.g. a stuck container the docker daemon refuses
        to remove), the ledger row must stay exactly as it was -- never
        deleted out from under a container that might still exist -- and
        the caller sees session_create_unknown, not a silent rebuild.
        """
        broker, containers, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = self._unknown_prewarm_session(broker, prewarm_job)
        session.container_id = None
        original_docker_command = broker.docker_command
        def stuck_docker_command(args, raw=None, timeout=15, maximum=None):
            if args[0] == 'rm':
                return b''  # "Succeeds" but never actually removes anything.
            return original_docker_command(args, raw=raw, timeout=timeout, maximum=maximum)
        broker.docker_command = stuck_docker_command
        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        with self.assertRaises(ValueError) as caught:
            Broker.create(broker, real_job)
        self.assertEqual(str(caught.exception), 'session_create_unknown')
        # The ledger row must still exist (never deleted) -- the session
        # object itself is still registered under the same key.
        self.assertIs(broker.sessions.get(workspace_key(prewarm_job)), session)

    def test_discard_resolves_the_stale_commands_ledger_row_for_the_same_workspace_key(self):
        """Review fix item 6: workspace_unresolved()'s own query 7 matches
        a `commands` row by workspace key alone (not only by operationId) --
        a stale 'unknown' row left behind by the discarded prewarm attempt
        would otherwise make the *rebuilt* session look permanently busy to
        wake/reclaim/upgrade forever, even though it shares nothing with
        that old attempt beyond the workspace key.
        """
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = self._unknown_prewarm_session(broker, prewarm_job)
        key = session.key
        with broker.ledger.lock, broker.ledger.db:
            broker.ledger.db.execute(
                "INSERT INTO commands (operation,command,digest,status,workspace) VALUES (?,?,?,?,?)",
                (prewarm_job['operationId'], 'create', 'stale-digest', 'unknown', key))
        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k2: v for k2, v in prewarm_job['payload'].items() if k2 != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            rebuilt = Broker.create(broker, real_job)
        self.assertFalse(broker.workspace_unresolved(rebuilt, 'unrelated-control-id'))
        with broker.ledger.lock:
            status = broker.ledger.db.execute(
                "SELECT status FROM commands WHERE operation=? AND command=?",
                (prewarm_job['operationId'], 'create')).fetchone()[0]
        self.assertEqual(status, 'discarded')


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmAdmissionMismatchTests(PrewarmCreateTestCase):
    """Task brief item 6: a real first prompt's own create()->bind()->
    admission.install() must still reject a stale admission snapshot the
    normal way (admission.py's pre-existing, prewarm-unaware logic) even
    when the session that snapshot targets was built by a prewarm create --
    prewarm's own create_payload installs an admission fence exactly like
    an ordinary create does (pi_worker.execute_prewarm's own
    native_admission(op) call), so nothing here is prewarm-specific; this
    just confirms prewarm never bypasses it.
    """
    MODEL = {'contextWindow': 65536, 'maxTokens': 8192, 'reasoning': True}

    def test_treeversion_only_increase_at_same_admission_epoch_is_rejected_on_real_bind(self):
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = Broker.create(broker, prewarm_job)
        self.assertEqual(session.phase, 'idle')

        real_job = {**prewarm_job, 'operationId': 'op-' + uuid.uuid4().hex,
            'payload': {k: v for k, v in prewarm_job['payload'].items() if k != 'prewarm'}}
        real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
        real_job['payload']['model'] = self.MODEL
        # Same admissionEpoch/modeRevision as the prewarm snapshot, only
        # treeVersion moved -- admission.install()'s own
        # "admissionEpoch unchanged but value != previous" branch. Reached
        # through Session.bind() on the *existing*-session rebind path,
        # which (same as before this task) is not wrapped by create()'s
        # own try/except session_create_unknown translation -- that only
        # ever wraps the brand-new-session build path below it -- so the
        # real admission.py error code propagates verbatim.
        real_job['payload']['admission'] = {**ADMISSION, 'treeVersion': ADMISSION['treeVersion'] + 1}
        with self.assertRaises(ValueError) as caught:
            Broker.create(broker, real_job)
        self.assertEqual(str(caught.exception), 'admission_epoch_changed')

    def test_matching_admission_snapshot_is_accepted_not_rejected(self):
        # The companion negative test above proves a *stale* admission
        # snapshot is rejected through the real create()->bind()->install()
        # path; the positive case (replaying the identical snapshot
        # install() already has, same shape prewarm's own create leaves
        # behind) only needs admission.install() itself -- the full real
        # bind() round-trip needs a live Pi RPC process this fixture does
        # not simulate.
        from pi_runner.admission import install
        broker, _, _ = self.make_broker()
        prewarm_job = self.create_job(prewarm=True)
        session = Broker.create(broker, prewarm_job)
        self.assertEqual(install(session, ADMISSION), ADMISSION)


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmFailureTests(PrewarmCreateTestCase):
    def test_prewarm_container_create_failure_sets_prewarm_done_and_does_not_raise_into_a_stuck_wait(self):
        broker, _, _ = self.make_broker()

        def failing_docker_command(args, raw=None, timeout=15, maximum=None):
            if args[0] == 'create':
                raise ValueError('docker_command_failed')
            return b''
        broker.docker_command = failing_docker_command
        job = self.create_job(prewarm=True)
        with self.assertRaises(ValueError):
            Broker.create(broker, job)
        session = broker.sessions[workspace_key(job)]
        self.assertTrue(session.prewarm_done.is_set())
        self.assertEqual(session.phase, 'unknown')

    def test_prewarm_start_failure_fails_closed_without_binding(self):
        broker, _, _ = self.make_broker()
        job = self.create_job(prewarm=True)

        def failing_start(self, labels=None):
            raise ValueError('synthetic_start_failure')
        bound = []
        with patch.object(Session, 'start', failing_start), \
                patch.object(Session, 'bind', lambda self, *a, **k: bound.append(True)):
            with self.assertRaises(ValueError) as caught:
                Broker.create(broker, job)
        self.assertEqual(str(caught.exception), 'session_create_unknown')
        self.assertEqual(bound, [])
        session = broker.sessions[workspace_key(job)]
        self.assertTrue(session.prewarm_done.is_set())
        self.assertFalse(session.prewarm_in_progress)


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmRebuildUnknownReferencesReviewFixTests(PrewarmCreateTestCase):
    """Review fix item 8: a Runner crash before `docker create` ever
    completed for a prewarm attempt leaves a ledger `sessions` row with
    status 'unknown' (Ledger.__init__'s own restart normalization), no
    container at all (never matched against managed_containers()), and
    the prewarmUnprompted marker already set (persisted *before* the
    create attempt, so it survives even this early a crash) -- rebuild_
    unknown_references()'s own second pass must discard that ghost row
    instead of leaving it to block a real create() on the same
    workspace_key forever (create()'s own ledger pre-check scans for any
    row at all with this workspace key, regardless of status).
    """
    def _insert_ghost_row(self, broker, job, *, prewarm_unprompted=True, extra_values=()):
        key = workspace_key(job)
        identity = {k: job[k] for k in ('operationId', 'ownerId', 'conversationId', 'epoch', 'generation', 'seq')}
        with broker.ledger.lock, broker.ledger.db:
            broker.ledger.db.execute(
                'INSERT INTO sessions (workspace,identity,container,volume,status,seq,container_id,image) VALUES (?,?,?,?,?,?,?,?)',
                (key, encode(identity), broker.namespace + '-' + key[:32], broker.namespace + '-' + key[:32] + '-workspace',
                    'unknown', 0, None, broker.image))
            if prewarm_unprompted:
                broker.ledger.db.execute('INSERT INTO workspace_values VALUES (?,?,?)', (key, 'prewarmUnprompted', encode(True)))
            for name, value in extra_values:
                broker.ledger.db.execute('INSERT INTO workspace_values VALUES (?,?,?)', (key, name, encode(value)))
        return key

    def test_ghost_prewarm_row_with_no_container_is_discarded_on_rebuild(self):
        broker, _, _ = self.make_broker()
        job = self.create_job(prewarm=True)
        key = self._insert_ghost_row(broker, job)
        Broker.rebuild_unknown_references(broker)
        self.assertNotIn(key, broker.sessions)
        with broker.ledger.lock:
            row = broker.ledger.db.execute('SELECT 1 FROM sessions WHERE workspace=?', (key,)).fetchone()
        self.assertIsNone(row)
        # The real first prompt's own create() must no longer see this
        # workspace key in the ledger pre-check scan at all.
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            real_job = {**job, 'payload': {k2: v for k2, v in job['payload'].items() if k2 != 'prewarm'}}
            real_job['payload']['gateway'] = {'url': broker.gateway_url, 'capability': 'x' * 20}
            session = Broker.create(broker, real_job)
        self.assertEqual(session.phase, 'idle')

    def test_ghost_row_with_a_real_prompt_history_is_never_discarded(self):
        # seq=1 (a real prompt already ran before this session somehow
        # went unknown with no container) must never be discarded --
        # neither cleanly adopted (no marker, so the ordinary `continue`
        # below just leaves it as an untouched, unresolved ledger row) nor
        # silently thrown away.
        broker, _, _ = self.make_broker()
        job = self.create_job(prewarm=True)
        key = workspace_key(job)
        identity = {k: job[k] for k in ('operationId', 'ownerId', 'conversationId', 'epoch', 'generation', 'seq')}
        with broker.ledger.lock, broker.ledger.db:
            broker.ledger.db.execute(
                'INSERT INTO sessions (workspace,identity,container,volume,status,seq,container_id,image) VALUES (?,?,?,?,?,?,?,?)',
                (key, encode(identity), broker.namespace + '-' + key[:32], broker.namespace + '-' + key[:32] + '-workspace',
                    'unknown', 1, None, broker.image))  # seq=1: a real prompt already ran.
            broker.ledger.db.execute('INSERT INTO workspace_values VALUES (?,?,?)', (key, 'prewarmUnprompted', encode(True)))
        Broker.rebuild_unknown_references(broker)
        self.assertNotIn(key, broker.sessions)
        with broker.ledger.lock:
            row = broker.ledger.db.execute('SELECT 1 FROM sessions WHERE workspace=?', (key,)).fetchone()
        self.assertIsNotNone(row)  # Still present -- never discarded.

    def test_ghost_row_without_prewarm_marker_is_never_discarded(self):
        broker, _, _ = self.make_broker()
        job = self.create_job(prewarm=True)
        key = self._insert_ghost_row(broker, job, prewarm_unprompted=False)
        Broker.rebuild_unknown_references(broker)
        self.assertNotIn(key, broker.sessions)
        with broker.ledger.lock:
            row = broker.ledger.db.execute('SELECT 1 FROM sessions WHERE workspace=?', (key,)).fetchone()
        self.assertIsNotNone(row)  # Still present -- never discarded.

    def test_ghost_row_with_retained_shell_marker_is_never_cleanly_discarded(self):
        broker, _, _ = self.make_broker()
        job = self.create_job(prewarm=True)
        key = self._insert_ghost_row(broker, job, extra_values=[('retainedShell', {'sentinel': True})])
        # retainedShell routes this into the "marker present" branch
        # instead of the clean discard the no-marker ghost-row case above
        # gets -- verify_retained() then fails against this fixture's fake
        # docker (no real container ever existed to verify), which this
        # function's own try/except turns into session.fail(...) (adopted
        # into self.sessions as 'unknown', revoked), never a silent
        # discard of the ledger row.
        Broker.rebuild_unknown_references(broker)
        self.assertIn(key, broker.sessions)
        self.assertEqual(broker.sessions[key].phase, 'unknown')
        with broker.ledger.lock:
            row = broker.ledger.db.execute('SELECT 1 FROM sessions WHERE workspace=?', (key,)).fetchone()
        self.assertIsNotNone(row)  # Still present -- never discarded.


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmDisposeLedgerUnknownReviewFixTests(PrewarmCreateTestCase):
    """Review fix round 5 (R1): Ledger.reserve() unconditionally rejects any
    cached (operationId, command) row whose status is already "unknown"
    with operation_unknown, regardless of command -- round 4's own
    Django-side retry (pi_worker._resolve_stuck_prewarm_cleanup_dispose)
    re-sends the identical `dispose` command expecting the Runner to
    actually re-evaluate it (disposed, or session_unavailable), but
    without this fix it always got operation_unknown back first and never
    reached that logic at all. Broker.execute()'s own dedicated dispose
    branch now clears a stuck "unknown" ledger row before Ledger.reserve()
    ever runs, but only when the target workspace is an unprompted
    prewarm (prewarmUnprompted set, last_seq==0) -- every other unknown
    dispose (a real, prompted environment) is untouched and still fails
    closed with operation_unknown.
    """

    def _dispose_job(self, create_job, session):
        return {**create_job, 'operationId': 'op-' + uuid.uuid4().hex, 'command': 'dispose', 'payload': {}, 'seq': max(session.last_seq, 1)}

    def _seed_unknown_dispose_row(self, broker, session, dispose_job):
        """Seeds a `commands` ledger row for (dispose_job['operationId'],
        "dispose") already "unknown" -- the exact shape a Runner crash/
        restart mid-dispose leaves behind -- with the *real* digest
        Ledger.reserve() will compute for this exact job, so a retry
        against it reaches the status check (operation_unknown) rather
        than being rejected earlier on a digest mismatch
        (operation_payload_changed), which would test something else
        entirely.
        """
        real_digest = hashlib.sha256(encode(dispose_job)).hexdigest()
        with broker.ledger.lock, broker.ledger.db:
            broker.ledger.db.execute(
                "INSERT INTO commands (operation,command,digest,status,workspace) VALUES (?,?,?,?,?)",
                (dispose_job['operationId'], 'dispose', real_digest, 'unknown', session.key))

    def test_unknown_dispose_on_an_unprompted_prewarm_reexecutes_and_disposes(self):
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        self.assertIn(session.container, containers)
        dispose_job = self._dispose_job(create_job, session)
        self._seed_unknown_dispose_row(broker, session, dispose_job)
        result = Broker.execute(broker, dispose_job)
        self.assertEqual(result['status'], 'disposed')
        self.assertEqual(session.phase, 'disposed')
        self.assertNotIn(session.container, containers)
        with broker.ledger.lock:
            status = broker.ledger.db.execute(
                "SELECT status FROM commands WHERE operation=? AND command=?",
                (dispose_job['operationId'], 'dispose')).fetchone()[0]
        self.assertEqual(status, 'complete')
        # F2: the re-run is recorded as a ledger.event, not just silently
        # discarded -- an audit trail for exactly this narrow exception.
        with broker.ledger.lock:
            kinds = [decode(raw)['type'] for _, raw in broker.ledger.db.execute(
                "SELECT event_seq,record FROM events WHERE workspace=?", (session.key,)).fetchall()]
        self.assertIn('prewarm_cleanup_dispose_unknown_rerun', kinds)

    def test_unknown_dispose_on_a_prompted_prewarm_still_fails_closed(self):
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        # A real prompt ran against this same session first -- the narrow
        # exception must never apply once that is true, even though the
        # session was originally built through the prewarm path.
        from pi_runner.workspace import value_set
        value_set(session, 'prewarmUnprompted', False)
        session.last_seq = 1
        dispose_job = self._dispose_job(create_job, session)
        self._seed_unknown_dispose_row(broker, session, dispose_job)
        with self.assertRaisesRegex(ValueError, 'operation_unknown'):
            Broker.execute(broker, dispose_job)
        # Never touched -- the stuck row, and the container, both survive
        # exactly as a real, prompted environment's own fail-closed
        # behavior requires.
        self.assertIn(session.container, containers)
        with broker.ledger.lock:
            status = broker.ledger.db.execute(
                "SELECT status FROM commands WHERE operation=? AND command=?",
                (dispose_job['operationId'], 'dispose')).fetchone()[0]
        self.assertEqual(status, 'unknown')

    def test_unknown_dispose_on_a_non_prewarm_session_still_fails_closed(self):
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=False, payload={'gateway': {'url': 'http://127.0.0.1:8112/api/ai/pi/gateway', 'capability': 'x' * 20}})
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        dispose_job = self._dispose_job(create_job, session)
        self._seed_unknown_dispose_row(broker, session, dispose_job)
        with self.assertRaisesRegex(ValueError, 'operation_unknown'):
            Broker.execute(broker, dispose_job)
        self.assertIn(session.container, containers)

    def test_unknown_dispose_for_a_different_operation_id_is_untouched(self):
        # The exception only ever clears the *exact* (operationId, "dispose")
        # row this call's own job identifies -- an unrelated stuck row for
        # a different operationId against the same workspace must never
        # be touched by this call.
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        dispose_job = self._dispose_job(create_job, session)
        self._seed_unknown_dispose_row(broker, session, dispose_job)
        other_job = self._dispose_job(create_job, session)
        self._seed_unknown_dispose_row(broker, session, other_job)
        Broker.execute(broker, dispose_job)
        with broker.ledger.lock:
            other_status = broker.ledger.db.execute(
                "SELECT status FROM commands WHERE operation=? AND command=?",
                (other_job['operationId'], 'dispose')).fetchone()[0]
        self.assertEqual(other_status, 'unknown')


@patch.object(Session, 'image_labels', lambda self: IMAGE_LABELS)
@patch.object(Session, 'start', lambda self, labels=None: None)
class PrewarmDisposeUnknownRunnerRestartReviewFixTests(PrewarmCreateTestCase):
    """Review fix round 6 (F1): round 5's own in-memory-only version of the
    dispose-unknown exception (PrewarmDisposeLedgerUnknownReviewFixTests
    above) only ever checked self.sessions.get(key) -- so it never fired
    at all for the one case it was actually meant to also cover: the
    Runner itself restarting mid-dispose. dispose's own command branch
    persists phase='disposed' before its own `rm --force`, and
    rebuild_unknown_references() never loads a 'disposed' row back into
    self.sessions, so after a restart self.sessions.get(key) is always
    None for a workspace that was already disposed (or marked unknown)
    before the crash. These tests exercise the persisted-row fallback
    directly, with no in-memory Session object at all for the target
    workspace.
    """

    def _dispose_job(self, create_job, *, seq=1):
        return {**create_job, 'operationId': 'op-' + uuid.uuid4().hex, 'command': 'dispose', 'payload': {}, 'seq': seq}

    def _seed_unknown_dispose_row(self, broker, workspace_key_value, dispose_job):
        real_digest = hashlib.sha256(encode(dispose_job)).hexdigest()
        with broker.ledger.lock, broker.ledger.db:
            broker.ledger.db.execute(
                "INSERT INTO commands (operation,command,digest,status,workspace) VALUES (?,?,?,?,?)",
                (dispose_job['operationId'], 'dispose', real_digest, 'unknown', workspace_key_value))

    def _seed_persisted_row(self, broker, key, *, container, container_id, image, status='disposed', seq=0, prewarm_unprompted=True):
        identity_payload = {'ownerId': 'fixture@example.invalid', 'conversationId': 'conv-' + uuid.uuid4().hex, 'epoch': 1, 'generation': 1}
        with broker.ledger.lock, broker.ledger.db:
            broker.ledger.db.execute(
                'INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?,?,?,?)',
                (key, encode(identity_payload), container, container + '-workspace', status, seq, container_id, image))
            # The prewarm create() that originally built this session (in
            # every caller of this helper) already set prewarmUnprompted
            # True on it -- explicitly clear it here for the
            # prewarm_unprompted=False case instead of merely skipping the
            # write, or that earlier True would silently survive untouched.
            if prewarm_unprompted:
                broker.ledger.db.execute(
                    "INSERT OR REPLACE INTO workspace_values VALUES (?,?,?)",
                    (key, 'prewarmUnprompted', encode(True)))
            else:
                broker.ledger.db.execute(
                    "DELETE FROM workspace_values WHERE workspace=? AND name='prewarmUnprompted'", (key,))

    def test_restart_with_no_in_memory_session_still_resolves_an_unprompted_disposed_row(self):
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        key = session.key
        container, container_id, image = session.container, session.container_id, session.image
        # Simulate the Runner's own crash-and-restart: the in-memory Session
        # is gone (a fresh process never built one for this workspace), but
        # the persisted 'disposed' row and prewarmUnprompted marker survive,
        # and the container itself is still present (the crash happened
        # between save_session('disposed') and the `rm --force`).
        del broker.sessions[key]
        self._seed_persisted_row(broker, key, container=container, container_id=container_id, image=image, status='disposed', seq=0)
        dispose_job = self._dispose_job(create_job)
        self._seed_unknown_dispose_row(broker, key, dispose_job)
        self.assertIn(container, containers)
        with self.assertRaisesRegex(ValueError, 'session_unavailable'):
            Broker.execute(broker, dispose_job)
        # The container the crashed dispose never finished removing must
        # still end up gone, verified absent, before the retry is allowed
        # to resolve as session_unavailable.
        self.assertNotIn(container, containers)
        with broker.ledger.lock:
            status = broker.ledger.db.execute(
                "SELECT status FROM commands WHERE operation=? AND command=?",
                (dispose_job['operationId'], 'dispose')).fetchone()[0]
        self.assertEqual(status, 'rejected')
        # F2: this persisted-row fallback path records the same audit
        # event as the in-memory path -- no live Session object is needed
        # for Ledger.event() to accept the call (job carries IDENTITY).
        with broker.ledger.lock:
            kinds = [decode(raw)['type'] for _, raw in broker.ledger.db.execute(
                "SELECT event_seq,record FROM events WHERE workspace=?", (key,)).fetchall()]
        self.assertIn('prewarm_cleanup_dispose_unknown_rerun', kinds)

    def test_restart_with_unknown_persisted_status_also_resolves(self):
        # rebuild_unknown_references()'s own 'unknown' branch (server.py
        # ~718-734) *does* reload an 'unknown' row back into self.sessions
        # at startup in the real Runner -- but only when that row's own
        # container still exists in managed_containers(); if the container
        # itself is also gone by the time the Runner restarts (the crash
        # happened after `rm --force` succeeded but before the ledger row
        # was ever updated past 'disposed'... impossible, since 'disposed'
        # is written before `rm`), the row can still be 'unknown' with no
        # in-memory session for workspaces that reached 'unknown' through
        # a completely different path. This asserts the fallback does not
        # require 'disposed' specifically -- 'unknown' persisted status
        # with prewarmUnprompted and last_seq==0 resolves the same way.
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        key = session.key
        container, container_id, image = session.container, session.container_id, session.image
        del broker.sessions[key]
        self._seed_persisted_row(broker, key, container=container, container_id=container_id, image=image, status='unknown', seq=0)
        dispose_job = self._dispose_job(create_job)
        self._seed_unknown_dispose_row(broker, key, dispose_job)
        with self.assertRaisesRegex(ValueError, 'session_unavailable'):
            Broker.execute(broker, dispose_job)
        self.assertNotIn(container, containers)

    def test_restart_with_real_prompt_history_still_fails_closed(self):
        # last_seq>0 (a real prompt ran before the crash) must never be
        # swept up by this fallback even though the row is 'disposed' and
        # prewarmUnprompted happens to still be set from before that
        # prompt -- the exception is for an environment that never carried
        # any business-visible state, not merely one that is currently
        # marked unprompted.
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        key = session.key
        container, container_id, image = session.container, session.container_id, session.image
        del broker.sessions[key]
        self._seed_persisted_row(broker, key, container=container, container_id=container_id, image=image, status='disposed', seq=5)
        dispose_job = self._dispose_job(create_job)
        self._seed_unknown_dispose_row(broker, key, dispose_job)
        with self.assertRaisesRegex(ValueError, 'operation_unknown'):
            Broker.execute(broker, dispose_job)
        self.assertIn(container, containers)

    def test_restart_without_prewarm_unprompted_marker_still_fails_closed(self):
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        key = session.key
        container, container_id, image = session.container, session.container_id, session.image
        del broker.sessions[key]
        self._seed_persisted_row(broker, key, container=container, container_id=container_id, image=image,
            status='disposed', seq=0, prewarm_unprompted=False)
        dispose_job = self._dispose_job(create_job)
        self._seed_unknown_dispose_row(broker, key, dispose_job)
        with self.assertRaisesRegex(ValueError, 'operation_unknown'):
            Broker.execute(broker, dispose_job)
        self.assertIn(container, containers)

    def test_restart_fails_closed_when_container_cannot_be_verified_absent(self):
        broker, containers, _ = self.make_broker()
        create_job = self.create_job(prewarm=True)
        with patch.object(Session, 'bind', lambda self, *a, **k: None):
            session = Broker.create(broker, create_job)
        key = session.key
        container, container_id, image = session.container, session.container_id, session.image
        del broker.sessions[key]
        self._seed_persisted_row(broker, key, container=container, container_id=container_id, image=image, status='disposed', seq=0)
        dispose_job = self._dispose_job(create_job)
        self._seed_unknown_dispose_row(broker, key, dispose_job)
        # rm never actually removes it (simulates a docker daemon that
        # accepts the rm call but the container is somehow still present
        # afterwards -- the same unverified-removal shape the existing
        # create()-side fixture covers).
        real_docker_command = broker.docker_command
        def stuck_docker_command(args, raw=None, timeout=15, maximum=None):
            if args[0] == 'rm':
                return b''  # accepted, but never actually discarded below
            return real_docker_command(args, raw=raw, timeout=timeout, maximum=maximum)
        broker.docker_command = stuck_docker_command
        with self.assertRaisesRegex(ValueError, 'operation_unknown'):
            Broker.execute(broker, dispose_job)
        # Row left exactly as it was: still 'unknown', never resolved.
        with broker.ledger.lock:
            status = broker.ledger.db.execute(
                "SELECT status FROM commands WHERE operation=? AND command=?",
                (dispose_job['operationId'], 'dispose')).fetchone()[0]
        self.assertEqual(status, 'unknown')
        self.assertIn(container, containers)


class LedgerDiscardedRowReviewFixTests(unittest.TestCase):
    """Seventh review: a discarded row may be re-run only for dispose."""

    def ledger_with_discarded(self, command):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ledger = Ledger(tmp / 'ledger.sqlite3')
        job = {'operationId': 'op-x', 'command': command, 'payload': {}, 'ownerId': 'o', 'conversationId': 'c', 'epoch': 1, 'generation': 1}
        self.assertIsNone(ledger.reserve(job))
        with ledger.lock, ledger.db:
            ledger.db.execute("UPDATE commands SET status='discarded' WHERE operation=? AND command=?", ('op-x', command))
        return ledger, job

    def test_discarded_create_is_refused_on_resend(self):
        ledger, job = self.ledger_with_discarded('create')
        with self.assertRaisesRegex(ValueError, 'operation_discarded'):
            ledger.reserve(job)

    def test_discarded_dispose_is_re_reserved_once(self):
        ledger, job = self.ledger_with_discarded('dispose')
        self.assertIsNone(ledger.reserve(job))
        with self.assertRaisesRegex(ValueError, 'operation_unknown'):
            ledger.reserve(job)
