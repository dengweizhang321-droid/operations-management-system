"""Codex-only turn file protocol. Bytes are never copied to the command ledger."""
import base64
import hashlib
import re
import time
import uuid

from .protocol import IDENTITY, workspace_key

PART = 512 * 1024
MAX_BYTES = 20 * 1024 * 1024
ROUND_BYTES = 50 * 1024 * 1024
HEADROOM = 32 * 1024 * 1024
MAX_FILES = 20
INPUT_FIELDS = ('id', 'fileName', 'sizeBytes', 'sha256')


def _identity(job):
    return {k: job[k] for k in IDENTITY}


def _input(item):
    size = item['sizeBytes']
    if (not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', item['id'])
            or not re.fullmatch(r'[a-f0-9]{64}', item['sha256'])
            or type(size) is not int or not 1 <= size <= MAX_BYTES
            or not isinstance(item['fileName'], str) or not 1 <= len(item['fileName'].encode()) <= 255):
        raise ValueError('invalid_artifact')
    return {k: item[k] for k in INPUT_FIELDS}


def _part_size(item, part):
    if type(part) is not int or part < 0 or part * PART >= item['sizeBytes']:
        raise ValueError('invalid_part')
    return min(PART, item['sizeBytes'] - part * PART)


def _manifest(session, *, include_parts=False):
    values = session.broker.transfer(session, {'action': 'output_manifest', 'partDigests': include_parts})['files']
    return {v['fileName']: v for v in values}


class CapacityExceeded(ValueError):
    """No directory created and no prompt accepted."""


class Turn:
    def __init__(self, session, job):
        self.identity = _identity(job)
        self.folder = 'codex-' + uuid.uuid4().hex
        self.inputs = {}
        self.outputs = {}
        self.delivered_parts = set()
        self.acked = False
        limits = session.broker.limits
        remaining = limits['workspaceBytes'] - ROUND_BYTES - HEADROOM
        quota = session.broker.transfer(session, {
            'action': 'quota', 'bytes': remaining, 'files': limits['workspaceFiles'] - 2 - 3 * MAX_FILES})
        if quota['exceeded'] or remaining < 0:
            raise CapacityExceeded('workspace_capacity')
        session.broker.transfer(session, {'action': 'artifact_begin', 'folder': self.folder})

    def write(self, session, payload):
        item = _input(payload)
        part = payload['part']
        count = _part_size(item, part)
        raw = payload['base64']
        if len(raw) > 4 * ((PART + 2) // 3) or len(base64.b64decode(raw, validate=True)) != count:
            raise ValueError('invalid_part')
        previous = self.inputs.get(item['id'])
        if previous is None:
            if part:
                raise ValueError('missing_part')
            if (len(self.inputs) >= MAX_FILES or self.size() + item['sizeBytes'] > ROUND_BYTES):
                raise ValueError('file_input_limit')
        elif previous != item:
            raise ValueError('file_collision')
        result = session.broker.transfer(session, {'action': 'artifact_write', 'folder': self.folder,
                                                    'file': item, 'part': part, 'base64': raw})
        if result.get('written') is not True:
            raise ValueError('part_unconfirmed')
        self.inputs[item['id']] = item
        return {'part': part, 'sha256': item['sha256']}

    def size(self):
        return sum(v['sizeBytes'] for v in self.inputs.values())

    def commit(self, session, files):
        if (not isinstance(files, list) or len(files) != len(self.inputs)
                or {f['id']: _input(f) for f in files} != self.inputs or any(set(f) != set(INPUT_FIELDS) for f in files)):
            raise ValueError('file_manifest_changed')
        return session.broker.transfer(session, {'action': 'artifact_commit', 'folder': self.folder, 'files': files})

    def collect(self, session):
        current = _manifest(session, include_parts=True)
        changed = [item for path, item in current.items() if session.before_files.get(path) != item['sha256']]
        if (len(changed) > MAX_FILES or self.size() + sum(f['sizeBytes'] for f in changed) > ROUND_BYTES
                or any(not 1 <= f['sizeBytes'] <= MAX_BYTES for f in changed)):
            session.error = 'file_output_limit'
            return []
        files = []
        for item in changed:
            filename = item['fileName'].removeprefix(self.folder + '/')
            if filename in self.outputs:
                self.outputs.clear()
                session.error = 'file_collision'
                return []
            self.outputs[filename] = item
            # Per-part hashes are private Runner evidence. Retain them
            # only in memory, never in the terminal receipt or public state.
            if len(item['partDigests']) != (item['sizeBytes'] + PART - 1) // PART:
                raise ValueError('file_manifest_changed')
            # Preserve the managed prefix separately for exact Markdown links.
            # Older or manually managed paths must not inherit this turn's folder.
            entry = {'fileName': filename, **{k: item[k] for k in ('sizeBytes', 'mimeType', 'sha256')}}
            if item['fileName'].startswith(self.folder + '/'):
                entry['outputFolder'] = self.folder
            files.append(entry)
        return files

    def read(self, session, payload):
        item = self.outputs.get(payload['fileName'])
        if self.acked or not item or payload['sha256'] != item['sha256']:
            raise ValueError('file_manifest_changed')
        part = payload['part']
        count = _part_size(item, part)
        data = session.broker.transfer(session, {'action': 'artifact_read', 'file': item, 'part': part})
        raw = base64.b64decode(data['base64'], validate=True)
        if len(raw) != count or hashlib.sha256(raw).hexdigest() != item['partDigests'][part]:
            raise ValueError('file_integrity')
        # The caller additionally checks the assembled hash before storage.
        self.delivered_parts.add((payload['fileName'], part))
        return {'part': part, 'sha256': item['sha256'], 'base64': data['base64']}

    def ack(self, session, payload):
        if not session.files_collected or payload['files'] != session.terminal_receipt['files']:
            raise ValueError('file_manifest_changed')
        if not self.acked:
            if any((name, part) not in self.delivered_parts
                   for name, item in self.outputs.items() for part in range(len(item['partDigests']))):
                raise ValueError('file_transfer_incomplete')
            # Freeze every possible writer during compare + unlink. Never
            # remove a previous output or a manually managed workspace file.
            outputs = [v for v in self.outputs.values() if v['fileName'].startswith(self.folder + '/')]
            result = session.broker.workspace_mutate(session, {'action': 'artifact_ack', 'folder': self.folder,
                                                               'inputs': list(self.inputs.values()), 'outputs': outputs})
            if result.get('ack') is not True:
                raise ValueError('artifact_cleanup_unknown')
            self.acked = True
        return {'ack': True}


def _pending(session, job):
    turn = getattr(session, 'pending_artifacts', None)
    if turn is None or turn.identity != _identity(job):
        session.pending_artifacts = turn = Turn(session, job)
    return turn


def dispatch(broker, job):
    session = broker.sessions.get(workspace_key(job))
    if not session or getattr(session, 'artifact_protocol', None) != 2 or getattr(broker, 'closing', False):
        raise ValueError('artifact_protocol_unavailable')
    payload = job['payload']
    with session.lock:
        if session.phase not in ('idle', 'settled', 'failed', 'aborted', 'handled'):
            raise ValueError('session_busy_or_unknown')
        session.last_activity = time.monotonic()
        if payload.get('action') in ('quota', 'write_part'):
            if job['seq'] <= session.last_seq or getattr(session, 'artifact_admission', None) != _identity(job):
                raise ValueError('stale_sequence')
            try:
                turn = _pending(session, job)
            except CapacityExceeded:
                return {**_identity(job), 'capacity': False}
            result = {'capacity': True} if payload['action'] == 'quota' else turn.write(session, payload)
        else:
            turn = getattr(session, 'artifacts', None)
            if (not turn or turn.identity != _identity(job) or session.last_seq != job['seq']
                    or not session.active or _identity(session.active) != _identity(job)):
                raise ValueError('operation_mismatch')
            if payload.get('action') == 'read_part':
                result = turn.read(session, payload)
            elif payload.get('action') == 'ack':
                result = turn.ack(session, payload)
            else:
                raise ValueError('invalid_artifact_action')
        return {**_identity(job), **result}


def begin(session, job):
    payload = job['payload']
    session.artifacts = None
    files = payload.get('files', [])
    if payload.get('artifactProtocol') == 2:
        if session.artifact_admission != _identity(job):
            raise ValueError('operation_mismatch')
        turn = _pending(session, job)
        imported = turn.commit(session, files)
        session.artifacts = turn
        session.pending_artifacts = None
    else:
        imported = session.broker.transfer(session, {'action': 'import', 'files': files})
    session.before_files = {path: item['sha256'] for path, item in _manifest(session).items()}
    return imported
