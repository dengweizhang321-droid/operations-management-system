"""Run inside the pinned Pi image with python3 -I -B test_office.py."""
import io
from pathlib import Path
import sys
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


if __name__ == '__main__':
    unittest.main()
