"""Run inside the pinned Pi image with python3 -I -B test_office.py."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from xml.etree import ElementTree as ET
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rebuild
import office


def sample():
    return {
        'title': '合成核对', 'summary': '合成数据', 'scope': '元', 'asOf': '2026-12-15', 'source': '示例',
        'columns': ['组', '销售', '调整', '净额'], 'rows': [['甲', 100, -100, 0], ['乙', 20, 0, 20]],
        'sumColumns': [1, 2, 3], 'chart': {'kind': 'bar', 'x': 0, 'y': 3},
    }


def rules():
    return [{'column': 3, 'left': 1, 'op': '+', 'right': 2}]


def part(raw, name):
    with ZipFile(io.BytesIO(raw)) as archive:
        return ET.fromstring(archive.read(name))


class OfficeReports(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import docx
            import openpyxl
            import xlsxwriter
        except ImportError as e:
            raise unittest.SkipTest(f'Requires the Office image dependencies: {e}') from e

    def test_linked_totals_and_native_chart_caches(self):
        from openpyxl import load_workbook
        d = sample()
        d['rowFormulas'] = rules()
        d['rows'][1][3] = None
        d['summaryTable'] = {'groupColumn': 0, 'sumColumns': [3]}
        raw, _ = rebuild.generate(d, 'xlsx')
        book = load_workbook(io.BytesIO(raw), data_only=False)
        self.assertEqual(book['明细']['D2'].value, '=B2+C2')
        self.assertEqual(book['明细']['D4'].value, '=SUM(D2:D3)')
        self.assertEqual(book['概览']['B4'].value, "='明细'!D4")
        self.assertTrue(book['分组汇总']['B2'].value.startswith('=SUMPRODUCT('))
        self.assertTrue(book['概览'].sheet_properties.pageSetUpPr.fitToPage)
        self.assertNotEqual(book['概览'].page_setup.fitToHeight, 0)
        cached = load_workbook(io.BytesIO(raw), data_only=True)
        self.assertEqual(cached['明细']['D2'].value, 0)
        self.assertEqual(cached['概览']['B4'].value, 20)
        self.assertEqual(cached['分组汇总']['B2'].value, 0)
        chart = part(raw, 'xl/charts/chart1.xml')
        for key, expected in [('cat', ['甲', '乙']), ('val', ['0', '20']), ('tx', ['净额'])]:
            self.assertEqual([p.text for p in chart.findall(f'.//{{*}}ser/{{*}}{key}//{{*}}pt/{{*}}v')], expected)

    def test_zero_total_and_no_implicit_formula(self):
        from openpyxl import load_workbook
        d = sample()
        d['rows'][1][3] = 0
        raw, _ = rebuild.generate(d, 'xlsx')
        self.assertEqual(load_workbook(io.BytesIO(raw))['明细']['D3'].value, 0)
        self.assertEqual(load_workbook(io.BytesIO(raw), data_only=True)['概览']['B4'].value, 0)

    def test_explicit_upgrade_and_derived_change(self):
        source = sample()
        old, _ = rebuild.generate(source, 'xlsx', legacy=True)
        self.assertFalse(part(old, 'xl/charts/chart1.xml').findall('.//{*}val//{*}pt'))
        patch = {'rowFormulas': rules(), 'summary': '净额 120 元',
                 'cells': [{'row': 0, 'column': 1, 'value': 200}]}
        revised, changes = rebuild.edit(source, patch, 'xlsx')
        self.assertEqual(revised['rows'][0][3], 100)
        self.assertEqual(changes[-1], {'row': 0, 'column': 3, 'derived': True, 'delta': '100'})
        self.assertEqual(source['rows'][0][3], 0)
        with self.assertRaisesRegex(ValueError, 'edit_formula_inputs_only'):
            rebuild.edit(revised, {'cells': [{'row': 0, 'column': 3, 'value': 500}]}, 'xlsx')
        with self.assertRaisesRegex(ValueError, 'review_summary'):
            rebuild.edit(revised, {'cells': [{'row': 0, 'column': 1, 'value': 50}]}, 'xlsx')

    def test_reject_untrusted_and_inconsistent_rules(self):
        for invalid in [{'op': '=DDE()'}, {'op': '-'}, {'column': 1}, {'left': 3}, {'left': True}, {'right': 90}]:
            with self.subTest(rule=invalid), self.assertRaises(ValueError):
                office.validate({**sample(), 'rowFormulas': [{**rules()[0], **invalid}]}, 'xlsx')

    def test_wps_bookmark_targets(self):
        d = sample()
        raw, _ = rebuild.generate(d, 'docx')
        xml = part(raw, 'word/document.xml')
        w = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
        anchors = [x.get(w + 'anchor') for x in xml.iter(w + 'hyperlink')]
        self.assertEqual([x.get(w + 'name') for x in xml.iter(w + 'bookmarkStart')], anchors)
        self.assertEqual(len(set(anchors)), 3)
        for target in anchors:
            self.assertRegex(target, r'^_Toc[0-9]+$')
        self.assertEqual(len(list(xml.iter(w + 'cantSplit'))), 3)

    def test_revise_compatible_prior_generator_xlsx_with_row_formulas_and_docx(self):
        baseline_hash = '86030ed2515c466dddcb4f969cd6d309277c7c68c8c12f20add2b2ab47db8e88'
        for fmt in ('xlsx', 'docx'):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                d = sample()
                if fmt == 'xlsx':
                    d['rowFormulas'] = rules()
                orig_path = tmp_dir / f'orig.{fmt}'
                raw, _ = rebuild.generate(d, fmt, legacy=False)
                orig_path.write_bytes(raw)
                recipe_path = tmp_dir / f'orig.{fmt}.recipe.json'
                manifest = {
                    'schema': 'codex-report-v1',
                    'format': fmt,
                    'version': 1,
                    'generatorSha256': baseline_hash,
                    'sha256': rebuild.digest(raw),
                    'data': d,
                    'dataSha256': rebuild.digest(rebuild.encoded(d)),
                    'formulas': rebuild.metrics(d, fmt),
                    'changes': {},
                    'visualReview': 'required',
                }
                recipe_path.write_bytes(rebuild.encoded(manifest))
                changes_path = tmp_dir / 'changes.json'
                changes_path.write_text(json.dumps({'title': '修订后标题'}, ensure_ascii=False), encoding='utf-8')
                out_path = tmp_dir / f'revised.{fmt}'
                args = types.SimpleNamespace(
                    command='revise',
                    original=orig_path,
                    recipe=recipe_path,
                    changes=changes_path,
                    output=out_path,
                )
                rebuild.build(args)
                self.assertTrue(out_path.is_file())
                new_manifest = json.loads((tmp_dir / f'revised.{fmt}.recipe.json').read_text(encoding='utf-8'))
                self.assertEqual(new_manifest['version'], 2)
                self.assertNotIn('templateUpgrade', new_manifest['changes'])

    def test_create_minimal_xlsx_without_sum_columns_or_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            minimal = {
                'title': '最小报表', 'summary': '仅含必填项', 'scope': '元',
                'asOf': '2026-12-28', 'source': '示例',
                'columns': ['店铺', '净销售额（元）'], 'rows': [['甲店', 100]],
            }
            recipe = tmp_dir / 'min.json'
            recipe.write_text(json.dumps(minimal, ensure_ascii=False), encoding='utf-8')
            out_path = tmp_dir / 'min.xlsx'
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rebuild.build(types.SimpleNamespace(command='create', recipe=recipe, output=out_path))
            self.assertTrue(out_path.is_file())
            summary = json.loads(buf.getvalue())
            self.assertEqual(summary['format'], 'xlsx')


class OfficeDeliverableSelfChecks(unittest.TestCase):
    """Dependency-free checks for deliverable header, sum-column, HTML visual audit and generator lineage."""

    def test_create_minimal_json_omitting_sum_columns_and_notes_html_and_csv(self):
        for fmt in ('html', 'csv'):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                minimal = {
                    'title': '最小报表', 'summary': '不含可选字段', 'scope': '元',
                    'asOf': '2026-12-28', 'source': '示例',
                    'columns': ['店铺', '净销售额（元）'], 'rows': [['甲店', 100], ['乙店', 200]],
                }
                recipe = tmp_dir / 'min.json'
                recipe.write_text(json.dumps(minimal, ensure_ascii=False), encoding='utf-8')
                out_path = tmp_dir / f'min.{fmt}'
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rebuild.build(types.SimpleNamespace(command='create', recipe=recipe, output=out_path))
                self.assertTrue(out_path.is_file())
                summary = json.loads(buf.getvalue())
                if fmt == 'html':
                    self.assertEqual(summary['visualReview'], 'passed')

    def test_prior_generators_retains_baseline_hash_as_compatible_not_legacy(self):
        baseline_hash = '86030ed2515c466dddcb4f969cd6d309277c7c68c8c12f20add2b2ab47db8e88'
        self.assertIn(baseline_hash, rebuild.PRIOR_GENERATORS)
        self.assertIn(baseline_hash, rebuild.COMPATIBLE_PRIOR_GENERATORS)
        self.assertNotIn(baseline_hash, rebuild.LEGACY_PRIOR_GENERATORS)
        # Simulate real origin/main HTML recipe whose snapshot['data'] includes '_htmlVisualReview'
        # and participates in dataSha256; verify v1 -> v2 -> v3 revise all succeed with visualReview='passed'.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            d = sample()
            raw, _ = rebuild.generate(d, 'html')
            self.assertIn('_htmlVisualReview', d)
            orig_path = tmp_dir / 'orig.html'
            orig_path.write_bytes(raw)
            recipe_path = tmp_dir / 'orig.html.recipe.json'
            manifest = {
                'schema': 'codex-report-v1',
                'format': 'html',
                'version': 1,
                'generatorSha256': baseline_hash,
                'sha256': rebuild.digest(raw),
                'data': d,
                'dataSha256': rebuild.digest(rebuild.encoded(d)),
                'formulas': rebuild.metrics(d, 'html'),
                'changes': {},
                'visualReview': 'required',
            }
            recipe_path.write_bytes(rebuild.encoded(manifest))
            changes_v2 = tmp_dir / 'changes_v2.json'
            changes_v2.write_text(json.dumps({'title': '修订后网页标题V2'}, ensure_ascii=False), encoding='utf-8')
            out_v2 = tmp_dir / 'revised_v2.html'
            buf_v2 = io.StringIO()
            with contextlib.redirect_stdout(buf_v2):
                rebuild.build(types.SimpleNamespace(
                    command='revise',
                    original=orig_path,
                    recipe=recipe_path,
                    changes=changes_v2,
                    output=out_v2,
                ))
            self.assertIn('修订后网页标题V2', out_v2.read_text(encoding='utf-8'))
            self.assertEqual(json.loads(buf_v2.getvalue())['visualReview'], 'passed')
            v2_recipe = tmp_dir / 'revised_v2.html.recipe.json'
            self.assertNotIn('_htmlVisualReview', json.loads(v2_recipe.read_text(encoding='utf-8'))['data'])

            # Revise v2 -> v3 as well
            changes_v3 = tmp_dir / 'changes_v3.json'
            changes_v3.write_text(json.dumps({'title': '修订后网页标题V3'}, ensure_ascii=False), encoding='utf-8')
            out_v3 = tmp_dir / 'revised_v3.html'
            buf_v3 = io.StringIO()
            with contextlib.redirect_stdout(buf_v3):
                rebuild.build(types.SimpleNamespace(
                    command='revise',
                    original=out_v2,
                    recipe=v2_recipe,
                    changes=changes_v3,
                    output=out_v3,
                ))
            self.assertIn('修订后网页标题V3', out_v3.read_text(encoding='utf-8'))
            self.assertEqual(json.loads(buf_v3.getvalue())['visualReview'], 'passed')

    def test_reject_raw_internal_column_headers_and_allow_valid_headers(self):
        for bad_col in ('netSalesCents', 'grossMarginRate', 'conv_rate', 'gmv_cents', 'skuCount'):
            d = sample()
            d['columns'] = ['组', bad_col, '调整', '净额']
            with self.subTest(bad_col=bad_col), self.assertRaisesRegex(ValueError, 'raw_internal_column_header'):
                office.validate(d, 'xlsx')
        # Valid Chinese and standard uppercase acronyms (SKU, ROI) must pass.
        ok = sample()
        ok['columns'] = ['SKU', '净销售额（元）', 'ROI', '净额']
        ok['sumColumns'] = [1, 3]
        office.validate(ok, 'xlsx')

    def test_reject_non_additive_sum_columns(self):
        for bad_header in ('退货率（%）', 'ROI', 'ROAS', '客单价（元）', '均价', '周转天数', '类目排名'):
            d = sample()
            d['columns'] = ['组', bad_header, '调整', '净额']
            d['sumColumns'] = [1, 3]
            with self.subTest(bad_header=bad_header), self.assertRaisesRegex(ValueError, 'non_additive_sum_column'):
                office.validate(d, 'xlsx')

    def test_html_visual_audit_blocks_broken_svg_placeholders_and_raw_analysis_fence(self):
        good = sample()
        office.validate(good, 'html')
        out = io.BytesIO()
        office.html(good, out)
        self.assertTrue(good['_htmlVisualReview']['passed'])

        bad_fence = sample()
        bad_fence['summary'] = '摘要含未转换围栏 ```analysis {"metrics":[]}```'
        office.validate(bad_fence, 'html')
        with self.assertRaisesRegex(ValueError, 'html_visual_check_failed'):
            office.html(bad_fence, io.BytesIO())

        audit_empty_svg = office._audit_html_static('<html><body><svg viewBox="0 0 10 10"></svg></body></html>')
        self.assertFalse(audit_empty_svg['passed'])
        self.assertIn('empty_svg_chart', audit_empty_svg['issues'])

        audit_nan = office._audit_html_static('<html><body><svg><rect x="NaN" y="0" width="10" height="10"/></svg></body></html>')
        self.assertFalse(audit_nan['passed'])
        self.assertIn('svg_invalid_coords', audit_nan['issues'])

        audit_obj = office._audit_html_static('<html><body><p>[object Object]</p></body></html>')
        self.assertFalse(audit_obj['passed'])
        self.assertIn('raw_placeholder_leak', audit_obj['issues'])


if __name__ == '__main__':
    unittest.main()
