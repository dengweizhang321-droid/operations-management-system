"""Codex file transfer primitives. Only called by the image's fixed helpers."""
import base64
from contextlib import contextmanager
import hashlib
import mimetypes
import os
import re
import stat

PART = 512 * 1024
LIMIT = 20 * 1024 * 1024
# Slim Python images need not contain /etc/mime.types. The service
# independently checks content and declared type before publication.
for suffix, family in [('docx', 'wordprocessingml.document'), ('xlsx', 'spreadsheetml.sheet'),
                       ('pptx', 'presentationml.presentation')]:
    mimetypes.add_type('application/vnd.openxmlformats-officedocument.' + family, '.' + suffix)
mimetypes.add_type('text/markdown', '.md')
FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


@contextmanager
def folder_fd(parts):
    fd = os.open('/workspace', FLAGS)
    try:
        for name in parts:
            child = os.open(name, FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def components(path):
    names = path.split('/')
    if (not 1 <= len(path) <= 500 or len(names) > 32
            or any(name in ('', '.', '..') or name.endswith(('.', ' ')) for name in names)
            or '\\' in path or ':' in path or any(ord(c) < 32 for c in path)):
        raise ValueError('unsafe_file')
    return names


def _stamp(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('unsafe_file')
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def regular(parent, name, *, write=False, create=False):
    flags = os.O_RDWR if write else os.O_RDONLY
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        before = _stamp(os.fstat(fd))
        yield fd, before[2]
        after = _stamp(os.fstat(fd))
        if (not write and before != after) or after != _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise ValueError('file_changed')
    finally:
        os.close(fd)


def fingerprint(parent, name, part_digests=None):
    with regular(parent, name) as (fd, size):
        if size > 1024 ** 3:
            raise ValueError('file_too_large')
        digest = hashlib.sha256()
        remaining = size
        while remaining:
            length = min(remaining, PART)
            chunk = os.read(fd, length)
            if len(chunk) != length:
                raise ValueError('file_changed')
            if part_digests is not None:
                part_digests.append(hashlib.sha256(chunk).hexdigest())
            remaining -= len(chunk)
            digest.update(chunk)
        return digest.hexdigest(), size


def _check(parent, name, item):
    if fingerprint(parent, name) != (item['sha256'], item['sizeBytes']):
        raise ValueError('file_changed')


def _output_manifest(*, include_parts=False):
    files = []

    def walk(parent, prefix):
        if len(prefix) > 32:
            raise ValueError('directory_limit')
        for name in sorted(os.listdir(parent)):
            if stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                child = os.open(name, FLAGS, dir_fd=parent)
                try:
                    walk(child, [*prefix, name])
                finally:
                    os.close(child)
                continue
            path = '/'.join([*prefix, name])
            components(path)
            if len(files) >= 4096:
                raise ValueError('manifest_limit')
            part_digests = [] if include_parts else None
            digest, size = fingerprint(parent, name, part_digests)
            files.append({'fileName': path, 'sizeBytes': size, 'sha256': digest,
                          'mimeType': mimetypes.guess_type(name)[0] or 'application/octet-stream'})
            if include_parts:
                files[-1]['partDigests'] = part_digests
    with folder_fd(['outputs']) as fd:
        walk(fd, [])
    return {'files': files}


def _write(request, folder):
    item = request['file']
    name = item['fileName']
    if len(components(name)) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', item['id']):
        raise ValueError('invalid_input')
    offset = request['part'] * PART
    data = base64.b64decode(request['base64'], validate=True)
    if not (0 <= offset < item['sizeBytes'] <= LIMIT and len(data) == min(PART, item['sizeBytes'] - offset)):
        raise ValueError('invalid_part')
    with folder_fd(['inputs', folder]) as turn:
        if not offset:
            try:
                os.mkdir(item['id'], 0o700, dir_fd=turn)
            except FileExistsError:
                pass
        with folder_fd(['inputs', folder, item['id']]) as parent:
            try:
                os.stat(name, dir_fd=parent, follow_symlinks=False)
                create = False
            except FileNotFoundError:
                if offset:
                    raise ValueError('missing_part')
                create = True
            with regular(parent, name, write=True, create=create) as (fd, size):
                if size == offset:
                    if os.pwrite(fd, data, offset) != len(data):
                        raise ValueError('short_write')
                    os.fsync(fd)
                elif size < offset + len(data) or os.pread(fd, len(data), offset) != data:
                    raise ValueError('part_conflict')
    return {'written': True}


def _release(path, item, *, verify):
    try:
        with folder_fd(path[:-1]) as parent:
            if verify:
                _check(parent, path[-1], item)
            else:
                os.unlink(path[-1], dir_fd=parent)
    except FileNotFoundError:
        pass


def _rmdir(path):
    # Only empty per-operation directories. Untracked files stay in place.
    try:
        with folder_fd(path[:-1]) as parent:
            os.rmdir(path[-1], dir_fd=parent)
    except OSError:
        pass


def run(request):
    action = request['action']
    if action == 'output_manifest':
        return _output_manifest(include_parts=request.get('partDigests') is True)
    if action == 'export':
        # New image, legacy payload contract. Only changed files count
        # against the original 8 MiB / 20 file transfer envelope.
        files = []
        total = 0
        for item in _output_manifest()['files']:
            if request['before'].get(item['fileName']) == item['sha256']:
                continue
            total += item['sizeBytes']
            if total > 8 * 1024 * 1024 or len(files) >= 20:
                raise ValueError('file_output_limit')
            names = components(item['fileName'])
            with folder_fd(['outputs', *names[:-1]]) as parent:
                with regular(parent, names[-1]) as (fd, size):
                    if size != item['sizeBytes']:
                        raise ValueError('file_changed')
                    with os.fdopen(fd, 'rb', closefd=False) as stream:
                        raw = stream.read(size)
                    if hashlib.sha256(raw).hexdigest() != item['sha256']:
                        raise ValueError('file_changed')
                    files.append({**item, 'base64': base64.b64encode(raw).decode('ascii')})
        return {'files': files}
    if action == 'artifact_read':
        item = request['file']
        names = components(item['fileName'])
        offset = request['part'] * PART
        with folder_fd(['outputs', *names[:-1]]) as parent:
            with regular(parent, names[-1]) as (fd, size):
                if not (0 <= offset < size <= LIMIT and size == item['sizeBytes']):
                    raise ValueError('file_changed')
                return {'base64': base64.b64encode(os.pread(fd, PART, offset)).decode('ascii')}

    folder = request['folder']
    if not re.fullmatch(r'codex-[a-f0-9]{32}', folder):
        raise ValueError('invalid_turn')
    if action == 'artifact_begin':
        for root in ['inputs', 'outputs']:
            with folder_fd([root]) as fd:
                os.mkdir(folder, 0o700, dir_fd=fd)
        return {'created': True}
    if action == 'artifact_write':
        return _write(request, folder)
    if action == 'artifact_commit':
        result = []
        for item in request['files']:
            parts = ['inputs', folder, item['id'], item['fileName']]
            with folder_fd(parts[:-1]) as parent:
                _check(parent, parts[-1], item)
            result.append({'path': '/workspace/' + '/'.join(parts), 'sizeBytes': item['sizeBytes'], 'sha256': item['sha256']})
        return {'files': result}
    if action == 'artifact_ack':
        # Only the paused-volume helper may enter this branch. Validate the
        # whole batch before changing anything. A retry can finish a previous
        # cleanup interrupted by an I/O error without touching unknown files.
        releases, directories = [], set()
        for item in request['inputs']:
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', item['id']) or len(components(item['fileName'])) != 1:
                raise ValueError('unmanaged_input')
            releases.append((['inputs', folder, item['id'], item['fileName']], item))
        for item in request['outputs']:
            names = components(item['fileName'])
            if len(names) < 2 or names[0] != folder:
                raise ValueError('unmanaged_output')
            releases.append((['outputs', *names], item))
            directories.update(tuple(names[:i]) for i in range(2, len(names)))
        for verify in (True, False):
            for path, item in releases:
                _release(path, item, verify=verify)
        for item in request['inputs']:
            _rmdir(['inputs', folder, item['id']])
        for path in sorted(directories, key=len, reverse=True):
            _rmdir(['outputs', *path])
        for root in ['inputs', 'outputs']:
            _rmdir([root, folder])
        return {'ack': True}
    raise ValueError('invalid_artifact_action')
