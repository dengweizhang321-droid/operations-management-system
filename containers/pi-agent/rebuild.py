"""Reproducible report generation with an explicit, user-visible data snapshot.

python3 -I /opt/pi/rebuild.py create data.json out.xlsx
python3 -I /opt/pi/rebuild.py revise source.xlsx source.xlsx.recipe.json changes.json out.xlsx

Formats: xlsx, pptx, docx, html, csv. The output and its .recipe.json must
travel together. The latter contains all source values, including hidden
or filtered rows. Only deliver it if those data are approved for sharing.

Use office.py --help for the source schema. A change file contains only
the requested fields. Example changes (indices start at zero):
To link an older XLSX, add rowFormulas matching all original results.
For XLSX rowFormulas edit only the source columns. Derived cells recalculate.
Numeric edits require a freshly verified summary for reports.
{"title":"新的标题","summary":"已核对更改后的金额为 120 元。","cells":[{"row":0,"column":1,"value":120}]}
{"chartKind":"line"}
{"sectionEdits":[{"section":0,"paragraph":1,"text":"新段落。"}]}
Use section and paragraph indices for DOCX, never page numbers. A changed
slide count, added chapter or arbitrary Office original needs a new report.
{"summaryTable":{"groupColumn":0,"sumColumns":[1]}}

Regeneration checks fixed generator identity, original SHA, allowed changes,
formulas and package parts. No source file is executed or imported. Visual
layout and WPS round-trip still require independent review.
"""
import argparse
from copy import deepcopy
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import zipfile

# -I deliberately excludes cwd and PYTHONPATH. This path is the immutable
# image directory of this script, never a path selected by recipe metadata.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import office

# Retain preceding generations only when a full deterministic rebuild
# below also reproduces the supplied original byte for byte.
# LEGACY_PRIOR_GENERATORS predated the live-formula/WPS-bookmark template
# upgrade and must regenerate with legacy=True; COMPATIBLE_PRIOR_GENERATORS
# already use the current template layout and regenerate with legacy=False.
LEGACY_PRIOR_GENERATORS = (
    'fe662d1d503b840db299452d314e4636b3140a9a199bdc6836180db54942b384',
    'c8950278d48b8ccfc6cb9cd42193d252b16ed46f031e4b63523e3e00c26f4bfd',
    '2ca0e4c88d246fb7edc0c928dd44d410340226aecb939bb6adae723376e1037b',
)
COMPATIBLE_PRIOR_GENERATORS = (
    '86030ed2515c466dddcb4f969cd6d309277c7c68c8c12f20add2b2ab47db8e88',
)
PRIOR_GENERATORS = (*LEGACY_PRIOR_GENERATORS, *COMPATIBLE_PRIOR_GENERATORS)
TYPES = ('docx', 'xlsx', 'pptx', 'html', 'csv')
DESCRIPTORS = {'title', 'summary', 'scope', 'source', 'asOf', 'notes'}
PATCH_KEYS = DESCRIPTORS | {'summaryTable', 'cells', 'chartKind', 'sectionEdits', 'rowFormulas'}
require = office.require


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def generator():
    return digest(Path(office.__file__).read_bytes() + Path(__file__).read_bytes())


def read(path, limit=office.MAX_INPUT):
    with path.open('rb') as f:
        raw = f.read(limit + 1)
    require(0 < len(raw) <= limit, 'invalid_size')
    return raw


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'duplicate_key')
    return result


def decode(raw):
    return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique, parse_constant=lambda _: require(False, 'invalid_number'))


def normalize(data):
    """Normalize timestamps only on newly produced, local OOXML bytes."""
    result = io.BytesIO()
    hashes = {}
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(result, 'w') as dst:
        for name in sorted(src.namelist()):
            raw = src.read(name)
            if name == 'docProps/core.xml':
                raw = re.sub(rb'(<dcterms:(?:created|modified)\b[^>]*>)[^<]+', rb'\g<1>2000-01-01T00:00:00Z', raw)
            elif name.startswith('ppt/embeddings/') and name.endswith('.xlsx'):
                raw, _ = normalize(raw)
            hashes[name] = digest(raw)
            info = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            dst.writestr(info, raw, compress_type=zipfile.ZIP_DEFLATED)
    return result.getvalue(), hashes


def generate(d, fmt, *, legacy=False):
    office.validate(d, fmt)
    output = io.BytesIO()
    if legacy and fmt in ('xlsx', 'docx'):
        require('rowFormulas' not in d, 'invalid_legacy_formula')
        office.GENERATORS[fmt](d, output, legacy=True)
    else:
        office.GENERATORS[fmt](d, output)
    raw = output.getvalue()
    require(0 < len(raw) <= office.MAX_INPUT, 'output_limit')
    if fmt in ('docx', 'pptx', 'xlsx'):
        return normalize(raw)
    return raw, {fmt: digest(raw)}


def edit(old, change, fmt):
    require(isinstance(change, dict) and change and set(change) <= PATCH_KEYS, 'unknown_change')
    d = deepcopy(old)
    differences = []
    for key in sorted(DESCRIPTORS.intersection(change)):
        require(fmt != 'csv', 'csv_has_no_description')
        d[key] = change[key]
    if 'sectionEdits' in change:
        edits = change['sectionEdits']
        require(fmt == 'docx' and old.get('sections') and isinstance(edits, list)
                and 1 <= len(edits) <= 100, 'invalid_section_edits')
        seen = set()
        for item in edits:
            require(isinstance(item, dict) and set(item) == {'section', 'paragraph', 'text'}, 'invalid_section_edit')
            i, j = item['section'], item['paragraph']
            require(type(i) is int and 0 <= i < len(d['sections']) and type(j) is int
                    and 0 <= j < len(d['sections'][i]['paragraphs']) and (i, j) not in seen,
                    'invalid_section_location')
            seen.add((i, j))
            d['sections'][i]['paragraphs'][j] = item['text']
    if 'chartKind' in change:
        require(fmt in ('xlsx', 'pptx', 'html') and old.get('chart'), 'chart_required')
        d['chart']['kind'] = change['chartKind']
    if 'summaryTable' in change:
        require(fmt == 'xlsx', 'xlsx_required')
        d['summaryTable'] = change['summaryTable']
    if 'rowFormulas' in change:
        require(fmt == 'xlsx' and 'rowFormulas' not in old, 'only_add_row_formulas')
        d['rowFormulas'] = change['rowFormulas']
        office.validate(d, fmt)
        require(d['rows'] == old['rows'], 'formula_must_match_original')
    if 'cells' in change:
        cells = change['cells']
        require(isinstance(cells, list) and 1 <= len(cells) <= 500, 'invalid_cells')
        seen = set()
        rules = d.get('rowFormulas', [])
        targets = {rule['column'] for rule in rules}
        for cell in cells:
            require(isinstance(cell, dict) and set(cell) == {'row', 'column', 'value'}, 'invalid_cell')
            row, col, value = cell['row'], cell['column'], cell['value']
            require(type(row) is int and 0 <= row < len(old['rows']) and type(col) is int and
                    0 <= col < len(old['columns']) and (row, col) not in seen, 'invalid_location')
            seen.add((row, col))
            require(col not in targets, 'edit_formula_inputs_only')
            prior = d['rows'][row][col]
            d['rows'][row][col] = value
            if encoded(prior) != encoded(value):
                item = {'row': row, 'column': col}
                # Avoid storing old text or entire deleted values in a new snapshot.
                if office.number(prior) and office.number(value):
                    item['delta'] = str(Decimal(str(value)) - Decimal(str(prior)))
                differences.append(item)
        for row in sorted({i for i, _ in seen}):
            for rule in rules:
                j = rule['column']
                prior = old['rows'][row][j]
                value = office.calculate(d['rows'][row], rule)
                d['rows'][row][j] = value
                if prior != value:
                    differences.append({'row': row, 'column': j, 'derived': True,
                                        'delta': str(Decimal(str(value)) - Decimal(str(prior)))})
    # A prose conclusion cannot be recalculated like a formula. Require the
    # caller to explicitly supply the reviewed summary, even if still correct.
    if fmt != 'csv' and any(office.number(old['rows'][item['row']][item['column']]) or
                            office.number(d['rows'][item['row']][item['column']]) for item in differences):
        require('summary' in change, 'review_summary_after_numeric_change')
    require(encoded(old) != encoded(d), 'unchanged')
    return d, differences


def check_parts(fmt, before, after, patch):
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    require(changed, 'unchanged_output')
    allowed = set()
    if fmt == 'xlsx':
        if DESCRIPTORS.intersection(patch):
            allowed.add('xl/worksheets/sheet1.xml')
        if 'notes' in patch or 'summaryTable' in patch:
            allowed.add('xl/drawings/drawing1.xml')
        if 'rowFormulas' in patch:
            allowed.add('xl/worksheets/sheet2.xml')
        if 'cells' in patch:
            allowed.update(('xl/worksheets/sheet2.xml', 'xl/worksheets/sheet3.xml', 'xl/charts/chart1.xml'))
        if 'chartKind' in patch:
            allowed.add('xl/charts/chart1.xml')
        if 'summaryTable' in patch:
            allowed.update(('xl/worksheets/sheet1.xml', 'xl/worksheets/sheet3.xml', 'xl/workbook.xml', 'xl/_rels/workbook.xml.rels',
                            'docProps/app.xml', '[Content_Types].xml'))
    elif fmt == 'docx':
        allowed.add('word/document.xml')
        if 'title' in patch:
            allowed.add('word/header1.xml')
    elif fmt == 'pptx':
        # Changes to notes can add/remove slides. A different slide set
        # cannot be verified by the existing per-slide whitelist.
        require(set(before) == set(after), 'pptx_slide_structure_changed_create_new')
        if {'title', 'summary'}.intersection(patch):
            allowed.add('ppt/slides/slide1.xml')
        if {'scope', 'asOf', 'source', 'notes', 'cells'}.intersection(patch):
            allowed.update(p for p in changed if re.fullmatch('ppt/slides/slide[0-9]+[.]xml', p) and p != 'ppt/slides/slide1.xml')
        if 'chartKind' in patch or 'cells' in patch:
            allowed.add('ppt/charts/chart1.xml')
        if 'cells' in patch:
            allowed.add('ppt/embeddings/Microsoft_Excel_Sheet1.xlsx')
    else:
        allowed.add(fmt)
    require(set(changed) <= allowed, 'unrequested_document_change')
    return changed


def metrics(d, fmt):
    info = {}
    if fmt == 'xlsx':
        from xlsxwriter.utility import xl_col_to_name
        n = len(d['rows'])
        for j in d['sumColumns']:
            letter = xl_col_to_name(j)
            value = sum(Decimal(str(row[j])) for row in d['rows'])
            info[f'{letter}{n + 2}'] = {'formula': f'=SUM({letter}2:{letter}{n + 1})', 'expected': str(value)}
    return info


def build(args):
    fmt = args.output.suffix.lower()[1:]
    sidecar = args.output.with_name(args.output.name + '.recipe.json')
    require(fmt in TYPES and not args.output.exists() and not sidecar.exists(), 'choose_fresh_supported_output')
    require(len(sidecar.name) <= 160 and len(sidecar.name.encode()) <= 255 and
            not re.search(r'[\\:<>"|?*\x00-\x1f]', sidecar.name) and not sidecar.name.startswith(' '),
            'invalid_output_name')
    snapshot = decode(read(args.recipe))
    version = 1
    changes = {}
    if args.command == 'create':
        d = snapshot
        raw, _ = generate(d, fmt)
    else:
        original = digest(read(args.original))
        require(args.original.suffix.lower() == '.' + fmt and snapshot['format'] == fmt and
                snapshot['schema'] == 'codex-report-v1' and snapshot['generatorSha256'] in (generator(), *PRIOR_GENERATORS) and
                snapshot['sha256'] == original, 'original_or_generator_changed')
        old = snapshot['data']
        require(snapshot['dataSha256'] == digest(encoded(old)), 'snapshot_changed')
        require(type(snapshot['version']) is int and 1 <= snapshot['version'] <= 1000000, 'invalid_version')
        version = snapshot['version'] + 1
        # Strip runtime-only underscore keys (e.g. _htmlVisualReview persisted by
        # origin/main HTML recipes) AFTER authenticating dataSha256, then validate
        # and reproduce the original bytes against a clean copy.
        clean_old = {k: v for k, v in old.items() if not str(k).startswith('_')}
        # Do not parse a supplied Office file. Regenerate the old version
        # from passive data and compare *all bytes* before applying edits.
        legacy = snapshot['generatorSha256'] in LEGACY_PRIOR_GENERATORS
        baseline_data = deepcopy(clean_old)
        baseline, before = generate(baseline_data, fmt, legacy=legacy)
        require(digest(baseline) == original, 'original_not_reproducible')
        require(snapshot.get('formulas') == metrics(baseline_data, fmt), 'snapshot_formulas_changed')
        # First authenticate the old bytes. Compare edits separately against
        # the current rendition, disclosing template changes in the new recipe.
        migrated = []
        if legacy and fmt in ('xlsx', 'docx'):
            _, current = generate(deepcopy(clean_old), fmt)
            migrated = sorted(k for k in set(current) | set(before) if before.get(k) != current.get(k))
            before = current
        patch = decode(read(args.changes, 1024 * 1024))
        d, differences = edit(clean_old, patch, fmt)
        raw, after = generate(d, fmt)
        changes = {'parentSha256': original, 'fields': sorted(patch), 'cells': differences,
                   'parts': check_parts(fmt, before, after, patch)}
        if migrated:
            changes['templateUpgrade'] = migrated
        if 'sectionEdits' in patch:
            changes['paragraphs'] = [[item['section'], item['paragraph']] for item in patch['sectionEdits']]
    clean_d = {k: v for k, v in d.items() if not k.startswith('_')}
    manifest = {'schema': 'codex-report-v1', 'format': fmt, 'version': version,
                'generatorSha256': generator(), 'sha256': digest(raw), 'data': clean_d,
                'dataSha256': digest(encoded(clean_d)), 'formulas': metrics(clean_d, fmt), 'changes': changes,
                'visualReview': 'required'}
    payload = encoded(manifest)
    require(len(payload) <= 10 * 1024 * 1024 and len(raw) <= office.MAX_INPUT, 'output_limit')
    created = []
    try:
        for path, data in ((args.output, raw), (sidecar, payload)):
            with path.open('xb') as out:
                created.append(path)
                out.write(data)
    except OSError:
        # Do not leave a partial report or sensitive partial snapshot on disk.
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
    # No data values in process logs.
    print(json.dumps({'version': version, 'sha256': digest(raw), **office.delivery_summary(d, fmt)},
                     ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('create', 'revise'):
        cmd = commands.add_parser(name)
        if name == 'revise':
            cmd.add_argument('original', type=Path)
        cmd.add_argument('recipe', type=Path)
        if name == 'revise':
            cmd.add_argument('changes', type=Path)
        cmd.add_argument('output', type=Path)
    build(parser.parse_args())


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError) as exc:
        code = str(exc)
        sys.exit(code if re.fullmatch('[a-z_]{1,64}', code) else 'rebuild_failed')
