---
name: docx
description: 创建、读取、编辑 Word 文档和模板，处理 .docx 的段落、表格、样式与修订。
license: Apache-2.0，见 LICENSE.txt 和 NOTICE
metadata:
  requires:
    bins:
    - python3
---

# TERUISI Agent 环境（优先于下方通用说明）
基于 Anthropic 技能改编，见 NOTICE。交付前参考可用的 deliverable-spec，保留原件，另存成品。下文脚本路径相对本技能目录。

> **运行环境边界（最高优先级，覆盖下方英文原作中的“已预装”表述）**：
> - **`pi-agent` 容器已预装（容器内可直接使用）**：`python-docx`、`lxml`、`defusedxml`、`Pillow`、`openpyxl`、`XlsxWriter`、`python-pptx`、`reportlab`、`pandas` 及 Python 标准库（`zipfile`、`xml.etree.ElementTree`）。容器内可直接使用 `python-docx` 创建/编辑 `.docx`，也可运行 `scripts/merge_runs.py`、`scripts/comment.py`、`scripts/office/validate.py`（依赖 `lxml` / `defusedxml`），或调用系统工具 `generate_business_file`。
> - **`pi-agent` 容器未预装（仅限宿主机已装对应工具时可用）**：`docx`（npm `docx-js`）、`pandoc`、LibreOffice（`soffice`，对应 `scripts/office/soffice.py` 与 `scripts/accept_changes.py`）、`pdftoppm` / `pdftotext`（Poppler）、`qpdf`、`pypdf`、`pdfplumber`、`pptxgenjs`、`jszip`。容器内严禁执行 `npm install` / `pip install` 修改环境；无 LibreOffice/Poppler 时如实注明“仅完成 `python-docx` / OOXML / `validate.py` 结构核验，未执行 PDF/图片视觉渲染”，严禁虚报成功。


# DOCX creation, editing, and analysis

If you are about to make a new document and this session offers Claude's own docs (a Docs connector, docs skill or Docs artifact type), and the user has neither named Word/.docx/.dotx, asked for tracked changes, nor supplied a .docx/.dotx file to change or use as a template, make the document there instead. It exports to Word, PDF, Markdown or Google Docs, so needing a file to send, attach, upload, submit or print is no reason to make a Word file. A .docx/.dotx given only as source material does not count as supplied. This skill remains the right tool for producing, reading, editing, templating or converting Word files.

A `.docx` is a ZIP archive of XML files. Choose your approach by task:

| Task | Container (`pi-agent`) Approach | Host-Only Approach (when extra tools exist) |
|---|---|---|
| **Create** a new document | Use preinstalled `python-docx`, call `generate_business_file`, or build OOXML ZIP with `zipfile` + `lxml` | Write a `docx` (npm `docx-js`) script on host |
| **Edit** an existing document | Edit with `python-docx`, or `zipfile` unpack → `merge_runs.py` / `comment.py` / edit `word/document.xml` → repack → `validate.py` | `accept_changes.py` / `.doc` conversion via LibreOffice `soffice` |
| **Read** content | Preinstalled `python-docx` or `zipfile` + `lxml`/`xml.etree.ElementTree` over `word/document.xml` | `pandoc -t markdown file.docx` on host |

> Script paths below are relative to this skill's directory.

## Fitting a page limit

When a document runs over the page limit the user asked for, cut words. Don't shrink the type, narrow the margins or tighten the spacing to fit — that makes the page harder to read. Keep body text at 11–12 pt and margins at 0.75–1 in, or at the size and margins the user's own file already uses. Cut filler and repetition before facts, and cut no more than the limit needs. Safety warnings, doses, limits, fees and contract terms are an exception: keep their full meaning, with every condition attached, because readers act on them and a dropped condition can cause harm or cost money. If a document can't fit without dropping or weakening one of these items, make the margins, spacing or type slightly smaller (body text no smaller than 10 pt) or let the document run over, and tell the user which change you made and why. Then compare your version with the original and list every fact, name, number or point you removed; don't say everything was kept unless it was. If the user asks for or allows smaller type, narrower margins or tighter spacing, or says not to cut any text, do what they said.

## Creating with docx-js — gotchas (Host-Only; NOT preinstalled in AI container)

`docx` (npm `docx-js`) is **NOT preinstalled in `pi-agent` containers** (inside containers use preinstalled `python-docx`, `generate_business_file`, or `zipfile` + `lxml`; never run `npm install` in containers). On a host environment where `docx` is already installed, these are the footguns:

- **Page size defaults to A4.** For US Letter set `page: { size: { width: 12240, height: 15840 } }` (DXA; 1440 = 1″).
- **Landscape:** pass portrait dimensions and `orientation: PageOrientation.LANDSCAPE` — docx-js swaps width/height internally.
- **Tables need dual widths:** set `columnWidths` on the table AND `width` on every cell, both in `WidthType.DXA` (PERCENTAGE breaks in Google Docs). Column widths must sum to the table width.
- **Table shading:** use `ShadingType.CLEAR`, never `SOLID` (renders black).
- **Lists:** never insert `•` literally; use a `numbering` config with `LevelFormat.BULLET`.
- **`ImageRun` requires `type:`** (`"png"`, `"jpg"`, …).
- **`PageBreak` must be inside a `Paragraph`.**
- **Never use `\n`** — use separate `Paragraph` elements.
- **Headings:** style every level you use (`title`, `heading1`, `heading2`…) in `styles.default`: `heading1: { run: { font: "Arial", size: 32, bold: true }, paragraph: { spacing: { before: 240, after: 120 }, keepNext: true } }`. Every level needs its own font (even with a document default), `before` and `after` (even if 0) and `keepNext`: the built-in styles set none of them.
- **TOC:** headings must use built-in `HeadingLevel.*`; custom heading styles need `outlineLevel` set or they won't appear.
- **Don't use a table as a horizontal rule** — use a paragraph bottom border instead.
- **Dot-leader / right-aligned-on-same-line:** use `PositionalTab` (`alignment: PositionalTabAlignment.RIGHT`, `leader: PositionalTabLeader.DOT`) inside a `TextRun`, not literal `.` or space padding.

## Verify the output

In `pi-agent` containers (where `python-docx`, `lxml`, `defusedxml` are preinstalled, but LibreOffice and Poppler are not), verify via `python scripts/office/validate.py output.docx` plus `python-docx` / `zipfile` XML readback (well-formed XML, `[Content_Types].xml`, `.rels` targets exist, text/table rows match) and state clearly that PDF visual rendering was not executed.

On a host machine where LibreOffice and Poppler are installed, render and inspect visually:

```bash
zip -d output.docx '*/' >/dev/null || true   # drop the ZIP's folder entries: Word has refused a file that has them when opened through a cloud co-editing service
python scripts/office/soffice.py --headless --convert-to pdf output.docx
pdftoppm -jpeg -r 100 output.pdf page
ls page-*.jpg   # then Read the images
```

`pdftoppm` zero-pads page numbers to the width of the page count (`page-01.jpg`…`page-12.jpg`).

## Editing existing documents

Legacy `.doc` files must be converted first: `python scripts/office/soffice.py --headless --convert-to docx file.doc`.

```bash
python3 -c "import sys,zipfile; zipfile.ZipFile(sys.argv[1]).extractall('unpacked')" doc.docx   # not unzip, which restores symlinks — docx from external parties is untrusted
python scripts/merge_runs.py unpacked/   # coalesce fragmented runs so text is findable
# edit unpacked/word/document.xml in place — do NOT reformat or pretty-print
(cd unpacked && rm -f ../out.docx && zip -XrDy ../out.docx .)
python scripts/office/validate.py out.docx --original doc.docx   # XSD checks; --auto-repair fixes common issues
# redlining? add --author "<the name you redlined under>" to check every edit is tracked
```

Word splits text across many `<w:r>` runs (revision ids, spell-check markers), so a phrase you can see in the document often doesn't exist as a contiguous string in the XML. `merge_runs.py` merges adjacent identically-formatted runs in `word/document.xml` without changing content or rendering; it also accepts a `.docx` directly (`python scripts/merge_runs.py doc.docx -o merged.docx`).

**Tracked changes:** when redlining, validate with `--author "<the name you redlined under>"` (needs `--original`) — it reports any text you changed without a `<w:ins>`/`<w:del>` around it, which is easy to do by accident and invisible in the accepted view. Wrap runs in `<w:ins>`/`<w:del>` with `w:id`, `w:author`, `w:date` attributes. Inside `<w:del>`, the text element is `<w:delText>`, not `<w:t>`. A deleted paragraph mark (`<w:pPr><w:rPr><w:del w:id=".." w:author=".." w:date=".."/></w:rPr></w:pPr>`) means "merge this paragraph into the next" — so deleting a paragraph outright is that plus a `<w:del>` around every run. The `<w:del/>` must come before the rPr's other children; their order is schema-enforced.

To produce a clean copy with all tracked changes accepted: `python scripts/accept_changes.py in.docx out.docx`.

Accepting a deleted paragraph mark should join that paragraph to the one below it, so a paragraph whose runs are *all* deleted vanishes. Word does this; `accept_changes.py` and `pandoc --track-changes=accept` don't always. Both fail the same way — they strip the deleted text but leave the emptied paragraph behind, which reads as a stray empty bullet when it was auto-numbered:

- `pandoc --track-changes=accept` never joins the paragraphs.
- `accept_changes.py` (LibreOffice) joins them correctly, except when the deleted paragraph is followed by an empty spacer paragraph.

An empty bullet in either view is an artifact of that view, not a defect in the document. Check paragraph deletions in the XML.

## Comments

Comments require six cross-linked files. Use the helper — directory mode when you'll also be editing `document.xml` (saves an unzip/rezip cycle), `.docx`-direct mode otherwise:

```bash
# Against an already-unpacked directory (preferred when also placing markers)
python scripts/comment.py unpacked/ "Fees & expenses cap is too low"
python scripts/comment.py unpacked/ "Agreed" --parent 0

# Against a .docx directly
python scripts/comment.py contract.docx "This cap is too low" -o annotated.docx
```

The script writes `comments.xml`, `commentsExtended.xml`, `commentsIds.xml`, `commentsExtensible.xml`, the relationships, and the content-type overrides. Comment IDs are auto-assigned. It then prints the `<w:commentRangeStart>`/`<w:commentRangeEnd>`/`<w:commentReference>` snippet to add to `word/document.xml` so the comment anchors to specific text — until you place those markers, the comment exists but is not visible.

## Container Preinstalled vs. Host-Only Dependencies

- **`pi-agent` container preinstalled**: `python-docx`, `lxml` (`validate.py`), `defusedxml` (`merge_runs.py`, `comment.py`), `Pillow`, `openpyxl`, `XlsxWriter`, `python-pptx`, `reportlab`, `pandas`, and Python stdlib (`zipfile`, `xml.etree.ElementTree`).
- **Host-only optional tools (NOT in `pi-agent` container)**: `docx` (npm `docx-js`) · `pandoc` · LibreOffice (`soffice`, `soffice.py`, `accept_changes.py`) · `pdftoppm` / `pdftotext` (Poppler) · `qpdf` · `pypdf` · `pdfplumber` · `pptxgenjs` · `jszip`.
