"""Offline file-protocol checks.

Run python3 -B -m unittest -v backend.pi_runner.test_artifacts at repo root.
The only volume is a temporary directory. No Docker, network, database or UI.
"""
import base64
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from . import artifacts
from .protocol import encode, workspace_key
from .server import Broker, Session

MIB = 1024 * 1024
ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'containers' / 'pi-agent' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipUnless(os.name == 'posix', 'Requires POSIX directory descriptors')
class TurnSimulation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.outputs = self.root / 'outputs'
        self.inputs = self.root / 'inputs'
        self.outputs.mkdir()
        self.inputs.mkdir()
        self.helper = load('artifact_files')
        self.transport = load('file-transfer')
        self.paused = load('workspace-files')
        self.broker = Mock(closing=False, image='synthetic', limits={'workspaceBytes': 256 * MIB, 'workspaceFiles': 5000})
        self.broker.transfer = self.transfer
        self.broker.workspace_mutate = self.transfer
        self.broker.ledger.event.return_value = {'eventSeq': 42}
        self.op = dict(operationId='test-1', ownerId='test@example.invalid', conversationId='test-session',
                       epoch=2, generation=2, seq=1)
        s = self.session = Session(self.broker, self.op, 'synthetic', 'synthetic', [])
        s.phase, s.artifact_protocol = 'idle', 2
        s.artifact_admission = dict(self.op)
        self.broker.sessions = {workspace_key(self.op): s}

    def transfer(self, session, request):
        # Exercise both fixed image entry points with their real JSON wire.
        # Map only the hard-coded volume root to the isolated temporary directory.
        self.assertIs(session, self.session)
        raw = io.TextIOWrapper(io.BytesIO(encode(request)))
        original_open, original_walk = os.open, os.walk
        result = io.StringIO()
        def mapped(path):
            if isinstance(path, (str, Path)) and str(path).startswith('/workspace'):
                return self.root / Path(path).relative_to('/workspace')
            return path
        def open_at(path, *a, **kw):
            return original_open(mapped(path), *a, **kw)
        def walk_at(path, **kw):
            return original_walk(mapped(path), **kw)
        with patch.object(sys, 'stdin', raw), patch.object(sys, 'path', list(sys.path)), \
                patch.dict(sys.modules, {'artifact_files': self.helper}), patch.object(os, 'open', open_at), \
                patch.object(os, 'walk', walk_at), redirect_stdout(result):
            if request['action'] == 'artifact_ack':
                return self.paused.main()
            self.transport.main()
        return json.loads(result.getvalue())

    def call(self, action, **fields):
        job = {**self.op, 'command': 'artifact', 'payload': dict(action=action, **fields)}
        result = Broker.execute(self.broker, job)
        self.assertEqual({k: result[k] for k in self.op}, self.op)
        return result

    def send(self, raw, key='input'):
        meta = dict(id=key, fileName='报告.txt', sizeBytes=len(raw), sha256=sha(raw))
        for part, start in enumerate(range(0, len(raw), artifacts.PART)):
            chunk = base64.b64encode(raw[start:start+artifacts.PART]).decode()
            self.assertEqual(self.call('write_part', **meta, part=part, base64=chunk)['part'], part)
        return meta

    def start(self, files=None, legacy=False):
        s = self.session
        job = dict(self.op, command='prompt', payload={'files': files or []})
        if not legacy:
            job['payload']['artifactProtocol'] = 2
        result = artifacts.begin(s, job)
        s.active, s.last_seq, s.phase, s.revoked, s.error = job, job['seq'], 'running', False, None
        s.files_collected, s.terminal_receipt = False, None
        for item in result['files']:
            path = self.root / Path(item['path']).relative_to('/workspace')
            self.assertEqual(sha(path.read_bytes()), item['sha256'])
        return self.outputs if legacy else self.outputs / s.artifacts.folder

    def finish(self):
        self.session.phase = 'settling'
        with patch('backend.pi_runner.workspace.apply_pending'):
            self.session.complete()
        self.assertTrue(self.session.files_collected)
        return self.session.files

    def read(self, item, part):
        reply = self.call('read_part', fileName=item['fileName'], sha256=item['sha256'], part=part)
        self.assertEqual((reply['part'], reply['sha256']), (part, item['sha256']))
        return base64.b64decode(reply['base64'], validate=True)

    def ack(self):
        self.assertTrue(self.call('ack', files=self.session.terminal_receipt['files'])['ack'])

    def test_ten_rounds_same_name_chunk_retry_and_cleanup(self):
        previous = self.outputs / '报告.txt'
        previous.write_bytes(b'untouched')
        for i in range(1, 11):
            self.op.update(operationId='test-' + str(i), seq=i)
            self.session.artifact_admission = dict(self.op)
            self.assertTrue(self.call('quota')['capacity'])
            data = b'x' * artifacts.PART + bytes([i])
            meta = self.send(data)
            self.assertEqual(self.send(data), meta)
            folder = self.start([meta])
            target = folder / '报告.txt'
            target.write_bytes(data[::-1])
            item, = self.finish()
            self.assertEqual(item['fileName'], target.name)
            self.assertNotIn('base64', item)
            self.assertEqual(item['sha256'], sha(data[::-1]))
            self.assertEqual(self.read(item, 1), data[:1])
            self.assertEqual(self.read(item, 0) + self.read(item, 1), data[::-1])
            self.ack()
            self.ack()
            self.assertEqual(list(self.inputs.iterdir()), [])
            self.assertEqual(list(self.outputs.iterdir()), [previous])
            self.assertEqual(previous.read_bytes(), b'untouched')

    def test_v1_changed_only(self):
        stale = self.outputs / 'history.bin'
        stale.write_bytes(bytes(8 * MIB))
        changed = self.outputs / 'revision.csv'
        changed.write_bytes(b'old')
        self.start(legacy=True)
        changed.write_bytes(b'new')
        item, = self.finish()
        self.assertEqual(base64.b64decode(item['base64']), b'new')
        self.assertEqual(stale.stat().st_size, 8 * MIB)

    def test_capacity_shortage_does_not_start_transfer(self):
        self.broker.limits['workspaceBytes'] = 81 * MIB
        self.assertFalse(self.call('quota')['capacity'])
        self.assertFalse(list(self.inputs.iterdir()) or list(self.outputs.iterdir()))

    def test_exact_20_mib_and_50_mib_and_20_outputs(self):
        self.assertTrue(self.call('quota')['capacity'])
        folder = self.start([self.send(bytes(10 * MIB))])
        (folder / 'first.bin').write_bytes(bytes(20 * MIB))
        (folder / 'second.bin').write_bytes(bytes(20 * MIB - 18))
        for i in range(18):
            (folder / str(i)).write_bytes(b'1')
        files = self.finish()
        self.assertEqual(len(files), 20)
        self.assertEqual(sum(f['sizeBytes'] for f in files), 40 * MIB)
        for f in files:
            digest = hashlib.sha256()
            for i in range(0, f['sizeBytes'], artifacts.PART):
                digest.update(self.read(f, i // artifacts.PART))
            self.assertEqual(digest.hexdigest(), f['sha256'])
        self.ack()
        self.assertFalse(folder.exists())

    def test_file_over_by_one(self):
        folder = self.start()
        (folder / 'overflow').write_bytes(bytes(20 * MIB + 1))
        self.assertEqual(self.finish(), [])
        self.assertEqual(self.session.error, 'file_output_limit')

    def test_round_over_by_one(self):
        folder = self.start([self.send(b'x')])
        for name, size in (('a',20), ('b',20), ('c',10)):
            (folder / name).write_bytes(bytes(size * MIB))
        self.assertEqual(self.finish(), [])
        self.assertEqual(self.session.error, 'file_output_limit')

    def test_output_count_over_by_one(self):
        folder = self.start()
        for i in range(21):
            (folder / str(i)).write_bytes(b'x')
        self.assertEqual(self.finish(), [])
        self.assertEqual(self.session.error, 'file_output_limit')

    def test_fences_reject_late_read_and_wrong_receipt(self):
        target = self.start() / 'result'
        target.write_bytes(b'keep')
        item, = self.finish()
        with self.assertRaises(ValueError):
            self.call('ack', files=[])
        self.op['operationId'] = 'different'
        with self.assertRaises(ValueError):
            self.read(item, 0)
        self.assertTrue(target.exists())

    def test_part_gap_replacement_and_conflicting_replay(self):
        raw = bytes(artifacts.PART + 1)
        meta = dict(id='in1', fileName='input', sizeBytes=len(raw), sha256=sha(raw))
        with self.assertRaises(ValueError):
            self.call('write_part', **meta, part=1, base64='AA==')
        self.send(raw, 'input')
        with self.assertRaises(ValueError):
            self.send(b'different', 'input')
        with self.assertRaises(ValueError):
            self.call('write_part', id='input', fileName='报告.txt', sizeBytes=len(raw),
                      sha256=sha(raw), part=1, base64='YQ==')

    def test_refuse_ack_before_all_parts_delivered(self):
        target = self.start() / 'result'
        target.write_bytes(bytes(artifacts.PART + 1))
        item, = self.finish()
        self.read(item, 0)
        with self.assertRaises(ValueError):
            self.ack()
        self.assertTrue(target.exists())

    def test_no_partial_cleanup_after_same_size_change(self):
        folder = self.start([self.send(b'input')])
        target = folder / 'result'
        target.write_bytes(b'first')
        item, = self.finish()
        self.assertEqual(self.read(item, 0), b'first')
        target.write_bytes(b'other')
        with self.assertRaises(ValueError):
            self.ack()
        self.assertEqual(target.read_bytes(), b'other')
        self.assertEqual((self.inputs / folder.name / 'input' / '报告.txt').read_bytes(), b'input')

    def test_same_size_change_rejected_at_read(self):
        target = self.start() / 'result'
        target.write_bytes(b'first')
        item, = self.finish()
        target.write_bytes(b'other')
        with self.assertRaises(ValueError):
            self.read(item, 0)

    def test_old_image_does_not_accept_chunk_protocol(self):
        from .codex import CodexSession
        for flags, expected in (({}, None), ({'teruisi.pi.artifacts': '2'}, None),
                                ({'teruisi.pi.artifacts': '2', 'teruisi.pi.artifact-parts': '1'}, 2)):
            fresh = CodexSession(self.broker, self.op, 'test', 'test', [])
            self.broker.popen.side_effect = RuntimeError('before Docker')
            with self.assertRaisesRegex(RuntimeError, 'before Docker'):
                fresh.start(labels={'teruisi.pi.codex': 'fixture', **flags})
            self.assertEqual(fresh.artifact_protocol, expected)
            self.broker.sessions[fresh.key] = fresh
            if expected is None:
                with self.assertRaisesRegex(ValueError, 'artifact_protocol_unavailable'):
                    self.call('quota')

    def test_no_implicit_resumption_or_cross_generation_ack(self):
        path = self.start() / 'new'
        path.write_bytes(b'unknown')
        item, = self.finish()
        self.read(item, 0)
        self.op['generation'] += 1
        with self.assertRaises(ValueError):
            self.ack()
        self.assertEqual(path.read_bytes(), b'unknown')

    def test_unmanaged_file_survives_ack(self):
        self.start()
        path = self.outputs / 'manual'
        path.write_bytes(b'outside')
        item, = self.finish()
        self.assertNotIn('partDigests', item)
        self.assertEqual(self.read(item, 0), b'outside')
        self.ack()
        self.assertEqual(path.read_bytes(), b'outside')

    def test_output_collision_across_roots(self):
        folder = self.start()
        (self.outputs / 'duplicate').write_bytes(b'manual')
        (folder / 'duplicate').write_bytes(b'generated')
        self.assertEqual(self.finish(), [])
        self.assertEqual(self.session.error, 'file_collision')
        self.assertEqual((self.outputs / 'duplicate').read_bytes(), b'manual')

    def test_gapped_first_packet_does_not_reserve_id(self):
        with self.assertRaisesRegex(ValueError, 'missing_part'):
            self.call('write_part', id='input', fileName='wrong', sizeBytes=artifacts.PART + 1,
                      sha256='0'*64, part=1, base64='AA==')
        folder = self.start([self.send(b'valid')])
        self.assertEqual(self.finish(), [])
        self.ack()
        self.assertFalse(folder.exists())
