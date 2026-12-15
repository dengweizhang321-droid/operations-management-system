"""Office and image input rehearsals. No Docker, real user files or network."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
IMAGE = ROOT / 'containers' / 'pi-agent'


def _load(name):
    spec = importlib.util.spec_from_file_location(name, IMAGE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


class OfflineAssets(unittest.TestCase):
    def test_offline_cache_is_complete_and_locked(self):
        build = _load('build_image')
        fetch = _load('fetch_cjk')
        lock = ('demo-package==1.0 --hash=sha256:' + _sha(b'wheel')).encode()
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, patch.object(
                fetch.urllib.request, 'urlopen', side_effect=AssertionError('network attempt')):
            cache = Path(temp)
            with self.assertRaisesRegex(ValueError, 'missing_office_wheel'):
                build.office_assets(cache, lock)
            wheel = cache / 'demo_package-1.0-py3-none-any.whl'
            wheel.write_bytes(b'tampered')
            with self.assertRaisesRegex(ValueError, 'wheel_hash_mismatch'):
                build.office_assets(cache, lock)
            wheel.write_bytes(b'wheel')
            for name in ['NotoSansSC.ttf', 'OFL.txt', 'other.txt']:
                (cache / name).write_bytes(b'synthetic')
            staged = build.office_assets(cache, lock)
            self.assertEqual(set(staged), {wheel.name, 'NotoSansSC.ttf', 'OFL.txt'})
            with self.assertRaisesRegex(ValueError, 'unexpected_font_resource'):
                fetch.install(cache / 'target', cache=cache)
            with patch.object(fetch, 'FILES', [('font', 'NotoSansSC.ttf', 9, _sha(b'synthetic'))]):
                fetch.install(cache / 'target', cache=cache)
            self.assertEqual((cache / 'target' / 'NotoSansSC.ttf').read_bytes(), b'synthetic')

    def test_source_pin(self):
        build = _load('build_image')
        _, digest = build.inputs_digest(build.source_inputs(ROOT))
        build.check_image_inputs_pin(ROOT, digest)


def _have_modules(*modules):
    return all(importlib.util.find_spec(name) for name in modules)


class Revision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def generate(self, *arguments, reject=None):
        result = subprocess.run([sys.executable, '-I', '-B', str(IMAGE / 'rebuild.py'), *map(str, arguments)],
                                capture_output=True, text=True, timeout=20, cwd=self.root)
        if reject:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(reject, result.stderr)
            self.assertFalse(arguments[-1].exists())
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)['sha256'], _sha(arguments[-1].read_bytes()))

    def revise(self, source, change, out, **options):
        path = self.root / 'changes.json'
        path.write_text(json.dumps(change), encoding='utf-8')
        self.generate('revise', source, str(source)+'.recipe.json', path, out, **options)

    @unittest.skipUnless(_have_modules('xlsxwriter', 'openpyxl'), 'Requires the offline Office dependencies')
    def test_workbook_three_revisions(self):
        import openpyxl
        one, two, three, four = [self.root / f'v{i}.xlsx' for i in range(1, 5)]
        self.generate('create', IMAGE / 'office-sample.json', one)
        old = one.read_bytes()
        patch_data = dict(cells=[dict(row=0, column=3, value=73000)])
        self.revise(one, patch_data, two, reject='review_summary_after_numeric_change')
        self.revise(one, dict(patch_data, summary='两渠道合计 111,000 元。'), two)
        self.revise(two, dict(chartKind='line'), three)
        self.revise(three, dict(summaryTable=dict(groupColumn=0, sumColumns=[2, 3])), four)
        self.assertEqual(one.read_bytes(), old)
        for version, (prior, output) in enumerate([(one, two), (two, three), (three, four)], 2):
            meta = json.loads(Path(str(output)+'.recipe.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['version'], version)
            self.assertEqual(meta['changes']['parentSha256'], _sha(prior.read_bytes()))
            self.assertEqual(meta['sha256'], _sha(output.read_bytes()))
            self.assertEqual(meta['visualReview'], 'required')
            if version == 3:
                self.assertEqual(meta['changes']['parts'], ['xl/charts/chart1.xml'])
        for cache, expected in [(True, 111000), (False, '=SUM(D2:D3)')]:
            book = openpyxl.load_workbook(four, data_only=cache, read_only=True)
            try:
                self.assertEqual(book['明细']['D4'].value, expected)
                self.assertEqual(book['分组汇总']['C2'].value, 73000)
                self.assertEqual(book['明细']['B2'].value, '0001234567890123456')
            finally:
                book.close()

    def test_tampered_or_external_source_refused(self):
        original = self.root / 'report.html'
        revision = self.root / 'new.html'
        self.generate('create', IMAGE / 'office-sample.json', original)
        self.revise(original, {'template': 'external'}, revision, reject='unknown_change')
        self.revise(original, {'title': '修订版'}, revision)
        original.write_bytes(b'changed')
        self.revise(original, {'title': '修订版'}, self.root / 'third.html', reject='original_or_generator_changed')
