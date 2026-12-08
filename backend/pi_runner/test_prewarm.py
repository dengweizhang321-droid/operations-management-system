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
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .protocol import encode, workspace_key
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
            inspect=lambda session: {'Id': session.container + '-id'},
            transfer=transfer,
            container_args=lambda session: ['create', '--name', session.container],
            update_skills=lambda session, version, selected, force=False: None,
        )
        # _discard_unknown_prewarm_and_rebuild is exactly the logic under
        # test in PrewarmUnknownRebuildTests -- bound for real (not
        # stubbed), the same unbound-descriptor-get technique as calling
        # Broker.create(broker, job) itself.
        broker._discard_unknown_prewarm_and_rebuild = Broker._discard_unknown_prewarm_and_rebuild.__get__(broker, Broker)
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

    def test_wait_times_out_and_then_rejects_as_session_unavailable(self):
        # A prewarm session stuck 'creating' forever (never sets its own
        # prewarm_done) must not hang this test for the real 45s -- patch
        # Event.wait itself to return immediately, simulating a timeout.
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
        self.assertEqual(str(caught.exception), 'session_unavailable')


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
