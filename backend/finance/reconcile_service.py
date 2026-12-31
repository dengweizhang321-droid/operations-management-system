"""Post-import financial reconciliation & XLSX workbook generation.

Produces two auditable workbooks without relying on third-party XLSX libraries:
1. 《月度财报 vs 吉客云逐店发货/换货/返点/单次退货差异表》
2. 《自营对账 + 7 类物流单 + 扣款月返点核销表》
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import time
import unicodedata
from typing import Any
import urllib.request
from urllib.parse import urlencode, urlparse
import uuid
import zipfile
from xml.sax.saxutils import escape

from django.conf import settings
from django.db import DatabaseError

from .errors import FinanceApiError
from .models import FinanceLine


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

SEVEN_LOGISTICS_BILL_TYPES: tuple[str, ...] = (
    "运输转运费-中小件",
    "运输转运费-大件",
    "TC增值-中小件",
    "运输费-大件配送",
    "运输费-备件",
    "仓储服务费-备件",
    "收派服务费",
)

BILL_TYPE_CODE_TO_LABEL: dict[str, str] = {
    "transport_transfer_small": "运输转运费-中小件",
    "transport_transfer_large": "运输转运费-大件",
    "tc_value_added_small": "TC增值-中小件",
    "transport_delivery_large": "运输费-大件配送",
    "transport_spare": "运输费-备件",
    "storage_spare": "仓储服务费-备件",
    "pickup_delivery": "收派服务费",
}

_INVALID_SHEET_CHARS_RE = re.compile(r'[\[\]:*?/\\"]')
_XML_ATTR_ENTITIES = {'"': "&quot;"}


def _safe_xml_text(value: object) -> str:
    return re.sub(
        r"[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]",
        "",
        "" if value is None else str(value),
    )


def _col_letter(col_idx_1based: int) -> str:
    result = ""
    num = col_idx_1based
    while num > 0:
        num, rem = divmod(num - 1, 26)
        result = chr(65 + rem) + result
    return result


def _sanitize_sheet_name(name: str, seen: set[str]) -> str:
    cleaned = _INVALID_SHEET_CHARS_RE.sub("_", _safe_xml_text(name)).strip() or "Sheet"
    candidate = cleaned[:31]
    idx = 2
    while candidate in seen:
        suffix = f"_{idx}"
        candidate = f"{cleaned[: 31 - len(suffix)]}{suffix}"
        idx += 1
    seen.add(candidate)
    return candidate


def build_xlsx_workbook(
    sheets: Sequence[tuple[str, list[list[Any]]]],
    *,
    header_row_count: int = 1,
) -> bytes:
    """Build a valid multi-sheet OpenXML XLSX workbook using Python stdlib only."""
    if not sheets:
        raise FinanceApiError("生成 XLSX 工作簿至少需要一个工作表")
    header_rows = max(1, int(header_row_count))

    seen_names: set[str] = set()
    normalized_sheets = [(_sanitize_sheet_name(name, seen_names), rows) for name, rows in sheets]

    def cell_xml(value: Any, *, header: bool, ref: str) -> str:
        style = ' s="2"' if header else ' s="1"'
        if isinstance(value, bool):
            return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{"TRUE" if value else "FALSE"}</t></is></c>'
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) < 10**15:
            return f'<c r="{ref}" t="n"{style}><v>{value}</v></c>'
        if isinstance(value, Decimal) and value.is_finite():
            return f'<c r="{ref}" t="n"{style}><v>{format(value, "f")}</v></c>'
        raw = _safe_xml_text(value)
        if len(raw) > 32767:
            raw = raw[:32767]
        return f'<c r="{ref}" t="inlineStr"{style}><is><t xml:space="preserve">{escape(raw)}</t></is></c>'

    def row_xml(row: Sequence[Any], row_idx_0: int, *, banner_width: int | None = None) -> str:
        is_header = row_idx_0 < header_rows
        lines = 1
        for col_idx, val in enumerate(row):
            text_val = _safe_xml_text(val)
            width = banner_width if (banner_width is not None and col_idx == 0) else (24 if col_idx == 0 else 28)
            cell_lines = sum(
                max(1, math.ceil(sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in ln) / width))
                for ln in text_val.split("\n")
            )
            lines = max(lines, cell_lines)
        height = min(409, max(22, lines * 16 + 6))
        cells = "".join(
            cell_xml(val, header=is_header, ref=f"{_col_letter(col_idx + 1)}{row_idx_0 + 1}")
            for col_idx, val in enumerate(row)
        )
        return f'<row r="{row_idx_0 + 1}" ht="{height}" customHeight="1">{cells}</row>'

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for i in range(1, len(normalized_sheets) + 1)
            )
            + '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            "<bookViews><workbookView/></bookViews>"
            "<sheets>"
            + "".join(
                f'<sheet name="{escape(sheet_name, _XML_ATTR_ENTITIES)}" sheetId="{idx}" r:id="rId{idx}"/>'
                for idx, (sheet_name, _) in enumerate(normalized_sheets, 1)
            )
            + "</sheets></workbook>",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(
                f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
                for idx in range(1, len(normalized_sheets) + 1)
            )
            + '<Relationship Id="rStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/styles.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2">'
            '<font><sz val="11"/><name val="Microsoft YaHei"/></font>'
            '<font><b/><sz val="11"/><color rgb="FF1F4D36"/><name val="Microsoft YaHei"/></font>'
            "</fonts>"
            '<fills count="3">'
            '<fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill>'
            '<fill><patternFill patternType="solid"><fgColor rgb="FFEDF5EF"/><bgColor indexed="64"/></patternFill></fill>'
            "</fills>"
            '<borders count="1"><border/></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="3">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>'
            '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>'
            "</cellXfs>"
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>",
        )
        for idx, (_, rows) in enumerate(normalized_sheets, 1):
            max_cols = max((len(r) for r in rows), default=1)
            merge_banner = (
                header_rows >= 2
                and len(rows) >= 2
                and len(rows[0]) == 1
                and max_cols > 1
            )
            render_rows = (
                [[rows[0][0], *["" for _ in range(max_cols - 1)]], *rows[1:]]
                if merge_banner
                else rows
            )
            merged_banner_width = sum(22 if c <= 3 else 18 for c in range(1, max_cols + 1)) if merge_banner else None
            cols_xml = "<cols>" + "".join(
                f'<col min="{c}" max="{c}" width="{22 if c <= 3 else 18}" customWidth="1"/>'
                for c in range(1, max_cols + 1)
            ) + "</cols>"
            sheet_data = "".join(
                row_xml(row, r_idx, banner_width=merged_banner_width if r_idx == 0 else None)
                for r_idx, row in enumerate(render_rows)
            )
            merge_xml = (
                f'<mergeCells count="1"><mergeCell ref="A1:{_col_letter(max_cols)}1"/></mergeCells>'
                if merge_banner
                else ""
            )
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                '<sheetViews><sheetView workbookViewId="0">'
                f'<pane ySplit="{header_rows}" topLeftCell="A{header_rows + 1}" activePane="bottomLeft" state="frozen"/>'
                "</sheetView></sheetViews>"
                f"{cols_xml}<sheetData>{sheet_data}</sheetData>{merge_xml}</worksheet>",
            )
    return buf.getvalue()


def _cents_to_yuan_float(cents: int) -> float:
    return float((Decimal(cents) / Decimal(100)).quantize(Decimal("0.01")))


def _to_cents(value: Any, *, field_name: str = "amount") -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise FinanceApiError(f"{field_name} 不能为布尔值")
    if isinstance(value, int):
        return value * 100
    if isinstance(value, float):
        if not math.isfinite(value):
            raise FinanceApiError(f"{field_name} 不能为 NaN 或无穷大")
        return int((Decimal(str(value)) * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise FinanceApiError(f"{field_name} 不能为 NaN 或无穷大")
        return int((value * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            return 0
        try:
            dec = Decimal(cleaned)
        except InvalidOperation as err:
            raise FinanceApiError(f"{field_name} 金额格式无效: {value!r}") from err
        if not dec.is_finite():
            raise FinanceApiError(f"{field_name} 不能为 NaN 或无穷大")
        return int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    raise FinanceApiError(f"{field_name} 金额格式无效: {type(value).__name__}")


def compute_erp_vs_finance_reconcile(
    *,
    shipped_cents: int,
    kingdee_rebate_cents: int,
    single_return_cents: int,
    reported_net_cents: int,
) -> tuple[int, int]:
    """H04 formula: erp_net = shipped(incl. exchange) - kingdee_rebate(signed) - single_return(>=0); diff = erp_net - reported_net."""
    if single_return_cents < 0:
        raise FinanceApiError("单次退货扣减额必须为非负扣减额（正向扣减）")
    erp_net = shipped_cents - kingdee_rebate_cents - single_return_cents
    return erp_net, erp_net - reported_net_cents


def _load_finance_shop_metrics(months: Sequence[str]) -> dict[tuple[str, str, str], dict[str, int]]:
    rows = FinanceLine.objects.filter(
        month__in=list(months),
        scope_type="shop",
    ).values("month", "group_name", "scope_name", "section", "metric_key", "subject_name", "amount_cents")

    agg: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: {
            "gross_sales_cents": 0,
            "return_amount_cents": 0,
            "net_sales_cents": 0,
            "kingdee_rebate_cents": 0,
        }
    )
    for row in rows:
        month = str(row["month"])
        platform = str(row["group_name"] or "未分组").strip() or "未分组"
        shop_name = str(row["scope_name"] or "").strip()
        if not shop_name:
            continue
        bucket = agg[(month, platform, shop_name)]
        amt = int(row["amount_cents"] or 0)
        if row["section"] == "summary":
            mkey = str(row["metric_key"] or "")
            if mkey == "gross_sales":
                bucket["gross_sales_cents"] += amt
            elif mkey == "return_amount":
                bucket["return_amount_cents"] += amt
            elif mkey == "net_sales":
                bucket["net_sales_cents"] += amt
        elif row["section"] == "kingdee":
            subj = str(row["subject_name"] or "")
            if "返点" in subj or "返利" in subj:
                bucket["kingdee_rebate_cents"] += amt
    return agg


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ORIG_URLOPEN = urllib.request.urlopen


def _loopback_urlopen(req: urllib.request.Request, *, timeout: float):
    current = urllib.request.urlopen
    if current is not _ORIG_URLOPEN or getattr(current, "__module__", "").startswith("unittest.mock"):
        return current(req, timeout=timeout)
    return _NO_PROXY_OPENER.open(req, timeout=timeout)


def _reader_base_url(env_var: str, default_url: str) -> str | None:
    raw = (os.environ.get(env_var) or default_url).strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        return None
    return raw.rstrip("/")


def _internal_hmac_get_or_post(
    base_url: str,
    path: str,
    *,
    method: str = "POST",
    query: str = "",
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any] | None:
    secret = os.environ.get("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        return None
    body_bytes = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if payload is not None
        else b""
    )
    req_id = f"fin-rec-{uuid.uuid4().hex[:16]}"
    stamp = str(int(time.time()))
    encoded_principal = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "email": "finance-reconcile@teruisi.local",
                    "displayName": "财务核销服务",
                    "role": "admin",
                    "scope": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    sha = hashlib.sha256(body_bytes).hexdigest()
    msg = "\n".join(["v1", stamp, req_id, method.upper(), path, query, sha, encoded_principal])
    sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": sha,
        "X-Teruisi-Principal": encoded_principal,
        "X-Teruisi-Signature": f"v1={sig}",
    }
    if payload is not None:
        headers["Content-Type"] = "application/json"
    url = f"{base_url}{path}{f'?{query}' if query else ''}"
    req = urllib.request.Request(
        url,
        data=body_bytes if method.upper() == "POST" else None,
        headers=headers,
        method=method.upper(),
    )
    try:
        with _loopback_urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _aggregate_sales_lines(raw_lines: Sequence[dict[str, Any]], month_set: set[str]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: {"shipped_cents": 0, "exchange_cents": 0, "single_return_cents": 0}
    )
    for row in raw_lines:
        bdate = row.get("business_date")
        month_str = bdate.strftime("%Y-%m") if isinstance(bdate, date) else str(bdate or "")[:7]
        if month_str not in month_set:
            continue
        platform = str(row.get("platform_key") or "未分组")
        shop = str(row.get("shop_key") or "")
        btype = str(row.get("business_type") or "")
        amt = int(row.get("allocated_amount_cents") or 0)
        entry = grouped[(month_str, platform, shop)]
        if "退货" in btype or "退款" in btype or amt < 0:
            entry["single_return_cents"] += abs(amt)
        else:
            entry["shipped_cents"] += amt
            if "换货" in btype:
                entry["exchange_cents"] += amt
    return [
        {
            "month": m,
            "platform": p,
            "shopName": s,
            "shippedAmountCents": v["shipped_cents"],
            "exchangeAmountCents": v["exchange_cents"],
            "singleReturnCents": v["single_return_cents"],
        }
        for (m, p, s), v in sorted(grouped.items())
    ]


def _fetch_sales_shop_rows_http(months: Sequence[str]) -> list[dict[str, Any]]:
    base_url = _reader_base_url("TERUISI_DJANGO_SALES_READER_BASE_URL", "http://127.0.0.1:8001")
    if not base_url:
        raise FinanceApiError("销售读取服务地址配置无效，无法执行财报对账", code="service_unavailable", status=503)
    month_list = sorted({str(m).strip() for m in months if str(m).strip()})
    if not month_list:
        return []
    resp = _internal_hmac_get_or_post(
        base_url,
        "/api/sales/consumers/query",
        method="POST",
        payload={"operation": "finance_shop_monthly", "months": month_list},
        timeout=20.0,
    )
    if not isinstance(resp, dict):
        raise FinanceApiError("无法从销售读取服务获取月度逐店聚合数据（已失败关闭）", code="service_unavailable", status=503)
    data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise FinanceApiError("销售月度逐店聚合返回结构异常（已失败关闭）", code="service_unavailable", status=503)
    if data.get("truncated") is True:
        raise FinanceApiError("销售月度逐店聚合结果超界截断，拒绝使用半截数据算账", code="service_unavailable", status=503)
    return [dict(r) for r in data["rows"] if isinstance(r, dict)]


def _is_insufficient_privilege(error: BaseException) -> bool:
    cause = getattr(error, "__cause__", None)
    return getattr(cause, "sqlstate", None) == "42501" or "permission denied" in str(error).lower()


def _try_load_sales_shop_rows(months: Sequence[str]) -> list[dict[str, Any]]:
    """Load SalesOrderLine shop aggregates via ORM in single-DB mode, or 1 HMAC consumer query in split-role mode."""
    month_set = {str(m).strip() for m in months if str(m).strip()}
    if not month_set:
        return []
    if getattr(settings, "DJANGO_PROCESS_ROLE", "development") in {"finance_reader", "finance_writer"}:
        return _fetch_sales_shop_rows_http(sorted(month_set))
    try:
        from django.db.models import Exists, OuterRef
        from sales.models import SalesImportBatch, SalesOrderLine
    except Exception:
        return _fetch_sales_shop_rows_http(sorted(month_set))

    try:
        min_month = min(month_set)
        max_month = max(month_set)
        year, mon = (int(x) for x in max_month.split("-"))
        next_y, next_m = (year + 1, 1) if mon == 12 else (year, mon + 1)
        start_date = f"{min_month}-01"
        end_exclusive = f"{next_y:04d}-{next_m:02d}-01"
        base_qs = SalesOrderLine.objects.filter(
            business_date__gte=start_date,
            business_date__lt=end_exclusive,
            is_business_row=True,
            is_net_sales_row=True,
        )
        if SalesImportBatch.objects.exists():
            completed_batches = SalesImportBatch.objects.filter(
                id=OuterRef("last_import_batch_id"), status="completed"
            )
            base_qs = base_qs.filter(Exists(completed_batches))
        qs = list(
            base_qs.values(
                "business_date", "platform_key", "shop_key", "channel_key", "business_type", "allocated_amount_cents"
            )
        )
        return _aggregate_sales_lines(qs, month_set)
    except DatabaseError as err:
        if _is_insufficient_privilege(err):
            return _fetch_sales_shop_rows_http(sorted(month_set))
        raise FinanceApiError("读取吉客云销售对账数据失败", code="service_unavailable", status=503) from err


# Controlled platform-scoped canonical store alias registry (Finance short names <-> Jackyun standard full names)
_JD_CANONICAL_SHOP_ALIASES: dict[str, tuple[str, ...]] = {
    "jd:selfop_chudian": (
        "京东-志高商用厨电自营旗舰店",
        "志高商用厨电自营旗舰店",
        "商用厨电自营旗舰店",
        "商用厨电自营店",
        "厨电自营旗舰店",
        "厨电自营店",
        "厨电自营",
        "京东自营旗舰店",
        "志高自营旗舰店",
        "自营旗舰店",
        "京东自营",
        "志高自营",
    ),
    "jd:yiyong_equipment": (
        "京东-志高商用设备旗舰店",
        "志高商用设备旗舰店",
        "商用设备旗舰店",
        "商用设备店",
        "商用设备",
        "志高商用设备",
        "亿用",
        "志高亿用",
        "京东亿用",
        "京东-亿用",
        "亿用旗舰店",
        "亿用店",
    ),
    "jd:maidehao_slicer": (
        "京东-志高切肉机旗舰店",
        "志高切肉机旗舰店",
        "切肉机旗舰店",
        "切肉机店",
        "切肉机",
        "志高切肉机",
        "商用切肉机",
        "迈德豪",
        "志高迈德豪",
        "京东迈德豪",
        "京东-迈德豪",
        "迈德豪旗舰店",
        "迈德豪店",
    ),
    "jd:chudian_pop": (
        "京东-志高商用厨电旗舰店",
        "志高商用厨电旗舰店",
        "商用厨电旗舰店",
        "商用厨电店",
        "商用厨电",
        "志高商用厨电",
        "厨电旗舰店",
        "厨电店",
        "厨电",
        "志高厨电",
        "京东厨电",
        "京东-厨电",
    ),
    "jd:cuizhiwang_dishwasher": (
        "京东-志高商用洗碗机旗舰店",
        "志高商用洗碗机旗舰店",
        "商用洗碗机旗舰店",
        "商用洗碗机店",
        "商用洗碗机",
        "志高商用洗碗机",
        "洗碗机旗舰店",
        "洗碗机店",
        "洗碗机",
        "志高洗碗机",
        "炊之王",
        "志高炊之王",
        "京东炊之王",
        "京东-炊之王",
        "炊之王旗舰店",
        "炊之王店",
    ),
}

_TMALL_CANONICAL_SHOP_ALIASES: dict[str, tuple[str, ...]] = {
    "tmall:yijiu": ("天猫-志高亿玖专卖店", "志高亿玖专卖店", "亿玖专卖店", "亿玖店", "志高亿玖", "天猫亿玖", "亿玖"),
    "tmall:lili": ("天猫-志高丽力专卖店", "志高丽力专卖店", "丽力专卖店", "丽力店", "志高丽力", "天猫丽力", "丽力"),
    "tmall:tuofeng": ("天猫-志高拓丰专卖店", "志高拓丰专卖店", "拓丰专卖店", "拓丰店", "志高拓丰", "天猫拓丰", "拓丰"),
    "tmall:yiyong": ("天猫-志高亿用专卖店", "志高亿用专卖店", "亿用专卖店", "亿用店", "志高亿用", "天猫亿用", "亿用"),
    "tmall:cuizhiwang": ("天猫-志高炊之王专卖店", "志高炊之王专卖店", "炊之王专卖店", "炊之王店", "志高炊之王", "天猫炊之王", "炊之王"),
    "tmall:masitu": ("天猫-志高马思图专卖店", "志高马思图专卖店", "马思图专卖店", "马思图店", "志高马思图", "天猫马思图", "马思图"),
    "tmall:ledu": ("天猫-志高乐度专卖店", "志高乐度专卖店", "乐度专卖店", "乐度店", "志高乐度", "天猫乐度", "乐度"),
    "tmall:maidehao": ("天猫-志高迈德豪专卖店", "志高迈德豪专卖店", "迈德豪专卖店", "迈德豪店", "志高迈德豪", "天猫迈德豪", "迈德豪"),
    "tmall:chimeng": ("天猫-志高驰梦专卖店", "志高驰梦专卖店", "驰梦专卖店", "驰梦店", "志高驰梦", "天猫驰梦", "驰梦"),
    "tmall:chigo_flagship": ("天猫-志高官方旗舰店", "天猫-志高旗舰店", "志高官方旗舰店", "志高旗舰店"),
}


def _clean_shop_token(text: str) -> str:
    return re.sub(r"[\s\u3000()（）【】\[\]·]+", "", (text or "").strip()).lower()


_JD_ALIAS_LOOKUP: dict[str, str] = {
    _clean_shop_token(alias): canon
    for canon, aliases in _JD_CANONICAL_SHOP_ALIASES.items()
    for alias in aliases
}
_TMALL_ALIAS_LOOKUP: dict[str, str] = {
    _clean_shop_token(alias): canon
    for canon, aliases in _TMALL_CANONICAL_SHOP_ALIASES.items()
    for alias in aliases
}


def canonical_reconcile_platform(platform: str, shop_name: str = "", channel: str = "") -> str:
    p = (platform or "").strip()
    s = (shop_name or "").strip()
    c = (channel or "").strip()
    if "京东" in p or p.upper() == "JD" or "京东" in c or s.startswith(("京东-", "JD-")):
        return "京东"
    if "天猫" in p or "淘宝" in p or p.upper() in {"TMALL", "TB"} or "天猫" in c or s.startswith(("天猫-", "淘宝-", "TM-")):
        return "天猫"
    if "拼多多" in p or p.upper() == "PDD" or "拼多多" in c or s.startswith("拼多多-"):
        return "拼多多"
    if "抖音" in p or "抖音" in c or s.startswith("抖音-"):
        return "抖音"
    return p or "未分组"


def canonical_reconcile_shop_key(norm_platform: str, shop_name: str) -> str:
    """Resolve exact / controlled-alias canonical shop identity within a normalized platform."""
    token = _clean_shop_token(shop_name)
    if not token:
        return ""
    if norm_platform == "京东" and token in _JD_ALIAS_LOOKUP:
        return _JD_ALIAS_LOOKUP[token]
    if norm_platform == "天猫" and token in _TMALL_ALIAS_LOOKUP:
        return _TMALL_ALIAS_LOOKUP[token]
    return f"raw:{token}"


def _extract_shop_core_token(shop_name: str) -> tuple[str, bool]:
    """Return (stripped_core_token, is_self_operated) for Tier-3 unambiguous 1-to-1 fallback matching."""
    text = _clean_shop_token(shop_name)
    is_selfop = "自营" in text
    for prefix in ("京东-", "天猫-", "淘宝-", "拼多多-", "抖音-", "jd-", "tm-", "京东", "天猫", "淘宝"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix) :]
    if text.startswith("志高") and len(text) > 2:
        text = text[2:]
    for suffix in ("自营官方旗舰店", "自营旗舰店", "官方旗舰店", "旗舰店", "专卖店", "专营店", "自营店", "店"):
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)]
            break
    if text.startswith("商用") and len(text) > 2:
        text = text[2:]
    return text, is_selfop


def generate_finance_vs_erp_diff_workbook(
    months: Sequence[str],
    *,
    erp_shop_rows: Sequence[dict[str, Any]] | None = None,
    kingdee_rebates: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate 《月度财报 vs 吉客云逐店发货/换货/返点/单次退货差异表》 (XLSX)."""
    month_list = sorted({str(m).strip() for m in months if str(m).strip()})
    if not month_list:
        raise FinanceApiError("生成财报与吉客云差异表至少需要一个月份")

    raw_fin_metrics = _load_finance_shop_metrics(month_list)
    erp_rows = list(erp_shop_rows) if erp_shop_rows is not None else _try_load_sales_shop_rows(month_list)

    # Normalize & aggregate Finance shop buckets by (month, norm_platform, canonical_shop_key)
    fin_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    exact_fin_key_by_raw: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    for (m, raw_plat, raw_shop), vals in sorted(raw_fin_metrics.items()):
        norm_plat = canonical_reconcile_platform(raw_plat, raw_shop)
        ckey = canonical_reconcile_shop_key(norm_plat, raw_shop)
        bkey = (m, norm_plat, ckey)
        exact_fin_key_by_raw[(m, norm_plat, _clean_shop_token(raw_shop))] = bkey
        if bkey not in fin_buckets:
            fin_buckets[bkey] = {
                "display_platform": raw_plat,
                "display_shop": raw_shop,
                "gross_sales_cents": 0,
                "return_amount_cents": 0,
                "net_sales_cents": 0,
                "kingdee_rebate_cents": 0,
            }
        fb = fin_buckets[bkey]
        fb["gross_sales_cents"] += int(vals.get("gross_sales_cents", 0))
        fb["return_amount_cents"] += int(vals.get("return_amount_cents", 0))
        fb["net_sales_cents"] += int(vals.get("net_sales_cents", 0))
        fb["kingdee_rebate_cents"] += int(vals.get("kingdee_rebate_cents", 0))

    # Normalize & aggregate ERP shop buckets (Tier 1 exact match first, Tier 2 controlled alias second)
    erp_buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    erp_unplatformed: list[tuple[str, str, dict[str, Any]]] = []
    for row in erp_rows:
        m = str(row.get("month") or month_list[0]).strip()
        raw_plat = str(row.get("platform") or "").strip()
        raw_chan = str(row.get("channel") or "").strip()
        shop_name = str(row.get("shopName") or row.get("shop_name") or "").strip()
        if not shop_name:
            continue
        shipped_cents = (
            int(row["shippedAmountCents"])
            if "shippedAmountCents" in row and row["shippedAmountCents"] is not None
            else _to_cents(row.get("shippedYuan"), field_name="shippedYuan")
        )
        exchange_cents = (
            int(row["exchangeAmountCents"])
            if "exchangeAmountCents" in row and row["exchangeAmountCents"] is not None
            else _to_cents(row.get("exchangeYuan"), field_name="exchangeYuan")
        )
        if "singleReturnCents" in row and row["singleReturnCents"] is not None:
            single_return_cents = int(row["singleReturnCents"])
        elif "returnAmountCents" in row and row["returnAmountCents"] is not None:
            single_return_cents = abs(int(row["returnAmountCents"]))
        else:
            single_return_cents = _to_cents(row.get("singleReturnYuan"), field_name="singleReturnYuan")
        rebate_override = row.get("kingdeeRebateCents")
        item_vals = {
            "erp_shop_name": shop_name,
            "display_platform": raw_plat or "未分组",
            "shipped_cents": shipped_cents,
            "exchange_cents": exchange_cents,
            "single_return_cents": single_return_cents,
            "rebate_override_cents": int(rebate_override) if rebate_override is not None else None,
        }
        inferred_plat = canonical_reconcile_platform(raw_plat, shop_name, raw_chan) if (raw_plat or raw_chan or shop_name.startswith(("京东-", "天猫-", "淘宝-", "拼多多-", "抖音-"))) else ""
        if not inferred_plat:
            erp_unplatformed.append((m, shop_name, item_vals))
            continue
        # Tier 1: exact raw token match against Finance row in same (month, norm_platform)
        raw_tok = _clean_shop_token(shop_name)
        if (m, inferred_plat, raw_tok) in exact_fin_key_by_raw:
            bkey = exact_fin_key_by_raw[(m, inferred_plat, raw_tok)]
        else:
            # Tier 2: canonical store registry match
            bkey = (m, inferred_plat, canonical_reconcile_shop_key(inferred_plat, shop_name))
        if bkey not in erp_buckets:
            erp_buckets[bkey] = dict(item_vals)
        else:
            eb = erp_buckets[bkey]
            eb["shipped_cents"] += shipped_cents
            eb["exchange_cents"] += exchange_cents
            eb["single_return_cents"] += single_return_cents
            if item_vals["rebate_override_cents"] is not None:
                eb["rebate_override_cents"] = (eb["rebate_override_cents"] or 0) + int(item_vals["rebate_override_cents"])

    # Match unplatformed ERP rows when unambiguous within the month
    for m, shop_name, item_vals in erp_unplatformed:
        candidates = [
            f_key
            for f_key, fb in fin_buckets.items()
            if f_key[0] == m
            and (
                _clean_shop_token(fb["display_shop"]) == _clean_shop_token(shop_name)
                or canonical_reconcile_shop_key(f_key[1], shop_name) == f_key[2]
            )
        ]
        target_key = candidates[0] if len(candidates) == 1 else (m, "未分组", canonical_reconcile_shop_key("未分组", shop_name))
        if target_key not in erp_buckets:
            erp_buckets[target_key] = dict(item_vals)
        else:
            eb = erp_buckets[target_key]
            eb["shipped_cents"] += item_vals["shipped_cents"]
            eb["exchange_cents"] += item_vals["exchange_cents"]
            eb["single_return_cents"] += item_vals["single_return_cents"]

    # Tier 3: unambiguous 1-to-1 normalized core-token match within (month, norm_platform)
    unmatched_fin = [k for k in fin_buckets if k not in erp_buckets]
    unmatched_erp = [k for k in erp_buckets if k not in fin_buckets]
    if unmatched_fin and unmatched_erp:
        fin_cores = {k: _extract_shop_core_token(fin_buckets[k]["display_shop"]) for k in unmatched_fin}
        erp_cores = {k: _extract_shop_core_token(erp_buckets[k]["erp_shop_name"]) for k in unmatched_erp}
        proposed_fin_to_erp: dict[tuple[str, str, str], list[tuple[str, str, str]]] = defaultdict(list)
        proposed_erp_to_fin: dict[tuple[str, str, str], list[tuple[str, str, str]]] = defaultdict(list)
        for fk in unmatched_fin:
            f_core, f_selfop = fin_cores[fk]
            if len(f_core) < 2:
                continue
            for ek in unmatched_erp:
                if fk[0] != ek[0] or fk[1] != ek[1]:
                    continue
                e_core, e_selfop = erp_cores[ek]
                if len(e_core) < 2 or f_selfop != e_selfop:
                    continue
                if f_core == e_core or f_core in e_core or e_core in f_core:
                    proposed_fin_to_erp[fk].append(ek)
                    proposed_erp_to_fin[ek].append(fk)
        for fk, eks in proposed_fin_to_erp.items():
            if len(eks) == 1 and len(proposed_erp_to_fin[eks[0]]) == 1:
                erp_buckets[fk] = erp_buckets.pop(eks[0])

    rebate_overrides: dict[tuple[str, str, str], int] = {}
    for rrow in kingdee_rebates or []:
        m = str(rrow.get("month") or month_list[0]).strip()
        raw_p = str(rrow.get("platform") or "未分组").strip()
        raw_s = str(rrow.get("shopName") or rrow.get("shop_name") or "").strip()
        if not raw_s:
            continue
        amt = (
            int(rrow["rebateCents"])
            if "rebateCents" in rrow and rrow["rebateCents"] is not None
            else _to_cents(rrow.get("rebateYuan"), field_name="rebateYuan")
        )
        norm_p = canonical_reconcile_platform(raw_p, raw_s)
        raw_tok = _clean_shop_token(raw_s)
        rkey = (
            exact_fin_key_by_raw[(m, norm_p, raw_tok)]
            if (m, norm_p, raw_tok) in exact_fin_key_by_raw
            else (m, norm_p, canonical_reconcile_shop_key(norm_p, raw_s))
        )
        rebate_overrides[rkey] = amt

    all_bkeys = sorted(
        set(fin_buckets.keys()) | set(erp_buckets.keys()),
        key=lambda k: (
            k[0],
            fin_buckets[k]["display_platform"] if k in fin_buckets else erp_buckets[k]["display_platform"],
            fin_buckets[k]["display_shop"] if k in fin_buckets else erp_buckets[k]["erp_shop_name"],
        ),
    )

    detail_rows: list[list[Any]] = [
        [
            "月份",
            "平台",
            "店铺名称",
            "财报_销售额(元)",
            "财报_退货金额(元)",
            "财报_实际销售金额(元)",
            "吉客云_发货含换货(元)",
            "吉客云_其中换货(元)",
            "金蝶_返点带符号(元)",
            "吉客云_单次退货扣减(元)",
            "ERP口径折算净额(元,不含配件及赠品配件)",
            "差异_ERP减财报(元)",
            "核对状态",
        ]
    ]

    month_totals: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "reported_net_cents": 0,
            "shipped_cents": 0,
            "exchange_cents": 0,
            "kingdee_rebate_cents": 0,
            "single_return_cents": 0,
            "erp_net_cents": 0,
            "diff_cents": 0,
            "shop_count": 0,
            "mismatch_count": 0,
            "missing_erp_count": 0,
        }
    )

    records: list[dict[str, Any]] = []
    for bkey in all_bkeys:
        month = bkey[0]
        fin = fin_buckets.get(bkey, {})
        erp = erp_buckets.get(bkey)
        platform = str(fin.get("display_platform") or (erp["display_platform"] if erp else bkey[1]))
        shop_name = str(fin.get("display_shop") or (erp["erp_shop_name"] if erp else ""))
        erp_shop_name = str(erp["erp_shop_name"]) if erp else ""
        gross_cents = int(fin.get("gross_sales_cents", 0))
        fin_ret_cents = int(fin.get("return_amount_cents", 0))
        reported_net_cents = int(fin.get("net_sales_cents", 0))

        kingdee_rebate_cents = int(fin.get("kingdee_rebate_cents", 0))
        if bkey in rebate_overrides:
            kingdee_rebate_cents = rebate_overrides[bkey]
        elif erp is not None and erp.get("rebate_override_cents") is not None:
            kingdee_rebate_cents = int(erp["rebate_override_cents"])  # type: ignore[arg-type]

        if erp is None:
            shipped_cents = 0
            exchange_cents = 0
            single_return_cents = 0
            erp_net_cents, diff_cents = compute_erp_vs_finance_reconcile(
                shipped_cents=0,
                kingdee_rebate_cents=kingdee_rebate_cents,
                single_return_cents=0,
                reported_net_cents=reported_net_cents,
            )
            status_label = "缺少吉客云数据"
        else:
            shipped_cents = int(erp["shipped_cents"])
            exchange_cents = int(erp["exchange_cents"])
            single_return_cents = int(erp["single_return_cents"])
            erp_net_cents, diff_cents = compute_erp_vs_finance_reconcile(
                shipped_cents=shipped_cents,
                kingdee_rebate_cents=kingdee_rebate_cents,
                single_return_cents=single_return_cents,
                reported_net_cents=reported_net_cents,
            )
            status_label = "匹配" if diff_cents == 0 else "存在差异"

        mt = month_totals[month]
        mt["reported_net_cents"] += reported_net_cents
        mt["shipped_cents"] += shipped_cents
        mt["exchange_cents"] += exchange_cents
        mt["kingdee_rebate_cents"] += kingdee_rebate_cents
        mt["single_return_cents"] += single_return_cents
        mt["erp_net_cents"] += erp_net_cents
        mt["diff_cents"] += diff_cents
        mt["shop_count"] += 1
        if status_label == "存在差异":
            mt["mismatch_count"] += 1
        elif status_label == "缺少吉客云数据":
            mt["missing_erp_count"] += 1

        records.append({
            "month": month,
            "platform": platform,
            "shopName": shop_name,
            "erpShopName": erp_shop_name,
            "canonicalShopKey": bkey[2],
            "grossSalesCents": gross_cents,
            "returnAmountCents": fin_ret_cents,
            "reportedNetSalesCents": reported_net_cents,
            "shippedAmountCents": shipped_cents,
            "exchangeAmountCents": exchange_cents,
            "kingdeeRebateCents": kingdee_rebate_cents,
            "singleReturnCents": single_return_cents,
            "erpComputedNetCents": erp_net_cents,
            "diffCents": diff_cents,
            "status": status_label,
        })
        detail_rows.append([
            month,
            platform,
            shop_name,
            _cents_to_yuan_float(gross_cents),
            _cents_to_yuan_float(fin_ret_cents),
            _cents_to_yuan_float(reported_net_cents),
            _cents_to_yuan_float(shipped_cents),
            _cents_to_yuan_float(exchange_cents),
            _cents_to_yuan_float(kingdee_rebate_cents),
            _cents_to_yuan_float(single_return_cents),
            _cents_to_yuan_float(erp_net_cents),
            _cents_to_yuan_float(diff_cents),
            status_label,
        ])

    summary_rows: list[list[Any]] = [
        [
            "月份",
            "店铺数",
            "差异店铺数",
            "缺吉客云店铺数",
            "财报实际销售合计(元)",
            "吉客云发货含换货(元)",
            "金蝶返点带符号(元)",
            "单次退货扣减(元)",
            "ERP折算净额合计(元,不含配件及赠品配件)",
            "净差异_ERP减财报(元)",
            "口径说明",
        ]
    ]
    for m in month_list:
        mt = month_totals[m]
        summary_rows.append([
            m,
            mt["shop_count"],
            mt["mismatch_count"],
            mt["missing_erp_count"],
            _cents_to_yuan_float(mt["reported_net_cents"]),
            _cents_to_yuan_float(mt["shipped_cents"]),
            _cents_to_yuan_float(mt["kingdee_rebate_cents"]),
            _cents_to_yuan_float(mt["single_return_cents"]),
            _cents_to_yuan_float(mt["erp_net_cents"]),
            _cents_to_yuan_float(mt["diff_cents"]),
            "ERP净销售额与折算净额口径：不含配件及赠品配件（剔除刷刷仓）；ERP折算净额 = 发货含换货 - 金蝶返点(保留正负号) - 单次退货扣减(正值); 差异 = ERP折算净额 - 财报实际销售金额",
        ])

    xlsx_bytes = build_xlsx_workbook([
        ("逐店差异明细", detail_rows),
        ("月度汇总与口径", summary_rows),
    ])
    label = month_list[0] if len(month_list) == 1 else f"{month_list[0]}_{month_list[-1]}"
    return {
        "fileName": f"月度财报vs吉客云逐店发货换货返点退货差异表_{label}.xlsx",
        "mimeType": XLSX_MIME,
        "sha256": hashlib.sha256(xlsx_bytes).hexdigest(),
        "fileSizeBytes": len(xlsx_bytes),
        "xlsxBytes": xlsx_bytes,
        "months": month_list,
        "summary": {m: dict(month_totals[m]) for m in month_list},
        "rows": records,
    }


def is_tc_freight_doc(row: dict[str, Any]) -> bool:
    """Strictly identify TC freight / logistics transfer bills (including VC AP code 44) so they are excluded from rebate calculation."""
    for code_key in ("code", "feeCode", "subTypeCode", "docTypeCode", "subType", "docType", "rootType"):
        if str(row.get(code_key) or "").strip() == "44":
            return True
    combined = " ".join(
        str(row.get(k) or "")
        for k in ("rootType", "subType", "docType", "feeType", "billType")
    ).upper()
    if "TC" in combined:
        return True
    for kw in ("运费", "转运费", "物流费", "物流服务"):
        if kw in combined:
            return True
    return False


def _extract_source_doc_date(row: dict[str, Any]) -> str:
    for key in ("sourceDocDate", "source_doc_date", "bizDate", "docDate"):
        raw = str(row.get(key) or "").strip()
        if len(raw) >= 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw[:10]):
            return raw[:10]
    return ""


def _extract_deduction_month(row: dict[str, Any]) -> str:
    """Strictly resolve deduction / settlement attribution month WITHOUT falling back to source_doc_date."""
    for key in ("deductionMonth", "deduction_month", "settleMonth", "settle_month"):
        raw = str(row.get(key) or "").strip()
        if re.fullmatch(r"\d{4}-\d{2}", raw):
            return raw
    for key in ("settleDoneAt", "settle_done_at", "payableAt", "payable_at", "applyDate", "apply_date"):
        raw = str(row.get(key) or "").strip()
        if len(raw) >= 7 and re.fullmatch(r"\d{4}-\d{2}", raw[:7]):
            return raw[:7]
    return "未归属扣款月"


def _is_rebate_eligible_doc(row: dict[str, Any]) -> bool:
    if is_tc_freight_doc(row):
        return False
    combined = " ".join(str(row.get(k) or "") for k in ("rootType", "subType", "docType"))
    return any(kw in combined for kw in ("返点", "返利", "折扣", "补偿", "退货", "扣款"))


def _attach_selfop_dept_context(
    item: dict[str, Any],
    *,
    dept_id: str,
    dept_name: str,
) -> dict[str, Any]:
    row_copy = dict(item)
    if dept_id and not str(row_copy.get("departmentId") or "").strip():
        row_copy["departmentId"] = dept_id
    if dept_name and not str(row_copy.get("departmentName") or "").strip():
        row_copy["departmentName"] = dept_name
    row_copy["_selfopDeptId"] = dept_id
    row_copy["_selfopDeptName"] = dept_name
    return row_copy


def _row_selfop_dept(row: dict[str, Any]) -> tuple[str, str]:
    dept_id = str(
        row.get("_selfopDeptId")
        or row.get("departmentId")
        or row.get("department_id")
        or ""
    ).strip()
    dept_name = str(
        row.get("_selfopDeptName")
        or row.get("departmentName")
        or ""
    ).strip()
    return dept_id, dept_name


def _resolve_selfop_entity_name(row: dict[str, Any], *, multi_dept: bool) -> str:
    explicit_shop = str(row.get("shopName") or row.get("shop") or "").strip()
    dept_name = str(row.get("_selfopDeptName") or row.get("departmentName") or "").strip()
    supplier_name = str(row.get("supplierName") or "").strip()
    has_auth_dept = bool(str(row.get("_selfopDeptId") or "").strip())
    if (multi_dept or has_auth_dept) and explicit_shop in {"", "京东自营"} and dept_name:
        return dept_name
    return explicit_shop or dept_name or supplier_name or "京东自营"


def _dedupe_logistics_bills(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        dept_scope = str(
            row.get("_selfopDeptId")
            or row.get("departmentId")
            or row.get("department_id")
            or row.get("_selfopDeptName")
            or row.get("departmentName")
            or row.get("shopName")
            or row.get("shop")
            or ""
        ).strip()
        fee_id = str(row.get("feeId") or row.get("fee_id") or "").strip()
        bill_no = str(row.get("billNo") or row.get("bill_no") or "").strip()
        raw_code = str(row.get("billType") or row.get("bill_type") or "").strip()
        raw_label = str(row.get("billTypeLabel") or row.get("bill_type_label") or "").strip()
        bill_type = raw_label or BILL_TYPE_CODE_TO_LABEL.get(raw_code) or raw_code
        biz_no = str(row.get("bizNo") or row.get("biz_no") or "").strip()
        waybill_no = str(row.get("waybillNo") or row.get("waybill_no") or "").strip()
        doc_no = str(row.get("docNo") or row.get("doc_no") or "").strip()
        po_no = str(row.get("poNo") or row.get("po_no") or "").strip()
        product_code = str(row.get("productCode") or row.get("product_code") or "").strip()
        fee_type = str(row.get("feeType") or row.get("fee_type") or "").strip()
        biz_date = str(row.get("bizDate") or row.get("biz_date") or "").strip()
        if fee_id:
            dedupe_key = f"fee:{dept_scope}|{bill_type}|{fee_id}"
        elif bill_no or biz_no or waybill_no or doc_no or po_no:
            dedupe_key = (
                f"comp:{dept_scope}|{bill_type}|{bill_no}|{biz_no}|{waybill_no}|"
                f"{doc_no}|{po_no}|{product_code}|{fee_type}|{biz_date}"
            )
        else:
            dedupe_key = f"row:{idx}"
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append(dict(row))
    return out


def _fetch_selfop_facts_http() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    base_url = _reader_base_url("TERUISI_DJANGO_INVENTORY_READER_BASE_URL", "http://127.0.0.1:8051")
    if not base_url:
        raise FinanceApiError("库存读取服务地址配置无效，无法加载自营对账数据", code="service_unavailable", status=503)
    recon_rows: list[dict[str, Any]] = []
    bill_rows: list[dict[str, Any]] = []

    def _parse_page(op_name: str, resp: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
        if not isinstance(resp, dict):
            raise FinanceApiError(f"无法从库存读取服务获取自营 {op_name} 数据（已失败关闭）", code="service_unavailable", status=503)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise FinanceApiError(f"库存读取服务自营 {op_name} 返回结构无效（已失败关闭）", code="service_unavailable", status=503)
        items = [item for item in data["items"] if isinstance(item, dict)]
        raw_total = data.get("total", 0)
        if raw_total is None:
            total_val = 0
        elif isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0:
            raise FinanceApiError(f"库存读取服务自营 {op_name} 返回 total 无效（已失败关闭）", code="service_unavailable", status=503)
        else:
            total_val = raw_total
        return data, items, total_val

    for op, target in (("reconciliation", recon_rows), ("logistics_bills", bill_rows)):
        max_pages = 300 if op == "reconciliation" else 500
        first_resp = _internal_hmac_get_or_post(
            base_url,
            "/api/inventory/jd-self-operated",
            method="GET",
            query=urlencode({"operation": op, "page": 1, "pageSize": 100}),
            timeout=15.0,
        )
        first_data, first_items, first_total = _parse_page(op, first_resp)

        raw_depts = first_data.get("departments")
        departments: list[tuple[str, str]] = []
        seen_dept_ids: set[str] = set()
        if isinstance(raw_depts, list):
            for entry in raw_depts:
                if isinstance(entry, dict):
                    dept_id = str(entry.get("id") or "").strip()
                    if dept_id and dept_id not in seen_dept_ids:
                        seen_dept_ids.add(dept_id)
                        departments.append((dept_id, str(entry.get("name") or "").strip()))

        if not departments:
            # Branch A: no departments metadata (e.g. legacy mock fixture or zero configured departments)
            op_rows = list(first_items)
            total = first_total
            if first_items and len(op_rows) < total:
                for page in range(2, max_pages + 1):
                    resp = _internal_hmac_get_or_post(
                        base_url,
                        "/api/inventory/jd-self-operated",
                        method="GET",
                        query=urlencode({"operation": op, "page": page, "pageSize": 100}),
                        timeout=15.0,
                    )
                    _, page_items, page_total = _parse_page(op, resp)
                    total = page_total
                    if not page_items:
                        break
                    op_rows.extend(page_items)
                    if len(op_rows) >= total:
                        break
            if total > 0 and len(op_rows) < total:
                raise FinanceApiError(f"库存自营 {op} 数据超过分页上限未读完，拒绝使用截断数据算账", code="service_unavailable", status=503)
            target.extend(op_rows)
            continue

        # Branch B: iterate every self-op supplier department explicitly
        first_dept_id = str(first_data.get("departmentId") or "").strip()
        for dept_id, dept_name in departments:
            dept_rows: list[dict[str, Any]] = []
            if first_dept_id == dept_id:
                page_items = first_items
                dept_total = first_total
            else:
                resp = _internal_hmac_get_or_post(
                    base_url,
                    "/api/inventory/jd-self-operated",
                    method="GET",
                    query=urlencode({"operation": op, "departmentId": dept_id, "page": 1, "pageSize": 100}),
                    timeout=15.0,
                )
                _, page_items, dept_total = _parse_page(op, resp)
            dept_rows.extend(page_items)
            if page_items and len(dept_rows) < dept_total:
                for page in range(2, max_pages + 1):
                    resp = _internal_hmac_get_or_post(
                        base_url,
                        "/api/inventory/jd-self-operated",
                        method="GET",
                        query=urlencode({"operation": op, "departmentId": dept_id, "page": page, "pageSize": 100}),
                        timeout=15.0,
                    )
                    _, page_items, page_total = _parse_page(op, resp)
                    dept_total = page_total
                    if not page_items:
                        break
                    dept_rows.extend(page_items)
                    if len(dept_rows) >= dept_total:
                        break
            if dept_total > 0 and len(dept_rows) < dept_total:
                raise FinanceApiError(
                    f"库存自营部门 {dept_name or dept_id} 的 {op} 数据超过分页上限未读完，拒绝使用截断数据算账",
                    code="service_unavailable",
                    status=503,
                )
            for item in dept_rows:
                target.append(_attach_selfop_dept_context(item, dept_id=dept_id, dept_name=dept_name))
    return recon_rows, bill_rows


def _try_load_selfop_facts() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if getattr(settings, "DJANGO_PROCESS_ROLE", "development") in {"finance_reader", "finance_writer"}:
        return _fetch_selfop_facts_http()
    try:
        from django.db.models import Q
        from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact
    except Exception:
        return _fetch_selfop_facts_http()
    try:
        departments = list(
            JdLogisticsDepartment.objects.filter(
                Q(id__startswith="jd-selfop-")
                | Q(id__startswith="selfop_")
                | Q(
                    jdlogisticsbatch__source_kind__in=[
                        "self_operated_recon",
                        "self_operated_logistics_bill",
                    ],
                    jdlogisticsbatch__status="imported",
                )
            )
            .distinct()
            .order_by("name", "id")
        )
        recon_rows: list[dict[str, Any]] = []
        bill_rows: list[dict[str, Any]] = []
        for dept in departments:
            dept_id = str(dept.id).strip()
            dept_name = str(dept.name or "").strip()

            recon_batch = (
                JdLogisticsBatch.objects.filter(
                    department=dept, source_kind="self_operated_recon", status="imported"
                )
                .order_by("-scope_revision")
                .first()
            )
            if recon_batch is not None:
                dept_recon = list(
                    JdLogisticsFact.objects.filter(
                        department=dept, batch=recon_batch, source_kind="self_operated_recon"
                    ).values_list("data", flat=True)[:30_001]
                )
                if len(dept_recon) > 30_000:
                    raise FinanceApiError(
                        f"自营部门 {dept_name or dept_id} 对账单超过 30,000 行上限，拒绝使用截断数据算账",
                        code="service_unavailable",
                        status=503,
                    )
                for row in dept_recon:
                    if isinstance(row, dict):
                        recon_rows.append(_attach_selfop_dept_context(row, dept_id=dept_id, dept_name=dept_name))

            has_bill_batch = JdLogisticsBatch.objects.filter(
                department=dept,
                source_kind="self_operated_logistics_bill",
                status="imported",
            ).exists()
            if has_bill_batch:
                dept_bills = list(
                    JdLogisticsFact.objects.filter(
                        department=dept,
                        source_kind="self_operated_logistics_bill",
                        batch__status="imported",
                    ).values_list("data", flat=True)[:50_001]
                )
                if len(dept_bills) > 50_000:
                    raise FinanceApiError(
                        f"自营部门 {dept_name or dept_id} 物流账单超过 50,000 行上限，拒绝使用截断数据算账",
                        code="service_unavailable",
                        status=503,
                    )
                for row in dept_bills:
                    if isinstance(row, dict):
                        bill_rows.append(_attach_selfop_dept_context(row, dept_id=dept_id, dept_name=dept_name))
        return recon_rows, bill_rows
    except FinanceApiError:
        raise
    except DatabaseError as err:
        if _is_insufficient_privilege(err):
            return _fetch_selfop_facts_http()
        raise FinanceApiError("读取自营对账与物流单事实失败", code="service_unavailable", status=503) from err


def generate_selfop_rebate_reconciliation_workbook(
    *,
    selfop_recon_rows: Sequence[dict[str, Any]] | None = None,
    logistics_bill_rows: Sequence[dict[str, Any]] | None = None,
    target_months: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Generate 《自营对账 + 7 类物流单 + 扣款月返点核销表》 (XLSX).

    Enforces:
    - Strict separation between `source_doc_date` (single document occurrence date) and `deduction_month`.
    - Cross-month attribution tracking (`is_cross_month = source_doc_month != deduction_month`).
    - Strict exclusion of TC freight (`is_tc_freight_doc`) from rebate calculation.
    - Full coverage of the 7 JD self-operated logistics bill categories with dedupe.
    """
    if selfop_recon_rows is None or logistics_bill_rows is None:
        auto_recon, auto_bills = _try_load_selfop_facts()
        recon_rows = list(selfop_recon_rows) if selfop_recon_rows is not None else auto_recon
        bill_rows = list(logistics_bill_rows) if logistics_bill_rows is not None else auto_bills
    else:
        recon_rows = list(selfop_recon_rows)
        bill_rows = list(logistics_bill_rows)

    deduped_bills = _dedupe_logistics_bills(bill_rows)
    allowed_months = {str(m).strip() for m in (target_months or []) if str(m).strip()} or None

    distinct_dept_ids = {
        dept_id
        for row in (*recon_rows, *deduped_bills)
        for dept_id, _ in (_row_selfop_dept(row),)
        if dept_id
    }
    multi_dept = len(distinct_dept_ids) > 1
    name_to_depts: dict[str, dict[str, str]] = defaultdict(dict)
    for row in (*recon_rows, *deduped_bills):
        dept_id, dept_name = _row_selfop_dept(row)
        if dept_id:
            base_name = _resolve_selfop_entity_name(row, multi_dept=multi_dept)
            name_to_depts[base_name][dept_id] = dept_name
    colliding_names = {name for name, dmap in name_to_depts.items() if len(dmap) > 1}

    def _entity_name(row: dict[str, Any]) -> str:
        base_name = _resolve_selfop_entity_name(row, multi_dept=multi_dept)
        if base_name not in colliding_names:
            return base_name
        dept_id, dept_name = _row_selfop_dept(row)
        if not dept_id:
            return base_name
        dmap = name_to_depts[base_name]
        same_name_count = sum(1 for dn in dmap.values() if dn and dn == dept_name)
        if dept_name and dept_name != base_name and same_name_count == 1:
            return f"{base_name}（{dept_name}）"
        return f"{base_name}（{dept_id}）"

    covered_months: set[str] = set()
    unattributed_count = 0
    included_bill_count = 0

    summary_buckets: dict[tuple[str, str], dict[str, int]] = defaultdict(
        lambda: {
            "doc_count": 0,
            "total_doc_cents": 0,
            "rebate_eligible_cents": 0,
            "cross_month_rebate_cents": 0,
            "same_month_rebate_cents": 0,
            "tc_freight_cents": 0,
            "tc_freight_count": 0,
            "unverified_count": 0,
        }
    )

    detail_rows: list[list[Any]] = [
        [
            "单据编号",
            "店铺",
            "单据类型",
            "子类型",
            "采购单号",
            "结算单号",
            "单据日期(source_doc_date)",
            "单据所属月",
            "扣款月(deduction_month)",
            "是否跨月",
            "是否TC运费(剔除返点)",
            "是否计入返点",
            "带符号金额(元)",
            "结算状态",
            "核销状态",
        ]
    ]

    normalized_docs: list[dict[str, Any]] = []
    for row in recon_rows:
        source_doc_date = _extract_source_doc_date(row)
        source_doc_month = source_doc_date[:7] if source_doc_date else ""
        deduction_month = _extract_deduction_month(row)
        if allowed_months is not None and deduction_month not in allowed_months:
            continue
        if re.fullmatch(r"\d{4}-\d{2}", deduction_month):
            covered_months.add(deduction_month)
        else:
            unattributed_count += 1
        if re.fullmatch(r"\d{4}-\d{2}", source_doc_month):
            covered_months.add(source_doc_month)
        shop_name = _entity_name(row)
        amt_cents = (
            int(row["amountCents"])
            if "amountCents" in row and row["amountCents"] is not None
            else _to_cents(row.get("amount"), field_name="amount")
        )
        tc_excluded = is_tc_freight_doc(row)
        rebate_eligible = _is_rebate_eligible_doc(row)
        is_cross_month = bool(source_doc_month and deduction_month != "未归属扣款月" and source_doc_month != deduction_month)

        b = summary_buckets[(deduction_month, shop_name)]
        b["doc_count"] += 1
        b["total_doc_cents"] += amt_cents
        if tc_excluded:
            b["tc_freight_cents"] += amt_cents
            b["tc_freight_count"] += 1
        elif rebate_eligible:
            b["rebate_eligible_cents"] += amt_cents
            if is_cross_month:
                b["cross_month_rebate_cents"] += amt_cents
            else:
                b["same_month_rebate_cents"] += amt_cents

        settle_state = str(row.get("settlementState") or row.get("settleStatus") or "")
        verify_state = str(row.get("verifyStatus") or row.get("writeoffStatus") or "")
        if "未" in settle_state or "未" in verify_state:
            b["unverified_count"] += 1

        doc_record = {
            "docNo": str(row.get("docCode") or row.get("docId") or row.get("docNo") or ""),
            "shopName": shop_name,
            "rootType": str(row.get("rootType") or row.get("docType") or ""),
            "subType": str(row.get("subType") or row.get("docSubtype") or ""),
            "purchaseNumber": str(row.get("purchaseNumber") or row.get("poNo") or ""),
            "settlementId": str(row.get("settlementId") or row.get("settleNo") or ""),
            "sourceDocDate": source_doc_date,
            "sourceDocMonth": source_doc_month,
            "deductionMonth": deduction_month,
            "isCrossMonth": is_cross_month,
            "tcFreightExcluded": tc_excluded,
            "rebateEligible": rebate_eligible,
            "amountCents": amt_cents,
            "settlementState": settle_state,
            "verifyStatus": verify_state,
        }
        normalized_docs.append(doc_record)
        detail_rows.append([
            doc_record["docNo"],
            shop_name,
            doc_record["rootType"],
            doc_record["subType"],
            doc_record["purchaseNumber"],
            doc_record["settlementId"],
            source_doc_date or "—",
            source_doc_month or "—",
            deduction_month,
            "是(跨月)" if is_cross_month else "否(同月)",
            "是(已剔除)" if tc_excluded else "否",
            "是" if rebate_eligible else "否",
            _cents_to_yuan_float(amt_cents),
            settle_state,
            verify_state,
        ])

    # Aggregate 7 logistics bill types by (deduction_month, shop) and overall
    logistics_by_type: dict[str, dict[str, int]] = {
        btype: {"count": 0, "original_cents": 0, "discount_cents": 0, "adjust_cents": 0, "settle_cents": 0}
        for btype in SEVEN_LOGISTICS_BILL_TYPES
    }
    logistics_by_month_shop: dict[tuple[str, str], int] = defaultdict(int)
    logistics_detail_rows: list[list[Any]] = [
        [
            "账单类型",
            "店铺",
            "业务日期",
            "扣款归属月",
            "计费编号",
            "业务单号",
            "运单号",
            "原始金额(元)",
            "折扣金额(元)",
            "调账金额(元)",
            "结算金额(元)",
        ]
    ]

    for bill in deduped_bills:
        raw_code = str(bill.get("billType") or bill.get("bill_type") or "").strip()
        raw_label = str(bill.get("billTypeLabel") or bill.get("bill_type_label") or "").strip()
        btype = raw_label or BILL_TYPE_CODE_TO_LABEL.get(raw_code) or raw_code or "其他物流单"
        shop_name = _entity_name(bill)
        biz_date = str(bill.get("bizDate") or bill.get("biz_date") or "").strip()[:10]
        deduct_month = str(bill.get("deductionMonth") or bill.get("deduction_month") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}", deduct_month):
            period_end = str(bill.get("periodEnd") or bill.get("period_end") or "").strip()
            deduct_month = period_end[:7] if len(period_end) >= 7 and re.fullmatch(r"\d{4}-\d{2}", period_end[:7]) else (biz_date[:7] if len(biz_date) >= 7 else "未归属扣款月")
        if allowed_months is not None and deduct_month not in allowed_months:
            continue
        included_bill_count += 1
        if re.fullmatch(r"\d{4}-\d{2}", deduct_month):
            covered_months.add(deduct_month)
        else:
            unattributed_count += 1
        if len(biz_date) >= 7 and re.fullmatch(r"\d{4}-\d{2}", biz_date[:7]):
            covered_months.add(biz_date[:7])

        orig_c = int(bill["originalAmountCents"]) if bill.get("originalAmountCents") is not None else _to_cents(bill.get("originalAmount"), field_name="originalAmount")
        disc_c = int(bill["discountAmountCents"]) if bill.get("discountAmountCents") is not None else _to_cents(bill.get("discountAmount"), field_name="discountAmount")
        adj_c = int(bill["adjustAmountCents"]) if bill.get("adjustAmountCents") is not None else _to_cents(bill.get("adjustAmount"), field_name="adjustAmount")
        settle_c = int(bill["settleAmountCents"]) if bill.get("settleAmountCents") is not None else _to_cents(bill.get("settleAmount"), field_name="settleAmount")

        t_bucket = logistics_by_type.setdefault(
            btype,
            {"count": 0, "original_cents": 0, "discount_cents": 0, "adjust_cents": 0, "settle_cents": 0},
        )
        t_bucket["count"] += 1
        t_bucket["original_cents"] += orig_c
        t_bucket["discount_cents"] += disc_c
        t_bucket["adjust_cents"] += adj_c
        t_bucket["settle_cents"] += settle_c
        logistics_by_month_shop[(deduct_month, shop_name)] += settle_c

        # Ensure (deduct_month, shop_name) appears in summary even if only logistics bills exist
        _ = summary_buckets[(deduct_month, shop_name)]

        logistics_detail_rows.append([
            btype,
            shop_name,
            biz_date or "—",
            deduct_month,
            str(bill.get("feeId") or bill.get("fee_id") or ""),
            str(bill.get("bizNo") or bill.get("biz_no") or ""),
            str(bill.get("waybillNo") or bill.get("waybill_no") or ""),
            _cents_to_yuan_float(orig_c),
            _cents_to_yuan_float(disc_c),
            _cents_to_yuan_float(adj_c),
            _cents_to_yuan_float(settle_c),
        ])

    summary_rows: list[list[Any]] = [
        [
            "扣款月(deduction_month)",
            "店铺",
            "对账单据数",
            "对账单据总净额(元)",
            "返点核销合格净额_不含TC运费(元)",
            "其中跨月单据返点净额(元)",
            "其中同月单据返点净额(元)",
            "TC运费金额_已剔除不计返点(元)",
            "7类物流单结算净额(元)",
            "未核销/未结算单据数",
            "核销状态",
        ]
    ]
    summary_records: list[dict[str, Any]] = []
    for (deduct_month, shop_name) in sorted(summary_buckets.keys()):
        b = summary_buckets[(deduct_month, shop_name)]
        log_cents = logistics_by_month_shop.get((deduct_month, shop_name), 0)
        status_label = "已全部核销" if b["unverified_count"] == 0 and b["doc_count"] > 0 else ("待核销" if b["unverified_count"] > 0 else "仅物流单")
        summary_records.append({
            "deductionMonth": deduct_month,
            "shopName": shop_name,
            "docCount": b["doc_count"],
            "totalDocCents": b["total_doc_cents"],
            "rebateEligibleCents": b["rebate_eligible_cents"],
            "crossMonthRebateCents": b["cross_month_rebate_cents"],
            "sameMonthRebateCents": b["same_month_rebate_cents"],
            "tcFreightCents": b["tc_freight_cents"],
            "tcFreightCount": b["tc_freight_count"],
            "logisticsSettleCents": log_cents,
            "unverifiedCount": b["unverified_count"],
            "status": status_label,
        })
        summary_rows.append([
            deduct_month,
            shop_name,
            b["doc_count"],
            _cents_to_yuan_float(b["total_doc_cents"]),
            _cents_to_yuan_float(b["rebate_eligible_cents"]),
            _cents_to_yuan_float(b["cross_month_rebate_cents"]),
            _cents_to_yuan_float(b["same_month_rebate_cents"]),
            _cents_to_yuan_float(b["tc_freight_cents"]),
            _cents_to_yuan_float(log_cents),
            b["unverified_count"],
            status_label,
        ])

    logistics_summary_rows: list[list[Any]] = [
        ["物流账单类型", "笔数", "原始金额(元)", "折扣金额(元)", "调账金额(元)", "结算金额(元)"]
    ]
    logistics_summary_records: list[dict[str, Any]] = []
    for btype in [*SEVEN_LOGISTICS_BILL_TYPES, *sorted(set(logistics_by_type) - set(SEVEN_LOGISTICS_BILL_TYPES))]:
        tb = logistics_by_type[btype]
        logistics_summary_records.append({
            "billType": btype,
            "count": tb["count"],
            "originalCents": tb["original_cents"],
            "discountCents": tb["discount_cents"],
            "adjustCents": tb["adjust_cents"],
            "settleCents": tb["settle_cents"],
        })
        logistics_summary_rows.append([
            btype,
            tb["count"],
            _cents_to_yuan_float(tb["original_cents"]),
            _cents_to_yuan_float(tb["discount_cents"]),
            _cents_to_yuan_float(tb["adjust_cents"]),
            _cents_to_yuan_float(tb["settle_cents"]),
        ])

    if covered_months:
        min_m, max_m = min(covered_months), max(covered_months)
        covered_month_range = [min_m, max_m]
        coverage_period_text = f"单据覆盖期间：{min_m} 至 {max_m}（跨月全期间滚动核销）"
        if unattributed_count > 0:
            coverage_period_text += f"；其中未归属扣款月单据 {unattributed_count} 笔"
    elif not normalized_docs and included_bill_count == 0:
        covered_month_range = []
        coverage_period_text = "单据覆盖期间：暂无已入库自营对账或物流账单单据（跨月全期间滚动核销）"
    else:
        covered_month_range = []
        coverage_period_text = f"单据覆盖期间：未归属月份单据共 {unattributed_count} 笔（跨月全期间滚动核销）"

    banner_row = [
        f"《自营对账 + 7 类物流单 + 扣款月返点核销表》 | {coverage_period_text} | 口径：严格区分单据发生日与扣款月，保留全期间跨月单据，TC运费已剔除不计返点"
    ]

    xlsx_bytes = build_xlsx_workbook(
        [
            ("扣款月返点核销汇总", [banner_row, *summary_rows]),
            ("自营对账明细_单据日vs扣款月", [banner_row, *detail_rows]),
            ("7类物流单汇总", [banner_row, *logistics_summary_rows]),
            ("7类物流单明细", [banner_row, *logistics_detail_rows]),
        ],
        header_row_count=2,
    )
    months_seen = sorted({r["deductionMonth"] for r in summary_records if r["deductionMonth"] != "未归属扣款月"})
    label = months_seen[0] if len(months_seen) == 1 else (f"{months_seen[0]}_{months_seen[-1]}" if months_seen else "all")
    return {
        "fileName": f"自营对账_7类物流单_扣款月返点核销表_{label}.xlsx",
        "mimeType": XLSX_MIME,
        "sha256": hashlib.sha256(xlsx_bytes).hexdigest(),
        "fileSizeBytes": len(xlsx_bytes),
        "xlsxBytes": xlsx_bytes,
        "deductionMonths": months_seen,
        "coveredMonthRange": covered_month_range,
        "coveragePeriodText": coverage_period_text,
        "summary": summary_records,
        "docs": normalized_docs,
        "logisticsByType": logistics_summary_records,
    }


def generate_post_import_reconciliations(
    months: Sequence[str],
    *,
    erp_shop_rows: Sequence[dict[str, Any]] | None = None,
    kingdee_rebates: Sequence[dict[str, Any]] | None = None,
    selfop_recon_rows: Sequence[dict[str, Any]] | None = None,
    logistics_bill_rows: Sequence[dict[str, Any]] | None = None,
    include_base64: bool = True,
) -> dict[str, Any]:
    """Generate both post-import reconciliation XLSX workbooks and return bounded metadata (+ optional base64)."""
    import base64

    fin_vs_erp = generate_finance_vs_erp_diff_workbook(
        months,
        erp_shop_rows=erp_shop_rows,
        kingdee_rebates=kingdee_rebates,
    )
    selfop_rebate = generate_selfop_rebate_reconciliation_workbook(
        selfop_recon_rows=selfop_recon_rows,
        logistics_bill_rows=logistics_bill_rows,
    )

    def _pack(doc: dict[str, Any]) -> dict[str, Any]:
        raw: bytes = doc["xlsxBytes"]
        out = {
            "fileName": doc["fileName"],
            "mimeType": doc["mimeType"],
            "sha256": doc["sha256"],
            "fileSizeBytes": doc["fileSizeBytes"],
        }
        if include_base64:
            out["contentBase64"] = base64.b64encode(raw).decode("ascii")
        return out

    return {
        "financeVsErpDiff": {
            **_pack(fin_vs_erp),
            "months": fin_vs_erp["months"],
            "summary": fin_vs_erp["summary"],
            "rowCount": len(fin_vs_erp["rows"]),
        },
        "selfopRebateReconciliation": {
            **_pack(selfop_rebate),
            "deductionMonths": selfop_rebate["deductionMonths"],
            "coveredMonthRange": selfop_rebate["coveredMonthRange"],
            "coveragePeriodText": selfop_rebate["coveragePeriodText"],
            "summary": selfop_rebate["summary"],
            "docCount": len(selfop_rebate["docs"]),
            "logisticsTypeCount": len(selfop_rebate["logisticsByType"]),
        },
    }
