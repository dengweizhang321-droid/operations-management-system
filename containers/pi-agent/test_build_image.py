"""Unit tests for the Codex runtime fetch/verify step in build_image.py.

No network and no Docker/WSL here: everything is forged in memory. Real
download, integrity and the real WSL docker build are exercised separately
(see the step-1 construction note in CODEX-PILOT-CONTRACT.md section six).
"""
import base64
import hashlib
import importlib.util
import io
import tarfile
import unittest
from pathlib import Path
from unittest.mock import patch


def _load_build_image():
    path = Path(__file__).resolve().parent / 'build_image.py'
    spec = importlib.util.spec_from_file_location('pi_agent_build_image', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_image = _load_build_image()


CODEX_FILES = {
    'codex': b'fake codex binary payload',
    'codex-code-mode-host': b'fake code-mode-host payload',
    'rg': b'fake ripgrep payload',
}
CODEX_PATHS = {
    'codex': 'vendor/x86_64-unknown-linux-musl/bin/codex',
    'codex-code-mode-host': 'vendor/x86_64-unknown-linux-musl/bin/codex-code-mode-host',
    'rg': 'vendor/x86_64-unknown-linux-musl/codex-path/rg',
}


def integrity_of(raw):
    return 'sha512-' + base64.b64encode(hashlib.sha512(raw).digest()).decode()


def build_tarball(extra_members=()):
    """Build a tgz shaped like the real Codex npm tarball: every real file is
    prefixed with package/, plus any extra crafted members for attack tests."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
        for name, path in CODEX_PATHS.items():
            data = CODEX_FILES[name]
            info = tarfile.TarInfo(name='package/' + path)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for member, data in extra_members:
            if data is None:
                archive.addfile(member)
            else:
                archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()


def lock_fixture(raw):
    return {
        'version': '0.172.0',
        'integrity': integrity_of(raw),
        'mirror': 'https://example.invalid/codex.tgz',
        'binaries': {
            name: {'path': path, 'sha256': hashlib.sha256(CODEX_FILES[name]).hexdigest()}
            for name, path in CODEX_PATHS.items()
        },
    }


class RuntimeLockShapeTests(unittest.TestCase):
    def test_runtime_lock_has_codex_section_with_expected_shape(self):
        import json
        lock = json.loads((Path(__file__).resolve().parent / 'runtime-lock.json').read_text(encoding='utf-8'))
        codex = lock['codex']
        self.assertEqual(codex['version'], '0.172.0')
        self.assertTrue(codex['integrity'].startswith('sha512-'))
        self.assertTrue(codex['url'])
        self.assertTrue(codex['mirror'])
        for name in ('codex', 'codex-code-mode-host', 'rg'):
            entry = codex['binaries'][name]
            self.assertIn('path', entry)
            self.assertRegex(entry['sha256'], r'^[0-9a-f]{64}$')

    def test_required_labels_do_not_hardcode_codex_version(self):
        # teruisi.pi.codex is deliberately absent from the static constant:
        # main() derives its expected value from runtime-lock.json's
        # codex.version so the version string lives in exactly one place.
        self.assertNotIn('teruisi.pi.codex', build_image.REQUIRED_LABELS)
        self.assertIn('teruisi.pi.workspace', build_image.REQUIRED_LABELS)


class FetchCodexBinariesTests(unittest.TestCase):
    def _urlopen(self, raw):
        return lambda *args, **kwargs: io.BytesIO(raw)

    def test_rejects_integrity_mismatch(self):
        raw = build_tarball()
        codex = lock_fixture(raw)
        codex['integrity'] = 'sha512-' + base64.b64encode(b'0' * 64).decode()
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'runtime_integrity_mismatch'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_binary_sha256_mismatch(self):
        raw = build_tarball()
        codex = lock_fixture(raw)
        codex['binaries']['codex']['sha256'] = 'f' * 64
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'codex_binary_changed'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_missing_binary(self):
        raw = build_tarball()
        codex = lock_fixture(raw)
        codex['binaries']['extra'] = {'path': 'vendor/x86_64-unknown-linux-musl/bin/extra', 'sha256': 'a' * 64}
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'codex_binary_changed'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_symlink_member(self):
        symlink = tarfile.TarInfo(name='package/vendor/x86_64-unknown-linux-musl/bin/evil')
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = '/etc/passwd'
        raw = build_tarball(extra_members=[(symlink, None)])
        codex = lock_fixture(raw)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'unsafe_runtime_archive'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_hardlink_member(self):
        hardlink = tarfile.TarInfo(name='package/vendor/x86_64-unknown-linux-musl/bin/evil')
        hardlink.type = tarfile.LNKTYPE
        hardlink.linkname = 'package/vendor/x86_64-unknown-linux-musl/bin/codex'
        raw = build_tarball(extra_members=[(hardlink, None)])
        codex = lock_fixture(raw)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'unsafe_runtime_archive'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_absolute_path_member(self):
        absolute = tarfile.TarInfo(name='/etc/evil')
        data = b'evil'
        absolute.size = len(data)
        raw = build_tarball(extra_members=[(absolute, data)])
        codex = lock_fixture(raw)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'unsafe_runtime_archive'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_parent_traversal_member(self):
        traversal = tarfile.TarInfo(name='package/../../evil')
        data = b'evil'
        traversal.size = len(data)
        raw = build_tarball(extra_members=[(traversal, data)])
        codex = lock_fixture(raw)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'unsafe_runtime_archive'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_device_file_member(self):
        device = tarfile.TarInfo(name='package/vendor/x86_64-unknown-linux-musl/bin/evil-device')
        device.type = tarfile.CHRTYPE
        device.devmajor = 1
        device.devminor = 5
        raw = build_tarball(extra_members=[(device, None)])
        codex = lock_fixture(raw)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            with self.assertRaisesRegex(ValueError, 'unsafe_runtime_archive'):
                build_image.fetch_codex_binaries(codex)

    def test_rejects_duplicate_wanted_member_name(self):
        raw = build_tarball()
        codex = lock_fixture(raw)
        # A second member reusing one of the wanted binary paths (same name
        # the lock expects) must not be silently resolved by taking the
        # last one in archive order; it has to be rejected outright.
        duplicate = tarfile.TarInfo(name='package/' + CODEX_PATHS['codex'])
        extra_data = b'a second, different payload for the same wanted path'
        duplicate.size = len(extra_data)
        raw_with_duplicate = build_tarball(extra_members=[(duplicate, extra_data)])
        codex = lock_fixture(raw)
        codex['integrity'] = integrity_of(raw_with_duplicate)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw_with_duplicate)):
            with self.assertRaisesRegex(ValueError, 'unsafe_runtime_archive'):
                build_image.fetch_codex_binaries(codex)

    def test_accepts_valid_tarball_and_returns_exact_bytes(self):
        raw = build_tarball()
        codex = lock_fixture(raw)
        with patch.object(build_image.urllib.request, 'urlopen', self._urlopen(raw)):
            binaries = build_image.fetch_codex_binaries(codex)
        self.assertEqual(set(binaries), set(CODEX_FILES))
        for name, data in CODEX_FILES.items():
            self.assertEqual(binaries[name], data)

    def test_uses_cached_asset_directory_without_network(self):
        import tempfile
        raw = build_tarball()
        codex = lock_fixture(raw)
        with tempfile.TemporaryDirectory(prefix='pi-codex-asset-') as temp:
            asset_directory = Path(temp)
            cached = asset_directory / f'codex-{codex["version"]}-linux-x64-mirror.tgz'
            cached.write_bytes(raw)
            with patch.object(build_image.urllib.request, 'urlopen', side_effect=AssertionError('network should not be used')):
                binaries = build_image.fetch_codex_binaries(codex, asset_directory)
        self.assertEqual(binaries['codex'], CODEX_FILES['codex'])




class ImageInputsPinTests(unittest.TestCase):
    # An image-only change must change the Pi runner source digest, or the
    # upgrade is refused as a second plan for the same source.
    def test_repository_pin_matches_current_image_inputs(self):
        root = Path(__file__).resolve().parents[2]
        _, digest = build_image.inputs_digest(build_image.source_inputs(root))
        build_image.check_image_inputs_pin(root, digest)

    def test_stale_pin_is_rejected_with_the_value_to_write(self):
        root = Path(__file__).resolve().parents[2]
        with self.assertRaisesRegex(ValueError, 'pi_image_inputs_pin_stale: write ' + 'a' * 64):
            build_image.check_image_inputs_pin(root, 'a' * 64)

    def test_pin_lives_inside_the_runner_source_digest(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'backend'))
        from pi_runner import install_linux
        runner = Path(install_linux.__file__).parent
        self.assertTrue((runner / 'image-inputs.sha256').is_file())
        self.assertEqual(build_image.IMAGE_INPUTS_PIN, 'backend/pi_runner/image-inputs.sha256')


class PlatformLockTests(unittest.TestCase):
    def _lock(self):
        import json
        return json.loads((Path(__file__).resolve().parent / 'runtime-lock.json').read_text(encoding='utf-8'))

    def test_amd64_keeps_top_level_entries(self):
        lock = self._lock()
        resolved = build_image.platform_lock(lock, 'linux/amd64')
        self.assertEqual(resolved['codex'], lock['codex'])
        self.assertEqual(resolved['node'], lock['node'])

    def test_arm64_replaces_only_node_uv_codex(self):
        lock = self._lock()
        resolved = build_image.platform_lock(lock, 'linux/arm64')
        for name in ('node', 'uv', 'codex'):
            self.assertEqual(resolved[name], lock['platforms']['linux/arm64'][name])
        for name in ('npm', 'baseImage', 'piVersion', 'piIntegrity'):
            self.assertEqual(resolved[name], lock[name])
        self.assertIn('arm64', resolved['node']['mirror'])
        self.assertIn('aarch64', resolved['uv']['filename'])
        for entry in resolved['codex']['binaries'].values():
            self.assertTrue(entry['path'].startswith('vendor/aarch64-unknown-linux-musl/'))
            self.assertRegex(entry['sha256'], r'^[0-9a-f]{64}$')

    def test_rejects_unknown_platform(self):
        with self.assertRaisesRegex(ValueError, 'unsupported_pi_image_platform'):
            build_image.platform_lock(self._lock(), 'linux/riscv64')

    def test_rejects_incomplete_or_version_drifting_override(self):
        lock = self._lock()
        del lock['platforms']['linux/arm64']['uv']
        with self.assertRaisesRegex(ValueError, 'pi_image_platform_lock_incomplete'):
            build_image.platform_lock(lock, 'linux/arm64')
        lock = self._lock()
        lock['platforms']['linux/arm64']['codex']['version'] = '0.173.0'
        with self.assertRaisesRegex(ValueError, 'pi_image_platform_version_mismatch'):
            build_image.platform_lock(lock, 'linux/arm64')
        lock = self._lock()
        del lock['platforms']['linux/arm64']['codex']['binaries']['rg']
        with self.assertRaisesRegex(ValueError, 'pi_image_platform_binaries_mismatch'):
            build_image.platform_lock(lock, 'linux/arm64')

    def test_codex_asset_cache_name_follows_platform(self):
        raw = build_tarball()
        codex = lock_fixture(raw)
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp)
            (cache / 'codex-0.172.0-linux-arm64-mirror.tgz').write_bytes(raw)
            with patch.object(build_image.urllib.request, 'urlopen', side_effect=AssertionError('network')):
                binaries = build_image.fetch_codex_binaries(codex, cache, 'arm64')
        self.assertEqual(set(binaries), set(CODEX_FILES))


class DockerPrefixTests(unittest.TestCase):
    def test_wsl_prefix_is_unchanged(self):
        self.assertEqual(build_image.docker_prefix('wsl', 'TERUISI-Pandas', 'teruisi-ai', 'limactl'),
                         ['wsl', '-d', 'TERUISI-Pandas', '--exec', '/usr/bin/docker'])

    def test_lima_prefix_runs_docker_as_rootless_broker_account(self):
        prefix = build_image.docker_prefix('lima', 'TERUISI-Pandas', 'teruisi-ai', '/opt/lima/bin/limactl')
        self.assertEqual(prefix[:4], ['/opt/lima/bin/limactl', 'shell', 'teruisi-ai', '--'])
        self.assertEqual(prefix[-1], '/usr/bin/docker')
        self.assertIn('teruisi-pandas', prefix)
        self.assertIn('-i', prefix)
        self.assertIn('DOCKER_HOST=unix:///run/user/1000/docker.sock', prefix)

    def test_rejects_unknown_transport_and_bad_instance(self):
        with self.assertRaisesRegex(ValueError, 'unsupported_builder_transport'):
            build_image.docker_prefix('ssh', 'x', 'teruisi-ai', 'limactl')
        with self.assertRaisesRegex(ValueError, 'invalid_lima_instance'):
            build_image.docker_prefix('lima', 'x', 'bad;name', 'limactl')


if __name__ == '__main__':
    unittest.main()
