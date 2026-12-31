"""备货审批的附图：一张审批里的全部货品列成表，按货品数动态分页（15/30/40 行）。

数据是从钉钉备货表读回来的那份，这里只排版和算合计。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
import html
import json
import logging
import re

from django.core.management.base import CommandError

from workflow.weekly_report_image import FONT_STACK, render_html_to_png_bytes

from .errors import InventoryApiError


ROWS_PER_IMAGE = 15


def rows_per_image(count: int) -> int:
    if count <= 30:
        return 15
    if count <= 120:
        return 30
    return 40


def page_count(count: int) -> int:
    if count < 2:
        return 0
    per_page = rows_per_image(count)
    return (count + per_page - 1) // per_page
WIDTH = 1400
ROW_HEIGHT = 48
LINE_HEIGHT = 18
MAX_LINES = 8  # 货名、备注太长时行高跟着长，超过这么多行才用省略号
# 备注里系统自己写的两样：计划标识，以及主行带进审批单的那句说明。
SYSTEM_NOTE_RE = re.compile(r"\[[^\[\]]*备货计划ID:[^\[\]]*\]|本单共 \d+ 个货品，合计 \d+ 件，明细见附图。")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Page:
    file_name: str
    html: str
    width: int
    height: int


def _show(value: object) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return html.escape(str(value))


def _lines(value: object, width: int) -> int:
    """按格子宽度估要排几行：汉字按一个字宽、其余按约六成算，宁可多估。"""
    total = 0
    for paragraph in str(value or "").split("\n"):
        units = sum(13.5 if ord(char) > 0x2E80 else 8.5 for char in paragraph)
        total += max(1, -int(-units // (width - 16)))
    return min(MAX_LINES, total)


def _row_height(row: dict, columns: Sequence[tuple[str, str, int]]) -> int:
    lines = max(
        _lines(clean_notes(row.get(key)) if key == "notes" else row.get(key), size)
        for _, key, size in columns if key in ("productName", "supplier", "notes"))
    return max(ROW_HEIGHT, lines * LINE_HEIGHT + 12)


def clean_notes(value: object) -> str:
    return "\n".join(
        line.strip() for line in SYSTEM_NOTE_RE.sub("", str(value or "")).splitlines() if line.strip())


def _columns(rows: Sequence[dict]) -> list[tuple[str, str, int]]:
    """(标题, 行里的键, 列宽)。供应商、品牌、下单日期只在各行不同时单独成列。"""
    columns = [("序号", "index", 48), ("备货编号", "no", 110), ("货品编号", "productCode", 150),
               ("货品名称", "productName", 300)]
    if len({row.get("supplier") for row in rows if row.get("supplier")}) > 1:
        columns.append(("供应商", "supplier", 180))
    columns.append(("备货类型", "planType", 84))
    if len({row.get("brand") for row in rows}) > 1:
        columns.append(("品牌", "brand", 80))
    columns += [("现有库存", "stock", 76), ("近30天销量", "sales30d", 92), ("备货数量", "quantity", 80),
                ("预计消耗天数", "coverageDays", 108), ("预计交期", "arrivalDate", 100)]
    if len({row.get("orderDate") for row in rows}) > 1:
        columns.append(("下单日期", "orderDate", 100))
    columns.append(("备注", "notes", 160))
    return columns


def _cell(key: str, row: dict) -> str:
    if key == "notes":
        return html.escape(clean_notes(row.get("notes")))
    return _show(row.get(key))


def pages(snapshot: dict, generated_at: str) -> list[Page]:
    """只有一个货品时不出图。第一行是发起审批的那一行。"""
    rows, common, main_no = snapshot["rows"], snapshot["common"], str(snapshot["mainNo"])
    if len(rows) < 2:
        return []
    columns = _columns(rows)
    total = sum(int(row["quantity"]) for row in rows)
    shown_keys = {key for _, key, _ in columns}
    facts = [("采购", common["buyer"]), ("运营", common["operator"]), ("供应商", common["supplier"]),
             ("仓库", common["warehouse"]), ("部门", common["department"]), ("是否验货", common["inspection"])]
    if "orderDate" not in shown_keys:
        facts.append(("下单日期", rows[0].get("orderDate")))
    facts_line = "".join(f"<span>{label}：{_show(value)}</span>" for label, value in facts)
    width = max(WIDTH, sum(size for _, _, size in columns) + 48)
    per_page = rows_per_image(len(rows))
    count = page_count(len(rows))
    header = "".join(f'<th style="width:{size}px">{label}</th>' for label, _, size in columns)
    quantity_at = next(index for index, column in enumerate(columns) if column[1] == "quantity")

    def summary(label: str, value: int) -> str:
        return (f'<tr class="sum"><td colspan="{quantity_at}">{label}</td><td>{value}</td>'
                f'<td colspan="{len(columns) - quantity_at - 1}"></td></tr>')

    # 文件名带上数据校验值：数变了名字就变，旧图不会被当成“已经传过”。
    data = [{key: value for key, value in row.items() if key not in {"approvalStatus", "approvalUrl"}}
            for row in rows]
    mark = hashlib.sha256(
        json.dumps([common, data], ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:8]
    result = []
    for page in range(count):
        part = rows[page * per_page:(page + 1) * per_page]
        body, heights = [], [_row_height(row, columns) for row in part]
        for offset, row in enumerate(part):
            number = page * per_page + offset + 1
            main = number == 1
            cells = []
            for _, key, _ in columns:
                text = str(number) if key == "index" else _cell(key, row)
                if main and key == "no":
                    text += '<em>本单</em>'
                cells.append(f'<td class="c-{key}"><div>{text}</div></td>')
            body.append(
                f'<tr class="item{" main" if main else ""}" style="height:{heights[offset]}px">{"".join(cells)}</tr>')
        sums = []
        if count > 1:
            sums.append(summary(f"本页 {len(part)} 个货品，小计", sum(int(row["quantity"]) for row in part)))
        sums.append(summary(f"全部 {len(rows)} 个货品，合计", total))
        document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'"><style>
*{{box-sizing:border-box}}html,body{{margin:0;background:#fff;color:#1f2d26;font-family:{FONT_STACK}}}
main{{width:{width}px;padding:20px 24px 12px}}h1{{margin:0;height:34px;font-size:22px}}
.facts{{display:flex;flex-wrap:wrap;column-gap:28px;height:48px;overflow:hidden;font-size:14px;line-height:22px;margin:6px 0}}
table{{border-collapse:collapse;table-layout:fixed;width:100%}}th,td{{border:1px solid #abc4b4;padding:0 6px;text-align:center;font-size:13px}}
th{{height:40px;background:#396149;color:#fff}}td{{height:{ROW_HEIGHT}px}}
td div{{display:-webkit-box;-webkit-box-orient:vertical;-webkit-line-clamp:{MAX_LINES};overflow:hidden;line-height:{LINE_HEIGHT}px;word-break:break-all;white-space:pre-line}}
td.c-productName,td.c-supplier,td.c-notes{{text-align:left}}tr.main td{{background:#dcefe2}}em{{display:block;font-style:normal;color:#396149;font-weight:700;font-size:11px}}
tr.sum td{{height:36px;background:#f1f5f2;font-weight:700}}
footer{{display:flex;justify-content:space-between;height:32px;align-items:center;color:#6e7e74;font-size:12px}}
</style></head><body><main><h1>备货明细 · {html.escape(main_no)} · 共 {len(rows)} 个货品，合计 {total} 件</h1>
<div class="facts">{facts_line}</div>
<table><thead><tr>{header}</tr></thead><tbody>{"".join(body)}{"".join(sums)}</tbody></table>
<footer><span>数量取自钉钉备货表</span><span>图 {page + 1}/{count} · {html.escape(generated_at)} 生成</span></footer></main></body></html>"""
        # 上下留白、标题、共同信息、表头、各行、合计、页脚，再留一点余量。
        height = 20 + 34 + 60 + 41 + sum(value + 1 for value in heights) + len(sums) * 37 + 32 + 12 + 16
        result.append(Page(
            f"{main_no}_共{len(rows)}个货品_{mark}_{page + 1}of{count}.png", document, width, height))
    return result


def render(
    snapshot: dict, generated_at: str, *, renderer: Callable[..., tuple[bytes, dict]] = render_html_to_png_bytes,
) -> list[tuple[str, bytes]]:
    files = []
    for page in pages(snapshot, generated_at):
        scale = 1 if page.height > 4096 else 2
        try:
            content, _ = renderer(page.html, width=page.width, height=page.height, scale_factor=scale,
                                  timeout=45, error_label="备货附图")
        except CommandError as error:
            logger.warning("replenishment_image_failed")
            raise InventoryApiError(str(error), code="service_unavailable", status=503) from error
        files.append((page.file_name, content))
    return files
