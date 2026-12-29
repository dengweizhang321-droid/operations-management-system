"""Generate a single report from bounded, passive, versioned JSON.

python3 -I /opt/pi/office.py /workspace/work/data.json /workspace/outputs/report.xlsx

{"version":1, "title":"分析报告", "summary":"结论", "asOf":"数据截止日期",
 "scope":"筛选条件和单位", "source":"数据来源", "columns":["名称","金额（元）"],
 "rows":[["示例",100]], "sumColumns":[1], "notes":["口径说明"],
 "chart":{"kind":"bar","x":0,"y":1}}

For a long DOCX or PDF use an optional "sections" array after the summary:
[{"heading":"趋势与原因","paragraphs":["第一段。","第二段。"]}]
Up to 30 sections, 40 paragraphs each, 1800 characters per paragraph and
120000 body characters total. Oversized reports are rejected, not clipped.
Supply display units, not implicit cents. Column indices are zero based.
Pass identifiers as strings. Null means missing. Only explicitly additive
columns belong in sumColumns. Use a fresh name per revision. For long tables
use xlsx or csv. No code, URL, external template, or workbook is executed.
XLSX: sumColumns also drives live overview totals. For a known row calculation
use "rowFormulas":[{"column":4,"left":2,"op":"+","right":3}]. This writes
E2=C2+D2 and the equivalent for every data row. Use + or - and numeric
input columns only. Supply null or the matching result in the output column.
Never infer formulas from column names. Conclusions are dated snapshots.
Successful generation prints the data dimensions and checks performed.
Review omitted fields and layout separately before reporting completion.
"""
import argparse
import csv
from decimal import Decimal
from html import escape
import io
from itertools import zip_longest
import json
import math
from pathlib import Path
import re
import sys
import zipfile

FONT = 'Noto Sans SC'
TEAL = '12655D'
INK = '183338'
MINT = 'EBF6F2'
MAX_INPUT = 20 * 1024 * 1024
_RAW_INTERNAL_HEADER_RE = re.compile(
    r'^[a-z]+(?:_[a-z0-9]+)+$|^[a-z]+(?:[A-Z][a-z0-9]*)*(?:Cents|Rate|Pct|Qty|Count|Id|Amount|Ratio|Bps)$'
)
_NON_ADDITIVE_HEADER_RE = re.compile(
    r'(?:率|占比|份额|ROI|ROAS|客单价|均价|单价|周转天数|周转次数|排名|名次)',
    re.I,
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def text(value, maximum):
    return (isinstance(value, str) and len(value) <= maximum and
            not re.search(r'[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', value))


def number(value):
    return type(value) in (int, float) and abs(value) < 10 ** 15 and math.isfinite(value)


def display(value):
    return '—' if value is None else str(value)


def calculate(row, spec):
    left, right = row[spec['left']], row[spec['right']]
    require(number(left) and number(right), 'numeric_operands_required')
    a, b = Decimal(str(left)), Decimal(str(right))
    result = a + b if spec['op'] == '+' else a - b
    value = int(result) if result == result.to_integral_value() else float(result)
    require(number(value) and Decimal(str(value)) == result, 'unsafe_formula_precision')
    return value


def validate(d, fmt):
    require(isinstance(d, dict) and d.get('version', 1) == 1, 'recipe_version')
    require(set(d) <= {'version', 'title', 'summary', 'source', 'asOf', 'scope', 'notes', 'columns',
                       'rows', 'sumColumns', 'rowFormulas', 'chart', 'summaryTable', 'sections',
                       'imageColumn', 'linkColumn'}, 'unexpected_fields')
    for key, length in [('title', 80), ('summary', 600), ('source', 200), ('asOf', 60), ('scope', 300)]:
        require(text(d.get(key), length) and d[key].strip(), 'invalid_' + key)
    if 'sections' in d:
        sections = d['sections']
        require(fmt in ('docx', 'pdf') and isinstance(sections, list) and 1 <= len(sections) <= 30,
                'invalid_sections')
        total = 0
        for section in sections:
            require(isinstance(section, dict) and set(section) == {'heading', 'paragraphs'} and
                    text(section['heading'], 80) and section['heading'].strip(), 'invalid_section_heading')
            paragraphs = section['paragraphs']
            require(isinstance(paragraphs, list) and 1 <= len(paragraphs) <= 40 and
                    all(text(p, 1800) and p.strip() for p in paragraphs), 'invalid_section_paragraphs')
            total += sum(map(len, paragraphs))
        require(total <= 120000, 'report_too_long')
    headers, rows = d.get('columns'), d.get('rows')
    require(isinstance(headers, list) and 1 <= len(headers) <= 128 and
            all(text(c, 120) and c.strip() for c in headers) and len(set(headers)) == len(headers), 'invalid_columns')
    for col_name in headers:
        require(not _RAW_INTERNAL_HEADER_RE.fullmatch(col_name.strip()), 'raw_internal_column_header')
    require(isinstance(rows, list) and 1 <= len(rows) <= 100000 and
            len(rows) * len(headers) <= 500000, 'use_smaller_dataset')
    for row in rows:
        require(isinstance(row, list) and len(row) == len(headers) and
                all(v is None or text(v, 4096) or number(v) for v in row), 'invalid_row')
    if 'rowFormulas' in d:
        rules = d['rowFormulas']
        require(fmt == 'xlsx' and isinstance(rules, list) and 1 <= len(rules) <= len(headers), 'invalid_row_formulas')
        targets = set()
        for spec in rules:
            require(isinstance(spec, dict) and set(spec) == {'column', 'left', 'op', 'right'} and
                    spec['op'] in ('+', '-') and all(type(spec[k]) is int and 0 <= spec[k] < len(headers)
                    for k in ('column', 'left', 'right')) and spec['column'] not in targets, 'invalid_row_formula')
            targets.add(spec['column'])
        for spec in rules:
            require(not targets.intersection((spec['left'], spec['right'])), 'formula_chain_not_supported')
            j = spec['column']
            for row in rows:
                value = calculate(row, spec)
                require(row[j] is None or row[j] == value, 'formula_result_mismatch')
                row[j] = value
    notes = d.setdefault('notes', [])
    require(isinstance(notes, list) and len(notes) <= 20 and all(text(s, 400) for s in notes), 'invalid_notes')
    sums = d.setdefault('sumColumns', [])
    require(isinstance(sums, list) and all(type(j) is int and 0 <= j < len(headers)
            and all(number(row[j]) for row in rows) for j in sums) and len(set(sums)) == len(sums), 'invalid_sum_columns')
    for j in sums:
        require(not _NON_ADDITIVE_HEADER_RE.search(headers[j]), 'non_additive_sum_column')
    if 'imageColumn' in d:
        ic = d['imageColumn']
        require(fmt == 'html' and type(ic) is int and 0 <= ic < len(headers), 'invalid_image_column')
    if 'linkColumn' in d:
        lc = d['linkColumn']
        require(fmt == 'html' and type(lc) is int and 0 <= lc < len(headers), 'invalid_link_column')
    chart = d.get('chart')
    if chart is not None:
        require(isinstance(chart, dict), 'invalid_chart')
        kind = chart.get('kind')
        if kind in ('bar', 'line', 'horizontal_bar', 'pie_donut'):
            require(set(chart) <= {'kind', 'x', 'y', 'title'} and {'x', 'y'} <= set(chart) and
                    all(type(chart.get(k)) is int and 0 <= chart[k] < len(headers) for k in ('x', 'y')) and
                    chart['x'] != chart['y'] and len(rows) <= 100 and
                    all(r[chart['x']] is not None and number(r[chart['y']]) for r in rows), 'invalid_chart')
        elif kind == 'stacked_bar':
            require(fmt == 'html' and set(chart) <= {'kind', 'x', 'series', 'title'} and {'x', 'series'} <= set(chart) and
                    type(chart['x']) is int and 0 <= chart['x'] < len(headers) and
                    isinstance(chart['series'], list) and 2 <= len(chart['series']) <= 6 and
                    all(type(c) is int and 0 <= c < len(headers) and c != chart['x'] for c in chart['series']) and
                    len(rows) <= 60 and all(r[chart['x']] is not None and all(number(r[c]) for c in chart['series']) for r in rows), 'invalid_chart')
        elif kind == 'dual_axis':
            require(fmt == 'html' and set(chart) <= {'kind', 'x', 'y', 'y2', 'title'} and {'x', 'y', 'y2'} <= set(chart) and
                    all(type(chart[k]) is int and 0 <= chart[k] < len(headers) for k in ('x', 'y', 'y2')) and
                    len({chart['x'], chart['y'], chart['y2']}) == 3 and len(rows) <= 100 and
                    all(r[chart['x']] is not None and number(r[chart['y']]) and number(r[chart['y2']]) for r in rows), 'invalid_chart')
        elif kind == 'quadrant_scatter':
            require(fmt == 'html' and set(chart) <= {'kind', 'x', 'y', 'label', 'size', 'xMid', 'yMid', 'title'} and {'x', 'y'} <= set(chart) and
                    all(type(chart[k]) is int and 0 <= chart[k] < len(headers) for k in ('x', 'y')) and
                    chart['x'] != chart['y'] and len(rows) <= 100 and
                    all(number(r[chart['x']]) and number(r[chart['y']]) for r in rows), 'invalid_chart')
        elif kind == 'price_heatmap':
            require(fmt == 'html' and set(chart) <= {'kind', 'x', 'y', 'value', 'title'} and {'x', 'y', 'value'} <= set(chart) and
                    all(type(chart[k]) is int and 0 <= chart[k] < len(headers) for k in ('x', 'y', 'value')) and
                    len({chart['x'], chart['y'], chart['value']}) == 3 and len(rows) <= 200 and
                    all(r[chart['x']] is not None and r[chart['y']] is not None and number(r[chart['value']]) for r in rows), 'invalid_chart')
        else:
            require(False, 'invalid_chart')
    if 'summaryTable' in d:
        table = d['summaryTable']
        require(fmt == 'xlsx' and isinstance(table, dict) and set(table) == {'groupColumn', 'sumColumns'}, 'invalid_summary')
        group, measures = table['groupColumn'], table['sumColumns']
        require(type(group) is int and 0 <= group < len(headers)
                and isinstance(measures, list) and measures and all(type(j) is int and j in sums for j in measures)
                and len(set(measures)) == len(measures) and group not in measures
                and all(r[group] not in (None, '') for r in rows), 'invalid_summary_columns')
    if fmt in ('docx', 'pdf'):
        require(len(headers) <= 8 and len(rows) <= 500 and
                all(len(display(v)) <= 160 for r in rows for v in r), 'export_details_as_xlsx')
    if fmt == 'pptx':
        require(len(headers) <= 6 and len(rows) <= 160 and len(d['title']) <= 36 and
                len(d['summary']) <= 180 and all(len(c) <= 15 for c in headers) and
                all(len(display(v)) <= 20 for r in rows for v in r), 'use_shorter_slides_and_xlsx_details')
    if fmt == 'html':
        require(len(headers) * len(rows) <= 30000, 'export_details_as_xlsx')


def source(d):
    return f"来源　{d['source']}　　截至　{d['asOf']}　　范围　{d['scope']}"


def safe_csv(v):
    if isinstance(v, str) and (v.lstrip().startswith(('=', '+', '-', '@', '＝', '＋', '－', '＠')) or v.startswith(('\t', '\n', '\r'))):
        return "'" + v
    return v


def csv_rows(d):
    return [[safe_csv(v) for v in row] for row in [d['columns'], *d['rows']]]


def csv_report(d, out):
    tmp = io.StringIO(newline='')
    writer = csv.writer(tmp)
    rows = csv_rows(d)
    writer.writerows(rows)
    tmp.seek(0)
    for expected, stored in zip_longest(rows, csv.reader(tmp, strict=True)):
        require(expected is not None and stored ==
                ['' if v is None else str(v) for v in expected], 'csv_reopen')
    out.write(tmp.getvalue().encode('utf-8-sig'))


def xlsx(d, out, *, legacy=False):
    import openpyxl
    import xlsxwriter
    from xlsxwriter.utility import xl_col_to_name
    rows, columns = d['rows'], d['columns']
    n, w = len(rows), len(columns)
    rules = {rule['column']: rule for rule in d.get('rowFormulas', [])}

    def row_formula(j, line):
        rule = rules[j]
        return f"={xl_col_to_name(rule['left'])}{line}{rule['op']}{xl_col_to_name(rule['right'])}{line}"

    sums = {j: float(sum(Decimal(str(row[j])) for row in rows)) for j in d['sumColumns']}
    # Legacy output is only used for byte-for-byte authentication of a prior recipe.
    live = {} if legacy else {i: j for i, j in enumerate(sums, 1)}
    table = d.get('summaryTable')
    # Avoid quadratic recalculation for high-cardinality groupings. Preserve
    # the existing snapshot in that case and label it explicitly.
    if table:
        key, measures = table['groupColumn'], table['sumColumns']
        group_count = len({row[key] for row in rows})
        dynamic_groups = not legacy and n * group_count * len(measures) <= 5_000_000

    def grouped_formula(j, line):
        group, value = xl_col_to_name(key), xl_col_to_name(j)
        keys = f"'明细'!${group}$2:${group}${n + 1}"
        amounts = f"'明细'!${value}$2:${value}${n + 1}"
        # SUMIF would merge case, numeric-looking IDs and wildcard criteria.
        return (f"=SUMPRODUCT(--EXACT({keys},$A{line}),"
                f"--(ISTEXT({keys})=ISTEXT($A{line})),{amounts})")

    def reference(j):
        return f"='明细'!{xl_col_to_name(j)}{n + 2}"

    with xlsxwriter.Workbook(out, {'constant_memory': True, 'strings_to_urls': False,
                                    'strings_to_formulas': False}) as book:
        heading = book.add_format({'font_name': FONT, 'bold': True, 'font_color': 'white', 'bg_color': '#' + TEAL})
        body = book.add_format({'font_name': FONT, 'font_color': '#' + INK})
        total = book.add_format({'font_name': FONT, 'bold': True, 'bg_color': '#' + MINT})
        # Enforce literal text even for array-formula syntax such as {=...}.
        def write_cell(sheet, i, j, value, style):
            writer = sheet.write_string if isinstance(value, str) and value else sheet.write
            require(writer(i, j, value, style) == 0, 'xlsx_write')

        def write_row(sheet, i, row, style):
            for j, value in enumerate(row):
                write_cell(sheet, i, j, value, style)

        def print_layout(sheet, width, *, header=False):
            sheet.set_paper(9)  # A4
            sheet.set_landscape()
            sheet.set_margins(.3, .3, .45, .45)
            # Do not shrink a 128-column export down to illegible microprint.
            sheet.fit_to_pages(max(1, (width + 7) // 8), 0)
            if header:
                sheet.repeat_rows(0)
            sheet.set_footer('&C&P / &N')

        info = book.add_worksheet('概览')
        print_layout(info, 2)
        info.set_column(0, 0, 18)
        info.set_column(1, 1, 72)
        wrap = book.add_format({'font_name': FONT, 'text_wrap': True, 'valign': 'vcenter'})
        overview = [('标题', d['title']), ('结论', d['summary']), ('数据来源', d['source']),
                    ('截止日期', d['asOf']), ('范围与单位', d['scope']),
                    *(('口径说明', t) for t in d['notes'])]
        if live:
            overview[1:2] = [*((columns[j] + ' · 合计', sums[j]) for j in live.values()),
                             ('生成时结论', d['summary']),
                             ('更新说明', '修改明细后请以上方实时合计为准，文字结论为生成时快照。')]
            if table:
                message = ('金额随明细更新，新增或更名的分组请重新生成。' if dynamic_groups else
                           '分组计算量较大，此页为生成时快照。修改明细后请重新生成。')
                overview.append(('分组汇总', message))
            info.set_column(0, 0, 28)
            live_label = book.add_format({'font_name': FONT, 'bold': True, 'font_color': 'white',
                                          'bg_color': '#' + TEAL, 'text_wrap': True})
        height = 0
        for i, (label, value) in enumerate(overview):
            lines = 1 + len(label) // 12 if i in live else 1 + len(value) // 32 + value.count('\n')
            points = min(400, (22 if i in live else 24) * lines)
            info.set_row(i, points)
            height += points
            if i in live:
                info.write_string(i, 0, label, live_label)
                info.write_formula(i, 1, reference(live[i]), total, value)
                continue
            info.write(i, 0, label, heading)
            write_cell(info, i, 1, value, wrap)
        # WPS otherwise spills a chart border onto an empty second page.
        # Preserve readable print dimensions for very long notes.
        if not legacy and height + (215 if d.get('chart') else 0) <= 720:
            info.fit_to_pages(1, 1)
        data = book.add_worksheet('明细')
        print_layout(data, w, header=True)
        data.freeze_panes(1, 0)
        data.autofilter(0, 0, n, w - 1)
        for j, label in enumerate(columns):
            width = max(len(label), *(len(display(r[j])) for r in rows[:100]))
            data.set_column(j, j, max(14, min(54, width * 2 + 4)))
        write_row(data, 0, columns, heading)
        for i, row in enumerate(rows, start=1):
            for j, value in enumerate(row):
                if j in rules:
                    data.write_formula(i, j, row_formula(j, i + 1), body, value)
                else:
                    write_cell(data, i, j, value, body)
        if d['sumColumns'] and 0 not in d['sumColumns']:
            data.write(n + 1, 0, '合计', total)
        for j in d['sumColumns']:
            letter = xl_col_to_name(j)
            data.write_formula(n + 1, j, f'=SUM({letter}2:{letter}{n + 1})', total, sums[j])
        groups = {}
        if table:
            rollup = book.add_worksheet('分组汇总')
            print_layout(rollup, 1 + len(measures), header=True)
            rollup.freeze_panes(1, 1)
            rollup.set_column(0, len(measures), 26)
            write_row(rollup, 0, [columns[j] for j in [key, *measures]], heading)
            for row in rows:
                if row[key] not in groups:
                    groups[row[key]] = [Decimal(0)] * len(measures)
                for i, col in enumerate(measures):
                    groups[row[key]][i] += Decimal(str(row[col]))
            for i, (name, totals) in enumerate(groups.items(), start=1):
                write_cell(rollup, i, 0, name, body)
                for col, (j, amount) in enumerate(zip(measures, totals), 1):
                    if dynamic_groups:
                        rollup.write_formula(i, col, grouped_formula(j, i + 1), body, float(amount))
                    else:
                        write_cell(rollup, i, col, float(amount), body)
            rollup.autofilter(0, 0, len(groups), len(measures))
        spec = d.get('chart')
        if spec:
            x, y = spec['x'], spec['y']
            chart = book.add_chart({'type': spec['kind']})
            series = {'name': ['明细', 0, y], 'categories': ['明细', 1, x, n, x], 'values': ['明细', 1, y, n, y]}
            if not legacy:
                # constant_memory flushes detail rows before the chart XML is written.
                if len(rows) <= 15:
                    chart.set_size({'width': 610, 'height': 245})
                series.update(name_data=[columns[y]], categories_data=[r[x] for r in rows],
                              values_data=[r[y] for r in rows])
            chart.add_series(series)
            chart.set_title({'name': columns[y]})
            chart.set_legend({'none': True})
            # Keep the source notes and the chart in the same printable columns.
            info.insert_chart(len(overview) + 1, 0, chart, {'x_offset': 4})
    out.seek(0)
    check = openpyxl.load_workbook(out, read_only=True, data_only=True)
    try:
        require(list(check['概览'].values) == [(k, None if v == '' else v) for k, v in overview], 'xlsx_overview')
        if groups:
            rollup = check['分组汇总']
            require(rollup.max_row == len(groups) + 1 and rollup.max_column == len(measures) + 1,
                    'xlsx_group_shape')
            stored = rollup.iter_rows(values_only=True)
            require(next(stored, None) == tuple(columns[j] for j in [key, *measures]), 'xlsx_group_header')
            for group, row in zip_longest(groups.items(), stored):
                require(group is not None and row is not None, 'xlsx_group_shape')
                name, totals = group
                require(len(row) == len(totals) + 1 and row[0] == name and
                        all(number(v) and math.isclose(v, float(t), rel_tol=1e-14)
                            for v, t in zip(row[1:], totals)), 'xlsx_group_result')
        data = check['明细']
        require(data.max_row == n + 1 + bool(sums) and data.max_column == w, 'xlsx_shape')
        count = 0
        for i, row in enumerate(data.iter_rows(values_only=True)):
            count += 1
            require(len(row) == w, 'xlsx_shape')
            if i <= n:
                expected = columns if i == 0 else rows[i - 1]
                require(all((a in ('', None) and b is None) or a == b or
                            (number(a) and number(b) and math.isclose(a, b, rel_tol=1e-14))
                            for a, b in zip(expected, row)), 'xlsx_reopen')
            else:
                require(all(number(row[j]) and math.isclose(row[j], v, rel_tol=1e-14) for j, v in sums.items()), 'xlsx_cache')
        require(count == n + 1 + bool(sums), 'xlsx_shape')
    finally:
        check.close()
    if sums or rules:
        # Cached display values alone cannot prove the formulas survived.
        out.seek(0)
        formulas = openpyxl.load_workbook(out, read_only=True, data_only=False, keep_links=False)
        try:
            if live:
                overview_rows = formulas['概览'].iter_rows(min_row=2, max_row=1 + len(live))
                for row, j in zip_longest(overview_rows, live.values()):
                    require(row and j is not None and row[1].value == reference(j) and row[1].data_type == 'f',
                            'xlsx_live_formula')
            if table and dynamic_groups:
                for i, row in enumerate(formulas['分组汇总'].iter_rows(min_row=2), 2):
                    for cell, j in zip(row[1:], measures):
                        require(cell.data_type == 'f' and cell.value == grouped_formula(j, i), 'xlsx_group_formula')
            for i, row in enumerate(formulas['明细'].iter_rows(min_row=2), 2):
                if i <= n + 1:
                    for j in rules:
                        require(row[j].data_type == 'f' and row[j].value == row_formula(j, i), 'xlsx_row_formula')
                else:
                    for j in sums:
                        letter = xl_col_to_name(j)
                        require(row[j].data_type == 'f' and row[j].value == f'=SUM({letter}2:{letter}{n + 1})',
                                'xlsx_formula')
        finally:
            formulas.close()


def docx(d, out, *, legacy=False):
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.enum.section import WD_ORIENT
    from docx.shared import Mm, RGBColor, Pt
    from unicodedata import east_asian_width
    doc = Document()
    for name in ('Normal', 'Heading 1', 'Title'):
        style = doc.styles[name]
        style.font.name = FONT
        style.element.rPr.rFonts.set(qn('w:eastAsia'), FONT)
        style.font.color.rgb = RGBColor.from_string(INK if name == 'Normal' else TEAL)
    doc.styles['Normal'].font.size = Pt(10)
    if not legacy:
        doc.styles['Normal'].paragraph_format.widow_control = True
        for name in ('Heading 2', 'Header', 'Footer'):
            style = doc.styles[name]
            style.font.name = FONT
            style.element.rPr.rFonts.set(qn('w:eastAsia'), FONT)
    section = doc.sections[0]
    wide = len(d['columns']) >= 6
    section.orientation = WD_ORIENT.LANDSCAPE if wide else WD_ORIENT.PORTRAIT
    section.page_width, section.page_height = (Mm(297), Mm(210)) if wide else (Mm(210), Mm(297))
    section.left_margin = section.right_margin = Mm(20)
    section.header.paragraphs[0].text = d['title']
    footer = section.footer.paragraphs[0]
    footer.add_run('第 ')
    page = OxmlElement('w:fldSimple')
    page.set(qn('w:instr'), 'PAGE')
    footer._p.append(page)
    footer.add_run(' 页')
    doc.add_heading(d['title'], 0)
    doc.add_paragraph(source(d))
    # WPS PDF export corrupts destinations for plain section_N anchors.
    bookmark = 'section_' if legacy else '_Toc51320110'
    toc = doc.add_paragraph('目录　　')
    for i, label in enumerate(['01 主要结论', '02 数据明细', '03 口径说明'], 1):
        link = OxmlElement('w:hyperlink')
        link.set(qn('w:anchor'), bookmark + str(i))
        if not legacy:
            link.set(qn('w:history'), '1')
        link.append(toc.add_run(label)._r)
        toc._p.append(link)
        if i < 3:
            toc.add_run('　　 ')
    def heading(i, title):
        p = doc.add_heading(title, 1)
        start = OxmlElement('w:bookmarkStart')
        start.set(qn('w:id'), str(i))
        start.set(qn('w:name'), bookmark + str(i))
        end = OxmlElement('w:bookmarkEnd')
        end.set(qn('w:id'), str(i))
        p._p.insert(1, start)
        p._p.append(end)
    heading(1, '01  主要结论')
    doc.add_paragraph(d['summary'])
    for chapter in d.get('sections', []):
        doc.add_heading(chapter['heading'], 2)
        for content in chapter['paragraphs']:
            doc.add_paragraph(content)
    heading(2, '02  数据明细')
    table = doc.add_table(rows=0, cols=len(d['columns']))
    table.style = 'Light Shading Accent 1'
    # Reserve extra width for IDs. CJK glyphs occupy roughly two Latin cells.
    table.autofit = False
    def cell_width(value):
        return sum(2 if east_asian_width(c) in ('W', 'F') else 1 for c in display(value))

    weights = [min(30, max(10, cell_width(label), *(cell_width(r[j]) for r in d['rows'])))
               for j, label in enumerate(d['columns'])]
    available = section.page_width - section.left_margin - section.right_margin
    for col, weight in zip(table.columns, weights):
        col.width = int(available * weight / sum(weights))
    for i, row in enumerate([d['columns'], *d['rows']]):
        tr = table.add_row()
        if not legacy:
            tr._tr.get_or_add_trPr().append(OxmlElement('w:cantSplit'))
        if not i:
            tr._tr.get_or_add_trPr().append(OxmlElement('w:tblHeader'))
        for cell, value in zip(tr.cells, row):
            cell.text = display(value)
    heading(3, '03  口径说明')
    for note in d['notes'] or [source(d)]:
        doc.add_paragraph(note)
    doc.save(out)
    out.seek(0)
    checked = Document(out)
    require([p.text for p in checked.paragraphs] == [p.text for p in doc.paragraphs] and
            len(checked.tables) == 1, 'docx_reopen')
    for row, expected in zip_longest(checked.tables[0].rows, [d['columns'], *d['rows']]):
        require(row is not None and expected is not None and
                [c.text for c in row.cells] == [display(v).replace('\r', '\n') for v in expected],
                'docx_detail')


def pptx(d, out):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches as I, Pt
    pres = Presentation()
    # The default template carries a binary printer driver settings part.
    # It is not used by this deck and would fail the OOXML binary policy.
    for relation in list(pres.part.rels.values()):
        if relation.reltype.endswith('/printerSettings'):
            pres.part.drop_rel(relation.rId)
    pres.slide_width, pres.slide_height = I(13.333), I(7.5)

    def label(slide, value, top, height, size, color=INK):
        box = slide.shapes.add_textbox(I(.65), I(top), I(12), I(height)).text_frame
        box.word_wrap = True
        box.text = value
        for p in box.paragraphs:
            p.font.name = FONT
            p.font.size = Pt(size)
            p.font.color.rgb = RGBColor.from_string(color)

    def page(title):
        slide = pres.slides.add_slide(pres.slide_layouts[6])
        label(slide, title, .3, 1.1, 24, TEAL)
        label(slide, str(len(pres.slides)), 7, .4, 10)
        return slide

    first = page(d['title'])
    label(first, d['summary'], 1.5, 3.8, 19)
    spec = d.get('chart')
    if spec:
        # python-pptx uses a separate XlsxWriter for embedded category
        # labels. Keep untrusted text out of its formula/URL conversion.
        labels = [d['columns'][spec['y']], *(display(r[spec['x']]) for r in d['rows'])]
        require(not any(re.match(r'(?i)(?:=|\{=|(?:https?|ftp|mailto|internal|external):)', s) for s in labels),
                'unsafe_chart_label')
        data = CategoryChartData()
        data.categories = [display(r[spec['x']]) for r in d['rows']]
        data.add_series(d['columns'][spec['y']], [r[spec['y']] for r in d['rows']])
        style = XL_CHART_TYPE.LINE if spec['kind'] == 'line' else XL_CHART_TYPE.BAR_CLUSTERED
        page(d['columns'][spec['y']]).shapes.add_chart(style, I(.65), I(1.45), I(12), I(5.3), data)
    for start in range(0, len(d['rows']), 8):
        slide = page(f"数据明细　{start // 8 + 1}")
        rows = [d['columns'], *d['rows'][start:start + 8]]
        table = slide.shapes.add_table(len(rows), len(rows[0]), I(.65), I(1.45), I(12), I(.58 * len(rows))).table
        for i, row in enumerate(rows):
            for j, v in enumerate(row):
                cell = table.cell(i, j)
                cell.text = display(v)
                cell.fill.solid()
                cell.fill.fore_color.rgb = RGBColor.from_string(TEAL if not i else MINT)
                for p in cell.text_frame.paragraphs:
                    p.font.name = FONT
                    p.font.size = Pt(11)
                    p.font.color.rgb = RGBColor.from_string('FFFFFF' if not i else INK)
    pages = [source(d)]
    for note in d['notes']:
        if len(pages[-1]) + len(note) > 450:
            pages.append(note)
        else:
            pages[-1] += '\n\n' + note
    for i, line in enumerate(pages):
        label(page('口径说明' if i else '数据来源与范围'), line, 1.45, 5.4, 14)
    pres.save(out)
    out.seek(0)
    checked = Presentation(out)
    require(len(checked.slides) == len(pres.slides), 'pptx_reopen')
    offset = charts = 0
    for original, stored in zip(pres.slides, checked.slides):
        require([s.text for s in stored.shapes if s.has_text_frame] ==
                [s.text for s in original.shapes if s.has_text_frame], 'pptx_text')
        for shape in stored.shapes:
            if shape.has_chart:
                charts += 1
                require(spec and list(shape.chart.series[0].values) ==
                        [r[spec['y']] for r in d['rows']], 'pptx_chart')
            if shape.has_table:
                expected = [d['columns'], *d['rows'][offset:offset + 8]]
                require([[cell.text for cell in r.cells] for r in shape.table.rows] ==
                        [[display(v) for v in r] for r in expected], 'pptx_detail')
                offset += len(expected) - 1
    require(offset == len(d['rows']) and charts == int(bool(spec)), 'pptx_content')


def pdf(d, out):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, TableStyle
    pdfmetrics.registerFont(TTFont('NotoSC', '/usr/local/share/fonts/teruisi/NotoSansSC.ttf'))
    page = landscape(A4) if len(d['columns']) > 5 else A4
    doc = SimpleDocTemplate(out, pagesize=page, leftMargin=34, rightMargin=34, topMargin=48, bottomMargin=44)

    def paragraph(value, size=10, color=INK, spacing=8):
        style = ParagraphStyle('report', fontName='NotoSC', fontSize=size, leading=1.45 * size, wordWrap='CJK',
                               textColor=colors.HexColor('#' + color), spaceAfter=spacing)
        return Paragraph(escape(display(value)), style)

    table = LongTable([[paragraph(v, 9, 'FFFFFF' if i == 0 else INK, 0) for v in row]
                       for i, row in enumerate([d['columns'], *d['rows']])],
                      repeatRows=1, colWidths=[(doc.width - 12) / len(d['columns'])] * len(d['columns']))
    table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#' + TEAL)),
                               ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#' + MINT)]),
                               ('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]))
    flow = [paragraph(d['title'], 20, TEAL), paragraph(d['summary'], 12), paragraph(source(d), 9)]
    for section in d.get('sections', []):
        heading = paragraph(section['heading'], 14, TEAL)
        heading.keepWithNext = True
        flow.append(heading)
        flow.extend(paragraph(content) for content in section['paragraphs'])
    flow.append(table)
    flow += [paragraph(t, 10) for t in d['notes']]

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont('NotoSC', 9)
        canvas.drawRightString(page[0] - 34, 22, f'第 {document.page} 页')
        canvas.restoreState()
    doc.build(flow, onFirstPage=footer, onLaterPages=footer)
    require(out.getvalue().rstrip().endswith(b'%%EOF'), 'pdf_incomplete')


_SVG_PALETTE = ('#12655d', '#2b8a78', '#e08e45', '#3b6ea5', '#c95b48', '#6c5fa7', '#7c9a3d', '#8d6e63')
_SAFE_IMG_RE = re.compile(r'^(?:https://|data:image/(?:png|jpeg|webp|svg\+xml);base64,|/api/)', re.I)
_SAFE_LINK_RE = re.compile(r'^https://', re.I)


def _fmt_num(v):
    if isinstance(v, int) or abs(v - round(v)) < 1e-6:
        return f'{int(round(v)):,}'
    return f'{v:,.1f}' if abs(v) >= 100 else f'{v:,.2f}'


def svg(d):
    spec = d.get('chart')
    if not spec:
        return ''
    kind = spec['kind']
    rows = d['rows']
    cols = d['columns']
    title = str(spec.get('title') or '').strip()

    if kind in ('bar', 'line'):
        values = [r[spec['y']] for r in rows]
        low, high = min(0, *values), max(0, *values)
        def y(v):
            return 172 - 144 * (v - low) / (high - low or 1)
        step = 640 / len(values)
        points = [(60 + (i + .5) * step, y(v)) for i, v in enumerate(values)]
        content = [f'<line stroke="#78948b" x1="60" x2="700" y1="{y(0)}" y2="{y(0)}"/>']
        if kind == 'line':
            path = ' '.join(f'{a},{b}' for a, b in points)
            content.append(f'<polyline fill="none" stroke="#12655d" stroke-width="2" points="{path}"/>')
        for i, (a, b) in enumerate(points):
            label = escape(display(rows[i][spec['x']]))
            if kind == 'line':
                shape = f'<circle cx="{a}" cy="{b}" r="3"/>'
            else:
                shape = f'<rect x="{a - step * .28}" y="{min(y(0), b)}" width="{step * .56}" height="{abs(y(0) - b)}"/>'
            content.append(f'<g><title>{label}　{values[i]}</title>{shape}</g>')
            if i % math.ceil(len(points) / 6) == 0:
                content.append(f'<text x="{a}" y="195" text-anchor="middle" font-size="11">{escape(display(rows[i][spec["x"]])[:7])}</text>')
        label = escape(title or cols[spec['y']])
        return f'<h2>{label} · 全部明细</h2><svg viewBox="0 0 760 212" role="img" aria-label="{label}" fill="#12655d">{"".join(content)}</svg>'

    if kind == 'horizontal_bar':
        shown = rows[:20]
        vals = [float(r[spec['y']]) for r in shown]
        max_v = max(1e-9, *(abs(v) for v in vals))
        h = 24 + len(shown) * 28 + 16
        parts = []
        for i, r in enumerate(shown):
            y0 = 18 + i * 28
            bw = max(2.0, 420.0 * abs(vals[i]) / max_v)
            parts.append(
                f'<text x="196" y="{y0 + 16}" text-anchor="end" font-size="11.5" fill="#203936">{escape(display(r[spec["x"]])[:16])}</text>'
                f'<rect x="206" y="{y0 + 3}" width="{bw:.1f}" height="18" rx="3" fill="{_SVG_PALETTE[0] if vals[i] >= 0 else _SVG_PALETTE[4]}"><title>{escape(display(r[spec["x"]]))}：{_fmt_num(vals[i])}</title></rect>'
                f'<text x="{214 + bw:.1f}" y="{y0 + 16}" font-size="11" fill="#35524b">{escape(_fmt_num(vals[i]))}</text>'
            )
        label = escape(title or f'{cols[spec["y"]]} 排行')
        return f'<h2>{label}</h2><svg viewBox="0 0 760 {h}" role="img" aria-label="{label}">{"".join(parts)}</svg>'

    if kind == 'stacked_bar':
        series = spec['series']
        max_tot = max(1e-9, *(sum(max(0.0, float(r[c])) for c in series) for r in rows))
        step = 640.0 / len(rows)
        bw = min(46.0, step * 0.58)
        parts = ['<line stroke="#647f77" x1="68" x2="708" y1="184" y2="184"/>']
        for si, c in enumerate(series):
            lx = 72 + si * 124
            parts.append(f'<rect x="{lx}" y="8" width="10" height="10" rx="2" fill="{_SVG_PALETTE[si % len(_SVG_PALETTE)]}"/><text x="{lx + 15}" y="17" font-size="11" fill="#203936">{escape(cols[c][:10])}</text>')
        for i, r in enumerate(rows):
            cx = 68.0 + (i + 0.5) * step
            acc = 0.0
            for si, c in enumerate(series):
                v = max(0.0, float(r[c]))
                bh = 144.0 * v / max_tot
                y_top = 184.0 - acc - bh
                acc += bh
                parts.append(f'<rect x="{cx - bw / 2:.1f}" y="{y_top:.1f}" width="{bw:.1f}" height="{max(0.5, bh):.1f}" fill="{_SVG_PALETTE[si % len(_SVG_PALETTE)]}"><title>{escape(display(r[spec["x"]]))} · {escape(cols[c])}：{_fmt_num(v)}</title></rect>')
            if i % max(1, math.ceil(len(rows) / 7)) == 0:
                parts.append(f'<text x="{cx:.1f}" y="206" text-anchor="middle" font-size="10.5" fill="#35524b">{escape(display(r[spec["x"]])[:9])}</text>')
        label = escape(title or '结构堆叠对比')
        return f'<h2>{label}</h2><svg viewBox="0 0 760 224" role="img" aria-label="{label}">{"".join(parts)}</svg>'

    if kind == 'dual_axis':
        v1 = [float(r[spec['y']]) for r in rows]
        v2 = [float(r[spec['y2']]) for r in rows]
        lo1, hi1 = min(0.0, *v1), max(0.0, *v1)
        lo2, hi2 = min(0.0, *v2), max(0.0, *v2)
        y1 = lambda v: 184.0 - 138.0 * (v - lo1) / ((hi1 - lo1) or 1.0)
        y2 = lambda v: 184.0 - 138.0 * (v - lo2) / ((hi2 - lo2) or 1.0)
        step = 612.0 / len(rows)
        bw = min(40.0, step * 0.5)
        parts = [
            f'<rect x="72" y="8" width="10" height="10" rx="2" fill="{_SVG_PALETTE[0]}"/><text x="87" y="17" font-size="11" fill="#203936">{escape(cols[spec["y"]])}（左轴）</text>',
            f'<line x1="270" y1="13" x2="288" y2="13" stroke="{_SVG_PALETTE[2]}" stroke-width="2.5"/><text x="294" y="17" font-size="11" fill="#203936">{escape(cols[spec["y2"]])}（右轴）</text>',
            '<line stroke="#647f77" x1="72" x2="684" y1="184" y2="184"/>',
        ]
        lpts = []
        for i, r in enumerate(rows):
            cx = 72.0 + (i + 0.5) * step
            b1, z1 = y1(v1[i]), y1(0.0)
            parts.append(f'<rect x="{cx - bw / 2:.1f}" y="{min(z1, b1):.1f}" width="{bw:.1f}" height="{max(1.0, abs(z1 - b1)):.1f}" rx="3" fill="{_SVG_PALETTE[0]}" fill-opacity="0.78"><title>{escape(display(r[spec["x"]]))}：{_fmt_num(v1[i])}</title></rect>')
            lpts.append((cx, y2(v2[i])))
            if i % max(1, math.ceil(len(rows) / 7)) == 0:
                parts.append(f'<text x="{cx:.1f}" y="206" text-anchor="middle" font-size="10.5" fill="#35524b">{escape(display(r[spec["x"]])[:9])}</text>')
        parts.append(f'<polyline fill="none" stroke="{_SVG_PALETTE[2]}" stroke-width="2.4" points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in lpts)}"/>')
        for i, (cx, cy) in enumerate(lpts):
            parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.5" fill="{_SVG_PALETTE[2]}"><title>{escape(display(rows[i][spec["x"]]))}：{_fmt_num(v2[i])}</title></circle>')
        label = escape(title or f'{cols[spec["y"]]} vs {cols[spec["y2"]]}')
        return f'<h2>{label}</h2><svg viewBox="0 0 760 224" role="img" aria-label="{label}">{"".join(parts)}</svg>'

    if kind == 'quadrant_scatter':
        xs = [float(r[spec['x']]) for r in rows]
        ys = [float(r[spec['y']]) for r in rows]
        xmin, xmax, ymin, ymax = min(xs), max(xs), min(ys), max(ys)
        xmid = float(spec['xMid']) if number(spec.get('xMid')) else sum(xs) / len(xs)
        ymid = float(spec['yMid']) if number(spec.get('yMid')) else sum(ys) / len(ys)
        sx = lambda v: 78.0 + 610.0 * (v - xmin) / ((xmax - xmin) or 1.0)
        sy = lambda v: 236.0 - 188.0 * (v - ymin) / ((ymax - ymin) or 1.0)
        mx, my = sx(xmid), sy(ymid)
        parts = [
            '<rect x="78" y="48" width="610" height="188" fill="#f8fbf9" stroke="#d5e2da"/>',
            f'<line x1="{mx:.1f}" x2="{mx:.1f}" y1="48" y2="236" stroke="#78948b" stroke-dasharray="4 3"/>',
            f'<line x1="78" x2="688" y1="{my:.1f}" y2="{my:.1f}" stroke="#78948b" stroke-dasharray="4 3"/>',
        ]
        lbl_col = spec.get('label')
        for i, r in enumerate(rows[:60]):
            cx, cy = sx(xs[i]), sy(ys[i])
            c = _SVG_PALETTE[0] if (xs[i] >= xmid and ys[i] >= ymid) else _SVG_PALETTE[3] if ys[i] >= ymid else _SVG_PALETTE[2] if xs[i] >= xmid else _SVG_PALETTE[4]
            nm = display(r[lbl_col])[:10] if type(lbl_col) is int and 0 <= lbl_col < len(cols) else f'#{i + 1}'
            parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="5.5" fill="{c}" fill-opacity="0.75"><title>{escape(nm)}：{_fmt_num(xs[i])}, {_fmt_num(ys[i])}</title></circle>')
        label = escape(title or f'{cols[spec["x"]]} × {cols[spec["y"]]} 四象限')
        return f'<h2>{label}</h2><svg viewBox="0 0 760 264" role="img" aria-label="{label}">{"".join(parts)}</svg>'

    if kind == 'price_heatmap':
        xcats = list(dict.fromkeys(display(r[spec['x']])[:12] for r in rows))[:10]
        ycats = list(dict.fromkeys(display(r[spec['y']])[:14] for r in rows))[:12]
        grid = {}
        for r in rows:
            k = (display(r[spec['y']])[:14], display(r[spec['x']])[:12])
            grid[k] = grid.get(k, 0.0) + float(r[spec['value']])
        vals = list(grid.values())
        vmin, vmax = min(vals, default=0.0), max(vals, default=1.0)
        cw, ch = (740.0 - 148.0) / max(1, len(xcats)), 28.0
        h = int(34 + len(ycats) * ch + 16)
        parts = [f'<text x="{148 + (xi + .5) * cw:.1f}" y="22" text-anchor="middle" font-size="11" fill="#203936">{escape(xl)}</text>' for xi, xl in enumerate(xcats)]
        for yi, yl in enumerate(ycats):
            y0 = 34 + yi * ch
            parts.append(f'<text x="140" y="{y0 + 18:.1f}" text-anchor="end" font-size="11" fill="#203936">{escape(yl)}</text>')
            for xi, xl in enumerate(xcats):
                x0 = 148 + xi * cw
                v = grid.get((yl, xl))
                if v is None:
                    parts.append(f'<rect x="{x0 + 1:.1f}" y="{y0 + 1:.1f}" width="{cw - 2:.1f}" height="{ch - 2:.1f}" rx="3" fill="#f3f6f4"/>')
                else:
                    ratio = (v - vmin) / ((vmax - vmin) or 1.0)
                    parts.append(
                        f'<rect x="{x0 + 1:.1f}" y="{y0 + 1:.1f}" width="{cw - 2:.1f}" height="{ch - 2:.1f}" rx="3" fill="#12655d" fill-opacity="{0.14 + 0.78 * ratio:.2f}"><title>{escape(yl)} · {escape(xl)}：{_fmt_num(v)}</title></rect>'
                        f'<text x="{x0 + cw / 2:.1f}" y="{y0 + 18:.1f}" text-anchor="middle" font-size="10.5" fill="{"#fff" if ratio >= 0.55 else "#172820"}">{escape(_fmt_num(v))}</text>'
                    )
        label = escape(title or f'{cols[spec["y"]]} × {cols[spec["x"]]} 热力图')
        return f'<h2>{label}</h2><svg viewBox="0 0 760 {h}" role="img" aria-label="{label}">{"".join(parts)}</svg>'

    if kind == 'pie_donut':
        pairs = sorted([(display(r[spec['x']]), max(0.0, float(r[spec['y']]))) for r in rows if float(r[spec['y']]) > 0], key=lambda item: item[1], reverse=True)
        if len(pairs) > 7:
            pairs = pairs[:7] + [('其他', sum(v for _, v in pairs[7:]))]
        tot = sum(v for _, v in pairs) or 1.0
        cx, cy, ro, ri, ang = 175.0, 120.0, 86.0, 48.0, -math.pi / 2
        parts = []
        for i, (nm, v) in enumerate(pairs):
            frac = v / tot
            sw = frac * 2 * math.pi
            ea = ang + sw
            color = _SVG_PALETTE[i % len(_SVG_PALETTE)]
            if frac >= 0.9999:
                parts.append(f'<circle cx="{cx}" cy="{cy}" r="{ro}" fill="{color}"/><circle cx="{cx}" cy="{cy}" r="{ri}" fill="#fff"/>')
            else:
                lg = 1 if sw > math.pi else 0
                d_path = f'M {cx + ro * math.cos(ang):.1f} {cy + ro * math.sin(ang):.1f} A {ro} {ro} 0 {lg} 1 {cx + ro * math.cos(ea):.1f} {cy + ro * math.sin(ea):.1f} L {cx + ri * math.cos(ea):.1f} {cy + ri * math.sin(ea):.1f} A {ri} {ri} 0 {lg} 0 {cx + ri * math.cos(ang):.1f} {cy + ri * math.sin(ang):.1f} Z'
                parts.append(f'<path d="{d_path}" fill="{color}" stroke="#fff" stroke-width="1.2"><title>{escape(nm)}：{_fmt_num(v)}（{frac * 100:.1f}%）</title></path>')
            ly = 42 + i * 24
            parts.append(f'<rect x="315" y="{ly - 9}" width="11" height="11" rx="2" fill="{color}"/><text x="334" y="{ly}" font-size="12" fill="#203936">{escape(nm[:16])}</text><text x="690" y="{ly}" text-anchor="end" font-size="11.5" fill="#405e57">{escape(_fmt_num(v))}（{frac * 100:.1f}%）</text>')
            ang = ea
        label = escape(title or f'{cols[spec["y"]]} 占比结构')
        return f'<h2>{label}</h2><svg viewBox="0 0 740 240" role="img" aria-label="{label}">{"".join(parts)}</svg>'

    return ''


def _audit_html_static(page_html):
    """Lightweight built-in HTML visual self-check (empty SVG, NaN coords, bad img, placeholders)."""
    issues = []
    if re.search(r'<svg\b[^>]*>\s*</svg>', page_html):
        issues.append('empty_svg_chart')
    if re.search(r'(?:x|y|width|height|cx|cy|points|d)="[^"]*\b(?:NaN|Infinity)\b', page_html):
        issues.append('svg_invalid_coords')
    for m in re.finditer(r'<img\b([^>]*)>', page_html, re.I):
        attrs = m.group(1)
        src_m = re.search(r'src="([^"]*)"', attrs, re.I)
        if not src_m or not _SAFE_IMG_RE.match(src_m.group(1)):
            issues.append('unsafe_or_empty_img')
    body_text = re.sub(r'<(?:script|style)\b[^>]*>.*?</(?:script|style)>', '', page_html, flags=re.S | re.I)
    body_text = re.sub(r'<[^>]+>', ' ', body_text)
    if re.search(r'\b(?:undefined|NaN)\b|\[object Object\]', body_text):
        issues.append('raw_placeholder_leak')
    if re.search(r'```(?:analysis|clarify)\b', body_text, re.I):
        issues.append('raw_analysis_json_leak')
    return {'passed': not issues, 'issues': sorted(set(issues))}


def html(d, out):
    title = escape(d['title'])
    img_col = d.get('imageColumn')
    link_col = d.get('linkColumn')
    order = [img_col] + [j for j in range(len(d['columns'])) if j != img_col] if img_col is not None else list(range(len(d['columns'])))
    def render_cell(j, v):
        val_str = '' if v is None else str(v).strip()
        if j == img_col and val_str and _SAFE_IMG_RE.match(val_str):
            return f'<td class="sku-img"><img src="{escape(val_str)}" alt="商品图" loading="lazy"/></td>'
        if j == link_col and val_str and _SAFE_LINK_RE.match(val_str):
            return f'<td><a href="{escape(val_str)}" target="_blank" rel="noopener noreferrer">商品链接</a></td>'
        if number(v):
            return '<td class="num">' + escape(_fmt_num(v)) + '</td>'
        return '<td>' + escape(display(v)) + '</td>'
    rows = ''.join('<tr>' + ''.join(render_cell(j, row[j]) for j in order) + '</tr>' for row in d['rows'])
    head = ''.join('<th>' + escape(d['columns'][j]) + '</th>' for j in order)
    notes = ''.join('<p>' + escape(v) + '</p>' for v in d['notes'])
    # Raw strings enter the HTML as escaped text, never executable JS.
    export = json.dumps(csv_rows(d), ensure_ascii=True).replace('<', '\\u003c')
    model = json.dumps(d, ensure_ascii=True, sort_keys=True).replace('<', '\\u003c')
    page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; base-uri 'none'; form-action 'none'; img-src 'self' data: https:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<style>body{max-width:1040px;margin:auto;padding:24px;color:#203936;font:16px/1.65 "Noto Sans SC",sans-serif;overflow-wrap:anywhere}
h1,h2{color:#12655d}h2{font-size:18px}small{color:#405e57}svg{max-width:760px;display:block;margin:auto}section{overflow:auto;max-height:70vh}
table{border-collapse:collapse;width:100%}td,th{padding:9px 15px;text-align:left;border-bottom:1px solid #dfebe7;white-space:pre-wrap;min-width:96px;vertical-align:middle}
th{background:#12655d;color:white;position:sticky;top:0}tr:nth-child(even){background:#f2f8f6}
td.num{text-align:right;font-variant-numeric:tabular-nums}td.sku-img{min-width:68px;width:68px;text-align:center;padding:5px}
td.sku-img img{width:56px;height:56px;object-fit:contain;background:#fff;border:1px solid #dfebe7;border-radius:6px;display:block;margin:auto}
button,input{font:inherit;max-width:100%;box-sizing:border-box;padding:6px 14px;margin:12px 6px 12px 0;background:#e5f2ef;border:none;border-radius:7px}
@media print{section{overflow:visible;max-height:none}input,button{display:none}}</style>"""
    page += f"""<script type="application/json" id="codex-report-v1">{model}</script><title>{title}</title><h1>{title}</h1><p>{escape(d['summary'])}</p><small>{escape(source(d))}</small>
{svg(d)}<h2>数据明细</h2><input id="query" aria-label="筛选明细" placeholder="按关键词筛选明细"><button id="save">导出筛选结果</button>
<output id="count">{len(d['rows'])} 条</output><section><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></section>{notes}
<script>const cells={export};
"""
    page += r"""
const lines = [...document.querySelectorAll('tbody tr')];
document.getElementById('query').oninput = e => {
  const s = e.target.value.trim().toLocaleLowerCase();
  for (const row of lines) row.hidden = !row.textContent.toLocaleLowerCase().includes(s);
  document.getElementById('count').textContent = lines.filter(r=>!r.hidden).length+' 条';
};
document.getElementById('save').onclick = () => {
  const data = cells.filter((r,i)=>!i || !lines[i-1].hidden);
  const body = data.map(r=>r.map(v=>'"'+String(v??'').replaceAll('"','""')+'"').join(',')).join('\r\n');
  const a=document.createElement('a');
  a.href=URL.createObjectURL(new Blob(['\uFEFF',body],{type:'text/csv;charset=utf-8'}));
  a.download='明细.csv';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),5000);
};
</script></html>"""
    d['_htmlVisualReview'] = _audit_html_static(page)
    require(d['_htmlVisualReview']['passed'], 'html_visual_check_failed')
    out.write(page.encode('utf-8'))


GENERATORS = {'csv': csv_report, 'xlsx': xlsx, 'docx': docx, 'pptx': pptx, 'pdf': pdf, 'html': html}


def delivery_summary(d, fmt):
    # Expose scope without printing source values or claiming a visual review.
    omitted = []
    if d.get('chart') and fmt not in ('xlsx', 'pptx', 'html'):
        omitted.append('chart')
    if d['sumColumns'] and fmt != 'xlsx':
        omitted.append('sumColumns')
    if fmt == 'csv':
        omitted.extend(('title', 'summary', 'source', 'scope', 'asOf', 'notes'))
    checked = {'xlsx': '概览、明细' + ('、分组汇总' if d.get('summaryTable') else '') +
                       ('、合计及首页引用' if d['sumColumns'] else '') +
                       ('、行公式及缓存' if d.get('rowFormulas') else ''),
               'pptx': '页数、文本、表格' + ('及图表数值' if d.get('chart') else ''), 'docx': '段落及明细表',
               'csv': '导出表头和数据行', 'pdf': '文件结束标记',
               'html': '生成模板、静态内联SVG、图片安全与占位符看版自检'}
    html_review = d.get('_htmlVisualReview') if fmt == 'html' else None
    return {'format': fmt, 'rows': len(d['rows']), 'columns': len(d['columns']),
            'sections': len(d.get('sections', [])), 'checked': checked[fmt], 'omitted': omitted,
            'visualReview': ('passed' if html_review and html_review['passed'] else f"issues:{','.join(html_review['issues'])}") if html_review is not None else 'required',
            'limitations': 'HTML 已完成静态结构/SVG/坏图/占位符自检；未实机核验不同分辨率字体换行或 WPS 版式。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('recipe', type=Path)
    parser.add_argument('output', type=Path, help=', '.join(GENERATORS))
    args = parser.parse_args()
    fmt = args.output.suffix.lower()[1:]
    require(fmt in GENERATORS, 'unsupported_format')
    with args.recipe.open('rb') as handle:
        raw = handle.read(MAX_INPUT + 1)
    require(len(raw) <= MAX_INPUT, 'recipe_size')
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), 'duplicate_field')
        return result

    d = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique)
    validate(d, fmt)
    out = io.BytesIO()
    GENERATORS[fmt](d, out)
    require(0 < len(out.getvalue()) <= MAX_INPUT, 'output_size')
    if fmt in ('docx', 'xlsx', 'pptx'):
        with zipfile.ZipFile(out) as archive:
            require(archive.testzip() is None, 'office_zip')
    with args.output.open('xb') as handle:
        handle.write(out.getvalue())
    print(json.dumps(delivery_summary(d, fmt), ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        code = str(exc)
        sys.exit(code if re.fullmatch('[a-z_]{1,64}', code) else 'report_generation_failed')
