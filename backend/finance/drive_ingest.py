"""DingTalk Drive polling, dry-run precheck, and 4-char confirmed finance workbook ingest.

Security & domain boundaries:
- Talks only to loopback DWS bridge (`TERUISI_DWS_BRIDGE_URL`, 127.0.0.1/localhost) via HMAC-SHA256.
- `dry_run_workbook_bytes` and `poll_drive_folder` perform ZERO database writes.
- `confirm_drive_import` validates SHA-256 digest continuity before committing and triggers
  post-import reconciliation workbook generation.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
import hashlib
import hmac
import io
import json
import math
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlparse
import uuid
import xml.etree.ElementTree as ET
import zipfile

from django.conf import settings
from django.db import DatabaseError

from .errors import FinanceApiError
from .import_service import import_finance_payload, removed_scope_check, validate_import_payload
from .models import FinanceImportBatch
from .reconcile_service import generate_post_import_reconciliations


MAX_WORKBOOK_BYTES = 8 * 1024 * 1024
MAX_ZIP_ENTRIES = 250
MAX_ZIP_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_XML_MEMBER_BYTES = 8 * 1024 * 1024
MAX_ROWS_PER_SHEET = 25_000
MAX_POLL_FILES = 25
MAX_DRAFT_SUMMARY = 800

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
_DOCTYPE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_COL_CELL_RE = re.compile(r"^([A-Za-z]+)(\d+)$")

_MAIN_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

_SUMMARY_METRIC_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^一①.*销售额"), "gross_sales"),
    (re.compile(r"^一②.*退货金额"), "return_amount"),
    (re.compile(r"^一③.*实际销售金额"), "net_sales"),
    (re.compile(r"^二①.*发货总成本"), "shipping_cost"),
    (re.compile(r"^二②.*退货退回成本"), "return_cost"),
    (re.compile(r"^二③.*包材"), "packaging_cost"),
    (re.compile(r"^二④.*实际发货成本"), "net_cost"),
    (re.compile(r"^三①.*其他业务收入"), "other_income"),
    (re.compile(r"^四①.*大毛利"), "gross_profit"),
    (re.compile(r"^四②.*大毛利率"), "gross_margin"),
    (re.compile(r"^六①.*销售费用合计"), "selling_expense_total"),
    (re.compile(r"^六②.*销售费用.*运营费"), "operation_expense"),
    (re.compile(r"^六③.*销售费用.*工资"), "salary_expense"),
    (re.compile(r"^六④.*小毛利"), "small_profit"),
    (re.compile(r"^六⑤.*小毛利率"), "small_margin"),
    (re.compile(r"^七①.*其他费用合计"), "other_expense_total"),
    (re.compile(r"^七①.*仓库租金"), "warehouse_rent"),
    (re.compile(r"^七②.*管理费用"), "management_expense"),
    (re.compile(r"^七③.*管理部.*工资"), "management_salary"),
    (re.compile(r"^七④.*财务费用"), "finance_expense"),
    (re.compile(r"^七⑤.*税费"), "tax_expense"),
    (re.compile(r"^八.*营业外收入"), "non_operating_income"),
    (re.compile(r"^九.*其他业务支出"), "other_business_expense"),
    (re.compile(r"^十.*利[润潤]"), "profit"),
    (re.compile(r"^利润率"), "profit_margin"),
]


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_ORIG_URLOPEN = urllib.request.urlopen


def _loopback_urlopen(req: urllib.request.Request, *, timeout: float):
    current = urllib.request.urlopen
    if current is not _ORIG_URLOPEN or getattr(current, "__module__", "").startswith("unittest.mock"):
        return current(req, timeout=timeout)
    return _NO_PROXY_OPENER.open(req, timeout=timeout)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _validate_loopback_url(url: str, *, label: str = "DWS 桥") -> str:
    raw = (url or "").strip()
    if not raw:
        raise FinanceApiError(f"{label}未配置", code="service_unavailable", status=503)
    parsed = urlparse(raw)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ALLOWED_LOOPBACK_HOSTS:
        raise FinanceApiError(f"{label}仅允许绑定本机回环地址", code="invalid_request", status=400)
    return raw.rstrip("/")


class DriveBridgeClient:
    """Loopback HMAC-SHA256 client for 5792 dws_local_bridge Drive endpoints."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        secret: str | None = None,
        opener: Callable[[urllib.request.Request, float], bytes] | None = None,
    ) -> None:
        self.base_url = _validate_loopback_url(
            base_url if base_url is not None else os.environ.get("TERUISI_DWS_BRIDGE_URL", ""),
            label="宿主机 DWS 桥（TERUISI_DWS_BRIDGE_URL）",
        )
        self.secret = (
            secret if secret is not None else os.environ.get("TERUISI_DWS_BRIDGE_SECRET", "")
        ).strip()
        if len(self.secret.encode("utf-8")) < 16:
            raise FinanceApiError(
                "DWS 桥签名密钥未配置或长度不足", code="service_unavailable", status=503
            )
        self._opener = opener

    def _post(self, path: str, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
        body_bytes = _canonical_json(payload).encode("utf-8")
        ts = str(int(time.time()))
        msg = ts.encode("utf-8") + b"\n" + body_bytes
        sig = hmac.new(self.secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body_bytes,
            method="POST",
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
                "X-Teruisi-Timestamp": ts,
                "X-Teruisi-Signature": sig,
            },
        )
        try:
            if self._opener is not None:
                raw = self._opener(req, timeout)
            else:
                with _loopback_urlopen(req, timeout=timeout) as resp:
                    raw = resp.read(24 * 1024 * 1024)
            parsed = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as err:
            detail = err.read(2048).decode("utf-8", errors="replace")[:300]
            raise FinanceApiError(
                f"DWS 桥请求失败（HTTP {err.code}）：{detail}",
                code="dws_bridge_error",
                status=502 if err.code >= 500 else 422,
            ) from err
        except FinanceApiError:
            raise
        except Exception as err:
            raise FinanceApiError(
                f"无法连接宿主机 DWS 桥：{err}",
                code="service_unavailable",
                status=503,
            ) from err
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            msg_text = str((parsed or {}).get("message") or (parsed or {}).get("error") or "DWS 桥返回异常")
            raise FinanceApiError(msg_text, code="dws_bridge_error", status=422)
        return parsed

    def list_folder(
        self,
        *,
        folder_id: str = "",
        query: str = "",
        limit: int = 30,
        cursor: str = "",
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": max(1, min(50, int(limit)))}
        if folder_id:
            params["folder"] = folder_id
        if query:
            params["query"] = query
        if cursor:
            params["cursor"] = cursor
        res = self._post("/drive/list", params, timeout=30.0)
        items = res.get("items")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
        return []

    def download_file(self, node_id: str, *, max_bytes: int = MAX_WORKBOOK_BYTES) -> dict[str, Any]:
        res = self._post(
            "/drive/download",
            {"nodeId": node_id, "maxBytes": max_bytes},
            timeout=65.0,
        )
        result = res.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("contentBase64"), str):
            raise FinanceApiError("DWS 桥下载返回缺少文件内容", code="dws_bridge_error", status=502)
        raw = base64.b64decode(result["contentBase64"], validate=True)
        if not raw or len(raw) > max_bytes:
            raise FinanceApiError("下载的钉盘文件为空或超过 8 MiB 上限", code="payload_too_large", status=413)
        expected_sha = str(result.get("sha256") or "").lower()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if expected_sha and expected_sha != actual_sha:
            raise FinanceApiError("下载的钉盘文件 SHA-256 校验不一致", code="file_digest_mismatch", status=409)
        return {
            "nodeId": str(result.get("nodeId") or node_id),
            "fileName": str(result.get("name") or f"{node_id}.xlsx"),
            "extension": str(result.get("extension") or ""),
            "bytes": raw,
            "sha256": actual_sha,
            "fileSizeBytes": len(raw),
            "modifyTimeIso": result.get("modifyTimeIso"),
        }


def _safe_zip_open(raw: bytes) -> zipfile.ZipFile:
    if not raw.startswith(b"PK\x03\x04"):
        raise FinanceApiError("文件不是有效的 .xlsx 工作簿（ZIP 签名无效）", code="invalid_excel_signature", status=422)
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), "r")
    except zipfile.BadZipFile as err:
        raise FinanceApiError("工作簿压缩包损坏，无法解析", code="invalid_excel_archive", status=422) from err
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES:
        zf.close()
        raise FinanceApiError("工作簿内部条目数超过安全上限", code="payload_too_large", status=413)
    total_uncompressed = 0
    for info in infos:
        name = info.filename
        if name.startswith("/") or ".." in Path(name).parts:
            zf.close()
            raise FinanceApiError("工作簿包含不安全路径", code="invalid_excel_archive", status=422)
        if info.file_size < 0 or info.file_size > MAX_XML_MEMBER_BYTES:
            zf.close()
            raise FinanceApiError("工作簿单表体积超过安全上限", code="payload_too_large", status=413)
        total_uncompressed += max(0, info.file_size)
        if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            zf.close()
            raise FinanceApiError("工作簿解压体积超过安全上限", code="payload_too_large", status=413)
    return zf


def _parse_safe_xml(data: bytes) -> ET.Element:
    if len(data) > MAX_XML_MEMBER_BYTES:
        raise FinanceApiError("工作簿 XML 内容超过安全上限", code="payload_too_large", status=413)
    if _DOCTYPE_RE.search(data[:4096]):
        raise FinanceApiError("工作簿包含禁止的 XML 实体声明", code="invalid_excel_xml", status=422)
    try:
        return ET.fromstring(data)
    except ET.ParseError as err:
        raise FinanceApiError("工作簿 XML 结构损坏", code="invalid_excel_xml", status=422) from err


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _read_xlsx_sheets(raw: bytes) -> list[dict[str, Any]]:
    """Read all sheets from an XLSX file as dense rows + cell metadata (formula presence)."""
    if len(raw) > MAX_WORKBOOK_BYTES:
        raise FinanceApiError("工作簿大小超过 8 MiB 上限", code="payload_too_large", status=413)
    sheets_out: list[dict[str, Any]] = []
    with _safe_zip_open(raw) as zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            raise FinanceApiError("XLSX 缺少 xl/workbook.xml", code="invalid_excel_archive", status=422)

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _parse_safe_xml(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.findall(f"{_MAIN_NS}si"):
                shared_strings.append("".join(t.text or "" for t in si.iter(f"{_MAIN_NS}t")))

        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = _parse_safe_xml(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root.findall(f"{_PKG_REL_NS}Relationship"):
                rid = rel.attrib.get("Id", "")
                target = rel.attrib.get("Target", "").lstrip("/")
                if rid and target:
                    rels_map[rid] = target if target.startswith("xl/") else f"xl/{target}"

        wb_root = _parse_safe_xml(zf.read("xl/workbook.xml"))
        sheet_nodes = wb_root.findall(f".//{_MAIN_NS}sheet")
        for s_idx, sheet_el in enumerate(sheet_nodes, start=1):
            sheet_name = (sheet_el.attrib.get("name") or f"Sheet{s_idx}").strip()
            rid = sheet_el.attrib.get(f"{_REL_NS}id", "")
            target = rels_map.get(rid) or f"xl/worksheets/sheet{s_idx}.xml"
            if target not in names:
                continue
            ws_root = _parse_safe_xml(zf.read(target))
            row_els = ws_root.findall(f".//{_MAIN_NS}sheetData/{_MAIN_NS}row")
            if len(row_els) > MAX_ROWS_PER_SHEET:
                raise FinanceApiError(
                    f"工作表“{sheet_name}”超过 {MAX_ROWS_PER_SHEET} 行上限",
                    code="payload_too_large",
                    status=413,
                )
            rows_map: dict[int, dict[int, Any]] = {}
            formulas_map: dict[tuple[int, int], str] = {}
            max_row_idx = -1
            max_col_idx = -1
            for fallback_r_idx, r_el in enumerate(row_els):
                r_attr = r_el.attrib.get("r", "")
                row_idx = (int(r_attr) - 1) if r_attr.isdigit() else fallback_r_idx
                row_cells = rows_map.setdefault(row_idx, {})
                for fallback_c_idx, c_el in enumerate(r_el.findall(f"{_MAIN_NS}c")):
                    ref = c_el.attrib.get("r", "")
                    m_ref = _COL_CELL_RE.match(ref)
                    if m_ref:
                        col_idx = _col_letters_to_idx(m_ref.group(1))
                        row_idx = int(m_ref.group(2)) - 1
                        row_cells = rows_map.setdefault(row_idx, {})
                    else:
                        col_idx = fallback_c_idx
                    max_row_idx = max(max_row_idx, row_idx)
                    max_col_idx = max(max_col_idx, col_idx)

                    f_el = c_el.find(f"{_MAIN_NS}f")
                    if f_el is not None and (f_el.text or "").strip():
                        formulas_map[(row_idx, col_idx)] = (f_el.text or "").strip()

                    ctype = c_el.attrib.get("t", "")
                    val: Any = None
                    if ctype == "s":
                        v_el = c_el.find(f"{_MAIN_NS}v")
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            si_idx = int(v_el.text)
                            if 0 <= si_idx < len(shared_strings):
                                val = shared_strings[si_idx]
                    elif ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.iter(f"{_MAIN_NS}t"))
                    elif ctype == "b":
                        v_el = c_el.find(f"{_MAIN_NS}v")
                        val = (v_el is not None and v_el.text == "1")
                    elif ctype == "str":
                        v_el = c_el.find(f"{_MAIN_NS}v")
                        val = "" if v_el is None or v_el.text is None else v_el.text
                    else:
                        v_el = c_el.find(f"{_MAIN_NS}v")
                        if v_el is not None and v_el.text is not None:
                            text_v = v_el.text.strip()
                            try:
                                num = float(text_v)
                                val = int(num) if num.is_integer() else num
                            except ValueError:
                                val = text_v
                    row_cells[col_idx] = val

            dense: list[list[Any]] = []
            for r_i in range(max_row_idx + 1):
                rc = rows_map.get(r_i, {})
                dense.append([rc.get(c_i) for c_i in range(max_col_idx + 1)])
            sheets_out.append({
                "name": sheet_name,
                "rows": dense,
                "formulas": formulas_map,
            })
    return sheets_out


def _clean_text(val: Any) -> str:
    return ("" if val is None else str(val)).replace("\r", "").strip()


def _canonical_subject(val: Any) -> str:
    return re.sub(r"[\s\u3000]+", "", _clean_text(val))


def _scope_identity(val: str) -> str:
    return re.sub(r"[\s\u3000]+", "", val).lower()


def _parse_numeric(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    if not isinstance(val, str):
        return None
    norm = val.strip().replace(",", "")
    if not norm:
        return None
    percent = norm.endswith("%")
    if percent:
        norm = norm[:-1].strip()
    try:
        parsed = float(norm)
    except ValueError:
        return None
    if not math.isfinite(parsed):
        return None
    return parsed / 100.0 if percent else parsed


def _parse_month_sheet_key(sheet_name: str, title_cell: Any) -> str | None:
    m_sheet = re.fullmatch(r"(\d{2}|20\d{2})[.\-/年](\d{1,2})(?:月)?", sheet_name.strip())
    if not m_sheet:
        return None
    m_title = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", _clean_text(title_cell))
    raw_year = int(m_title.group(1) if m_title else m_sheet.group(1))
    year = 2000 + raw_year if raw_year < 100 else raw_year
    month = int(m_title.group(2) if m_title else m_sheet.group(2))
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        return None
    return f"{year:04d}-{month:02d}"


def _summary_metric_key(subject_name: str) -> str:
    for pattern, key in _SUMMARY_METRIC_RULES:
        if pattern.match(subject_name):
            return key
    return f"dynamic:{subject_name}"


def _value_type_for_summary(subject_name: str, raw_val: Any) -> str:
    if re.search(r"率|占比", subject_name):
        return "rate"
    if re.search(r"时间|日期", subject_name):
        return "text"
    return "text" if _parse_numeric(raw_val) is None else "amount"


def _to_stored_value(raw_val: Any, value_type: str) -> dict[str, Any]:
    num = _parse_numeric(raw_val)
    return {
        "amountCents": int(round(num * 100)) if (value_type == "amount" and num is not None) else None,
        "rateBps": int(round(num * 10_000)) if (value_type == "rate" and num is not None) else None,
        "rawValue": _clean_text(raw_val),
    }


def _parse_monthly_finance_sheets(
    sheets: list[dict[str, Any]],
    *,
    file_name: str,
    file_size_bytes: int,
    raw_file_hash: str,
) -> dict[str, Any]:
    warnings: list[dict[str, Any]] = []
    months_map: dict[str, dict[str, Any]] = {}

    for sheet in sheets:
        sheet_name = str(sheet["name"])
        rows: list[list[Any]] = sheet["rows"]
        if len(rows) > 5000:
            raise FinanceApiError(f"工作表“{sheet_name}”超过 5000 行上限", code="payload_too_large", status=413)
        title_cell = rows[0][0] if rows and rows[0] else None
        month = _parse_month_sheet_key(sheet_name, title_cell)
        if not month:
            continue
        kingdee_idx = next(
            (idx for idx, r in enumerate(rows) if r and _canonical_subject(r[0]) == "金蝶科目名称"),
            -1,
        )
        if kingdee_idx < 4:
            warnings.append({
                "sheet": sheet_name,
                "month": month,
                "code": "MISSING_KINGDEE_HEADER",
                "message": "未找到“金蝶科目名称”明细区",
            })
            continue

        title_row = rows[0] if len(rows) > 0 else []
        group_row = rows[1] if len(rows) > 1 else []
        shop_row = rows[2] if len(rows) > 2 else []
        max_cols = max(len(title_row), len(group_row), len(shop_row))
        business_name = (_canonical_subject(title_row[1]) if len(title_row) > 1 else "") or "事业部汇总"
        dimensions: list[dict[str, Any]] = [{
            "columnIndex": 1,
            "scopeKey": f"business:{_scope_identity(business_name)}",
            "scopeType": "business",
            "scopeName": business_name,
            "groupName": "",
        }]
        current_group = ""
        for col_idx in range(2, max_cols):
            raw_group = _canonical_subject(group_row[col_idx]) if col_idx < len(group_row) else ""
            if raw_group:
                current_group = raw_group
            raw_shop = _canonical_subject(shop_row[col_idx]) if col_idx < len(shop_row) else ""
            if not raw_shop:
                continue
            is_group = raw_shop == "组汇总"
            scope_name = (current_group or f"第{col_idx + 1}列组汇总") if is_group else raw_shop
            dimensions.append({
                "columnIndex": col_idx,
                "scopeKey": f"{'group' if is_group else 'shop'}:{_scope_identity(scope_name)}",
                "scopeType": "group" if is_group else "shop",
                "scopeName": scope_name,
                "groupName": current_group,
            })
        if len(dimensions) < 2:
            warnings.append({
                "sheet": sheet_name,
                "month": month,
                "code": "MISSING_SHOP_HEADER",
                "message": "未识别到店铺列",
            })
            continue

        raw_lines: list[dict[str, Any]] = []
        for r_idx in range(1, kingdee_idx):
            row = rows[r_idx]
            subject_name = _canonical_subject(row[0]) if row else ""
            if not subject_name:
                continue
            metric_key = _summary_metric_key(subject_name)
            for dim in dimensions:
                c_idx = dim["columnIndex"]
                raw_val = row[c_idx] if c_idx < len(row) else None
                if raw_val is None or raw_val == "":
                    continue
                vtype = _value_type_for_summary(subject_name, raw_val)
                stored = _to_stored_value(raw_val, vtype)
                raw_lines.append({
                    "month": month,
                    "section": "summary",
                    "metricKey": metric_key,
                    "subjectName": subject_name,
                    "scopeKey": dim["scopeKey"],
                    "scopeType": dim["scopeType"],
                    "scopeName": dim["scopeName"],
                    "groupName": dim["groupName"],
                    "valueType": vtype,
                    **stored,
                    "sourceRowCount": 1,
                    "sortOrder": r_idx + 1,
                    "isTotal": "合计" in subject_name,
                })

        for r_idx in range(kingdee_idx + 1, len(rows)):
            row = rows[r_idx]
            subject_name = _canonical_subject(row[0]) if row else ""
            if not subject_name:
                continue
            for dim in dimensions:
                c_idx = dim["columnIndex"]
                raw_val = row[c_idx] if c_idx < len(row) else None
                num = _parse_numeric(raw_val)
                if num is None:
                    continue
                stored = _to_stored_value(num, "amount")
                raw_lines.append({
                    "month": month,
                    "section": "kingdee",
                    "metricKey": "selling_expense_total" if subject_name == "销售费用" else f"subject:{subject_name}",
                    "subjectName": subject_name,
                    "scopeKey": dim["scopeKey"],
                    "scopeType": dim["scopeType"],
                    "scopeName": dim["scopeName"],
                    "groupName": dim["groupName"],
                    "valueType": "amount",
                    **stored,
                    "sourceRowCount": 1,
                    "sortOrder": r_idx + 1,
                    "isTotal": subject_name == "销售费用",
                })

        # Aggregate duplicate (section, scopeKey, subjectName)
        agg: dict[tuple[str, str, str], dict[str, Any]] = {}
        for line in raw_lines:
            key = (line["section"], line["scopeKey"], line["subjectName"])
            cur = agg.get(key)
            if cur is None:
                agg[key] = dict(line)
                continue
            if line["amountCents"] is not None:
                cur["amountCents"] = (cur["amountCents"] or 0) + line["amountCents"]
            if line["rateBps"] is not None:
                cur["rateBps"] = (cur["rateBps"] or 0) + line["rateBps"]
            cur["sourceRowCount"] += line["sourceRowCount"]
            cur["sortOrder"] = min(cur["sortOrder"], line["sortOrder"])
            cur["isTotal"] = cur["isTotal"] or line["isTotal"]

        lines = sorted(
            agg.values(),
            key=lambda x: (x["section"], x["sortOrder"], x["scopeType"], x["scopeName"]),
        )

        # Recalculate kingdee "销售费用" parent total from children and emit mismatch warnings
        by_scope: dict[str, list[dict[str, Any]]] = {}
        for line in lines:
            if line["section"] == "kingdee":
                by_scope.setdefault(line["scopeKey"], []).append(line)
        for scope_lines in by_scope.values():
            total_line = next((ln for ln in scope_lines if ln["subjectName"] == "销售费用"), None)
            if not total_line:
                continue
            detail_total = sum(
                int(ln["amountCents"] or 0)
                for ln in scope_lines
                if str(ln["subjectName"]).startswith("销售费用_") and not ln["isTotal"]
            )
            ref = int(total_line["amountCents"] or 0)
            tolerance = max(100, int(round(abs(ref) * 0.005)))
            if total_line["amountCents"] is not None and abs(ref - detail_total) > tolerance:
                warnings.append({
                    "sheet": sheet_name,
                    "month": month,
                    "code": "KINGDEE_DETAIL_MISMATCH",
                    "message": f"{total_line['scopeName']}的销售费用总额与明细合计相差¥{abs(ref - detail_total) / 100:.2f}",
                })
            total_line["amountCents"] = detail_total
            total_line["rawValue"] = str(detail_total / 100)

        if month in months_map:
            warnings.append({
                "sheet": sheet_name,
                "month": month,
                "code": "DUPLICATE_MONTH_SHEET",
                "message": f"工作簿内月份 {month} 重复，已保留第一个有效工作表",
            })
            continue

        months_map[month] = {
            "month": month,
            "sheetName": sheet_name,
            "businessName": business_name,
            "shopCount": len({d["scopeName"] for d in dimensions if d["scopeType"] == "shop"}),
            "subjectCount": len({ln["subjectName"] for ln in lines if ln["section"] == "kingdee"}),
            "lines": lines,
        }

    if not months_map:
        return {
            "valid": False,
            "workbookKind": "monthly_finance",
            "errors": [{"code": "NO_FINANCE_MONTHS", "message": "未识别到有效月度财报工作表"}],
            "warnings": warnings,
        }

    sorted_months = [months_map[k] for k in sorted(months_map)]
    candidate = {
        "schemaVersion": "finance-normalized-v1",
        "disposition": "prepared",
        "fileName": file_name,
        "fileSizeBytes": file_size_bytes,
        "rawFileHash": raw_file_hash,
        "sourceSheetCount": len(sheets),
        "months": sorted_months,
        "warnings": warnings[:300],
    }
    try:
        validated = validate_import_payload(candidate)
    except FinanceApiError as err:
        return {
            "valid": False,
            "workbookKind": "monthly_finance",
            "errors": [{"code": err.code, "message": str(err)}],
            "warnings": warnings,
        }

    total_rows = sum(len(m["lines"]) for m in validated["months"])  # type: ignore[index]
    total_net_sales = sum(
        int(ln["amountCents"] or 0)
        for m in validated["months"]  # type: ignore[index]
        for ln in m["lines"]
        if ln["scopeType"] == "business" and ln["section"] == "summary" and ln["metricKey"] == "net_sales"
    )
    content_digest = hashlib.sha256(_canonical_json(validated["months"]).encode("utf-8")).hexdigest()
    return {
        "valid": True,
        "workbookKind": "monthly_finance",
        "normalizedPayload": validated,
        "contentDigest": content_digest,
        "warnings": validated["warnings"],
        "errors": [],
        "dryRunSummary": {
            "months": [m["month"] for m in validated["months"]],  # type: ignore[index]
            "monthCount": len(validated["months"]),  # type: ignore[index]
            "rowCount": total_rows,
            "shopCount": max(int(m["shopCount"]) for m in validated["months"]),  # type: ignore[index]
            "totalNetSalesCents": total_net_sales,
            "warningCount": len(validated["warnings"]),  # type: ignore[index]
        },
    }


def _parse_shipping_rate_sheet(
    sheet: dict[str, Any],
    *,
    file_name: str,
    file_size_bytes: int,
    raw_file_hash: str,
) -> dict[str, Any]:
    rows: list[list[Any]] = sheet["rows"]
    formulas: dict[tuple[int, int], str] = sheet.get("formulas") or {}
    # Expected headers: B1="代码"(idx 1), M1="实际金额"(idx 12), Z1="合计快递费"(idx 25), AA1="快递费占比"(idx 26)
    header = rows[0] if rows else []
    expected_headers = [(1, "B", "代码"), (12, "M", "实际金额"), (25, "Z", "合计快递费"), (26, "AA", "快递费占比")]
    errors: list[dict[str, Any]] = []
    for col_idx, col_letter, expected in expected_headers:
        actual = _clean_text(header[col_idx]) if col_idx < len(header) else ""
        if actual != expected:
            errors.append({
                "code": "INVALID_SHEET_HEADERS",
                "row": 1,
                "message": f"SKU累计!{col_letter}1 必须为“{expected}”，当前为“{actual or '空'}”",
            })
    if errors:
        return {"valid": False, "workbookKind": "shipping_rate", "errors": errors, "warnings": []}

    candidates: dict[str, dict[str, Any]] = {}
    seen_counts: dict[str, int] = {}
    source_row_count = 0

    for r_idx in range(1, len(rows)):
        row = rows[r_idx]
        row_num = r_idx + 1
        code = _clean_text(row[1]) if len(row) > 1 else ""
        if not code:
            continue
        actual_amt = _parse_numeric(row[12] if len(row) > 12 else None)
        shipping_fee = _parse_numeric(row[25] if len(row) > 25 else None)
        cached_rate = _parse_numeric(row[26] if len(row) > 26 else None)
        if code == "代码" and actual_amt is None and shipping_fee is None and cached_rate is None:
            continue
        source_row_count += 1
        if len(code) > 200:
            errors.append({"code": "PRODUCT_CODE_TOO_LONG", "row": row_num, "message": "规格代码超过 200 个字符"})
            continue
        seen_counts[code] = seen_counts.get(code, 0) + 1
        complete = actual_amt is not None and shipping_fee is not None and cached_rate is not None
        shipping_rate: float | None = None
        if complete:
            shipping_rate = 0.0 if actual_amt == 0 else (shipping_fee / actual_amt)  # type: ignore[operator]
            if not math.isfinite(shipping_rate) or abs(shipping_rate - cached_rate) > 1e-9:  # type: ignore[operator]
                errors.append({
                    "code": "STALE_OR_INVALID_RATE",
                    "row": row_num,
                    "message": f"规格 {code} 的快递费占比与“合计快递费 ÷ 实际金额”不一致",
                })
                continue
            if shipping_rate == 0:
                shipping_rate = 0.0
        cand = {
            "productCode": code,
            "sourceRowNumber": row_num,
            "shippingRate": shipping_rate,
            "complete": complete,
            "hasFormula": (r_idx, 26) in formulas,
        }
        prev = candidates.get(code)
        if prev is None or (not prev["complete"] and complete):
            candidates[code] = cand
        elif prev["complete"] and complete and abs(prev["shippingRate"] - shipping_rate) > 1e-9:  # type: ignore[operator]
            errors.append({
                "code": "CONFLICTING_DUPLICATE_PRODUCT_CODE",
                "row": row_num,
                "message": f"规格代码 {code} 的重复行存在不同快递费率",
            })

    for cand in candidates.values():
        if not cand["complete"] or cand["shippingRate"] is None:
            errors.append({
                "code": "MISSING_RATE_VALUES",
                "row": cand["sourceRowNumber"],
                "message": f"规格 {cand['productCode']} 缺少实际金额、合计快递费或快递费占比",
            })
    if errors:
        return {"valid": False, "workbookKind": "shipping_rate", "errors": errors[:200], "warnings": []}
    if not candidates:
        return {
            "valid": False,
            "workbookKind": "shipping_rate",
            "errors": [{"code": "NO_DATA_ROWS", "message": "SKU累计工作表没有可导入的规格快递费率"}],
            "warnings": [],
        }

    normalized_rows = []
    for code in sorted(candidates):
        cand = candidates[code]
        ppt = int(round(float(cand["shippingRate"]) * 10**12))
        normalized_rows.append({
            "productCode": code,
            "shippingRatePpt": ppt,
            "sourceRowNumber": cand["sourceRowNumber"],
        })

    dup_group_count = sum(1 for c in seen_counts.values() if c > 1)
    dup_row_count = source_row_count - len(candidates)
    neg_count = sum(1 for c in candidates.values() if float(c["shippingRate"]) < 0)
    above_one_count = sum(1 for c in candidates.values() if float(c["shippingRate"]) > 1)
    warnings: list[dict[str, Any]] = []
    if dup_group_count > 0:
        warnings.append({"code": "DUPLICATE_PRODUCT_CODES_COLLAPSED", "message": f"已合并 {dup_group_count} 组重复规格代码"})
    if neg_count > 0:
        warnings.append({"code": "NEGATIVE_SHIPPING_RATES", "message": f"{neg_count} 个规格快递费率为负值"})
    if above_one_count > 0:
        warnings.append({"code": "SHIPPING_RATES_ABOVE_ONE", "message": f"{above_one_count} 个规格快递费率超过 100%"})

    normalized_payload = {
        "version": "product-shipping-rates-normalized-v1",
        "kind": "import",
        "fileName": file_name,
        "fileSizeBytes": file_size_bytes,
        "rawFileHash": raw_file_hash,
        "sheetName": "SKU累计",
        "sourceRowCount": source_row_count,
        "duplicateCount": dup_row_count,
        "rows": normalized_rows,
        "warnings": warnings,
        "totals": {
            "negativeRateCount": neg_count,
            "aboveOneRateCount": above_one_count,
            "staticRateCellCount": sum(1 for c in candidates.values() if not c["hasFormula"]),
        },
    }
    content_digest = hashlib.sha256(_canonical_json(normalized_rows).encode("utf-8")).hexdigest()
    return {
        "valid": True,
        "workbookKind": "shipping_rate",
        "normalizedPayload": normalized_payload,
        "contentDigest": content_digest,
        "warnings": warnings,
        "errors": [],
        "dryRunSummary": {
            "sheetName": "SKU累计",
            "rowCount": len(normalized_rows),
            "sourceRowCount": source_row_count,
            "duplicateCollapsedCount": dup_row_count,
            "duplicateGroupCount": dup_group_count,
            "warningCount": len(warnings),
        },
    }


_OLE2_BIFF_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _is_legacy_xls(raw: bytes, file_name: str) -> bool:
    lower_name = (file_name or "").strip().lower()
    if raw.startswith(_OLE2_BIFF_MAGIC):
        return True
    if lower_name.endswith(".xls") and not lower_name.endswith(".xlsx") and not raw.startswith(b"PK\x03\x04"):
        return True
    return False


def _try_read_legacy_xls_sheets(raw: bytes) -> list[dict[str, Any]] | None:
    """Read legacy .xls via xlrd only if installed; return None when unavailable (never feed .xls to ZIP parser)."""
    if len(raw) > MAX_WORKBOOK_BYTES:
        raise FinanceApiError("工作簿大小超过 8 MiB 上限", code="payload_too_large", status=413)
    try:
        import xlrd  # type: ignore[import-not-found]
    except ImportError:
        return None
    wb = xlrd.open_workbook(file_contents=raw)
    sheets_out: list[dict[str, Any]] = []
    for sh in wb.sheets():
        if sh.nrows > MAX_ROWS_PER_SHEET:
            raise FinanceApiError(
                f"工作表“{sh.name}”超过 {MAX_ROWS_PER_SHEET} 行上限",
                code="payload_too_large",
                status=413,
            )
        dense: list[list[Any]] = []
        for r_i in range(sh.nrows):
            row_vals: list[Any] = []
            for c_i in range(sh.ncols):
                v = sh.cell_value(r_i, c_i)
                if isinstance(v, float) and v.is_integer():
                    v = int(v)
                row_vals.append(None if v == "" else v)
            dense.append(row_vals)
        sheets_out.append({"name": sh.name.strip(), "rows": dense, "formulas": {}})
    return sheets_out


def dry_run_workbook_bytes(raw_bytes: bytes, *, file_name: str) -> dict[str, Any]:
    """Perform pure in-memory dry-run schema/header/row validation with ZERO DB writes."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        return {
            "valid": False,
            "workbookKind": "unknown",
            "errors": [{"code": "EMPTY_FILE", "message": "工作簿文件为空"}],
            "warnings": [],
        }
    raw = bytes(raw_bytes)
    raw_file_hash = hashlib.sha256(raw).hexdigest()
    safe_name = Path(file_name or "workbook.xlsx").name[:255] or "workbook.xlsx"

    if _is_legacy_xls(raw, safe_name):
        try:
            xls_sheets = _try_read_legacy_xls_sheets(raw)
        except Exception as err:
            return {
                "valid": False,
                "workbookKind": "unknown",
                "rawFileHash": raw_file_hash,
                "fileName": safe_name,
                "fileSizeBytes": len(raw),
                "errors": [{"code": "INVALID_LEGACY_XLS", "message": f"旧版 .xls 解析失败：{err}，请另存为 .xlsx 投递"}],
                "warnings": [],
            }
        if xls_sheets is None:
            return {
                "valid": False,
                "workbookKind": "unknown",
                "rawFileHash": raw_file_hash,
                "fileName": safe_name,
                "fileSizeBytes": len(raw),
                "errors": [
                    {
                        "code": "LEGACY_XLS_FORMAT_UNSUPPORTED",
                        "message": f"检测到旧版 .xls 文件《{safe_name}》，请另存为 .xlsx 投递",
                    }
                ],
                "warnings": [],
            }
        sheets = xls_sheets
    else:
        try:
            sheets = _read_xlsx_sheets(raw)
        except FinanceApiError as err:
            return {
                "valid": False,
                "workbookKind": "unknown",
                "rawFileHash": raw_file_hash,
                "fileName": safe_name,
                "fileSizeBytes": len(raw),
                "errors": [{"code": err.code, "message": str(err)}],
                "warnings": [],
            }

    # 1. Check shipping-rate sheet ("SKU累计")
    shipping_sheet = next((s for s in sheets if str(s["name"]).strip() == "SKU累计"), None)
    if shipping_sheet is not None:
        res = _parse_shipping_rate_sheet(
            shipping_sheet,
            file_name=safe_name,
            file_size_bytes=len(raw),
            raw_file_hash=raw_file_hash,
        )
        return {"rawFileHash": raw_file_hash, "fileName": safe_name, "fileSizeBytes": len(raw), **res}

    # 2. Check monthly finance sheets
    res = _parse_monthly_finance_sheets(
        sheets,
        file_name=safe_name,
        file_size_bytes=len(raw),
        raw_file_hash=raw_file_hash,
    )
    return {"rawFileHash": raw_file_hash, "fileName": safe_name, "fileSizeBytes": len(raw), **res}


def _build_draft_payload(
    *,
    dry_run: dict[str, Any],
    node_id: str,
    folder_id: str,
) -> dict[str, Any]:
    removal = None
    if dry_run["workbookKind"] == "monthly_finance":
        removal = removed_scope_check(dry_run["normalizedPayload"]["months"])
    kind = str(dry_run["workbookKind"])
    file_name = str(dry_run["fileName"])
    raw_hash = str(dry_run["rawFileHash"])
    summary_info = dry_run["dryRunSummary"]
    if kind == "monthly_finance":
        months = ", ".join(summary_info["months"])
        summary_text = (
            f"预检通过：月度财报《{file_name}》（月份 {months}，{summary_info['shopCount']} 店，"
            f"{summary_info['rowCount']} 行明细，SHA-256 前缀 {raw_hash[:12]}）。确认后将正式入库并生成差异与返点核销表。"
        )
        title = f"钉盘财报导入确认：{file_name}"
    else:
        summary_text = (
            f"预检通过：快递费率表《{file_name}》（SKU累计 {summary_info['rowCount']} 条，"
            f"SHA-256 前缀 {raw_hash[:12]}）。确认后将提交商品快递费率导入。"
        )
        title = f"钉盘快递费率导入确认：{file_name}"

    confirm_fields: dict[str, str] = {}
    summary_text = summary_text[:500]
    if removal:
        # Confirming the draft is the approval to delete, so the token travels with it only
        # when every removed name fits into what the person reads before confirming.
        warned = f"注意：比系统已有数据少：{removal['text']}。确认导入会删掉这些数据。{summary_text}"
        if len(warned) <= MAX_DRAFT_SUMMARY:
            summary_text = warned
            confirm_fields = {"confirmRemovalToken": str(removal["token"])}
        else:
            summary_text = (
                f"注意：《{file_name}》比系统已有数据少 {len(removal['removedScopes'])} 个核算主体/店铺，"
                "名单过长无法在此完整列出，本草稿确认后不会入库，请到数据导入页上传该文件核对。"
            )[:MAX_DRAFT_SUMMARY]
    return {
        "actionKind": "finance_workbook_import_draft",
        "title": title[:160],
        "summary": summary_text,
        "fileDigest": raw_hash,
        "workbookKind": kind,
        "nodeId": node_id,
        "folderId": folder_id,
        "fileName": file_name,
        "fileSizeBytes": dry_run["fileSizeBytes"],
        "payload": {
            "actionKind": "finance_workbook_import_draft",
            "workbookKind": kind,
            "nodeId": node_id,
            "folderId": folder_id,
            "fileName": file_name,
            "fileSizeBytes": dry_run["fileSizeBytes"],
            "rawFileHash": raw_hash,
            "contentDigest": dry_run.get("contentDigest", ""),
            "dryRunSummary": summary_info,
            "warnings": dry_run.get("warnings", []),
            "normalizedPayload": dry_run["normalizedPayload"],
            **confirm_fields,
        },
    }


def _is_insufficient_privilege(error: BaseException) -> bool:
    cause = getattr(error, "__cause__", None)
    return getattr(cause, "sqlstate", None) == "42501" or "permission denied" in str(error).lower()


def _fetch_completed_shipping_rate_hashes_http() -> set[str]:
    fail_msg = "无法从商品读取服务核验已入库快递费率文件哈希（已失败关闭）"
    raw_url = os.environ.get("TERUISI_DJANGO_PRODUCTS_READER_BASE_URL") or "http://127.0.0.1:8041"
    try:
        base_url = _validate_loopback_url(
            raw_url,
            label="商品读取服务（TERUISI_DJANGO_PRODUCTS_READER_BASE_URL）",
        )
    except FinanceApiError as err:
        raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503) from err

    secret = os.environ.get("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)

    path = "/api/products/consumers/query"
    encoded_principal = (
        base64.urlsafe_b64encode(
            _canonical_json({
                "email": "finance-drive-poll@teruisi.local",
                "displayName": "财报钉盘轮询服务",
                "role": "admin",
                "scope": None,
            }).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )

    page_limit = 500
    max_pages = 100
    offset = 0
    seen: set[str] = set()

    for _ in range(max_pages):
        body_bytes = _canonical_json({
            "operation": "completed_shipping_rate_hashes",
            "offset": offset,
            "limit": page_limit,
        }).encode("utf-8")
        stamp = str(int(time.time()))
        req_id = f"fin-drive-shiphash-{uuid.uuid4().hex}"
        sha = hashlib.sha256(body_bytes).hexdigest()
        msg = "\n".join(["v1", stamp, req_id, "POST", path, "", sha, encoded_principal])
        sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "X-Teruisi-Timestamp": stamp,
            "X-Teruisi-Request-Id": req_id,
            "X-Teruisi-Content-SHA256": sha,
            "X-Teruisi-Principal": encoded_principal,
            "X-Teruisi-Signature": f"v1={sig}",
        }
        req = urllib.request.Request(f"{base_url}{path}", data=body_bytes, headers=headers, method="POST")
        try:
            with _loopback_urlopen(req, timeout=10.0) as resp:
                status_code = getattr(resp, "status", 200)
                if status_code != 200:
                    raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)
                parsed = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
        except FinanceApiError:
            raise
        except Exception as err:
            raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503) from err

        if not isinstance(parsed, dict):
            raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
        if not isinstance(data, dict) or not isinstance(data.get("hashes"), list):
            raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)

        raw_hashes = data["hashes"]
        for item in raw_hashes:
            if isinstance(item, str):
                normalized = item.strip().lower()
                if HEX_64_RE.fullmatch(normalized):
                    seen.add(normalized)

        raw_returned = data.get("returned")
        if raw_returned is None:
            returned = len(raw_hashes)
        elif isinstance(raw_returned, bool) or not isinstance(raw_returned, int):
            raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)
        else:
            returned = raw_returned

        raw_truncated = data.get("truncated")
        if not isinstance(raw_truncated, bool):
            raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)
        if not raw_truncated:
            return seen
        if returned <= 0:
            raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)
        offset += returned

    raise FinanceApiError(fail_msg, code="products_reader_unavailable", status=503)


def _load_completed_shipping_rate_hashes() -> set[str]:
    role = str(getattr(settings, "DJANGO_PROCESS_ROLE", "development") or "development")
    if role != "development" and not role.startswith("products_"):
        return _fetch_completed_shipping_rate_hashes_http()
    try:
        from products.models import ProductShippingRateImportBatch
    except Exception:
        return _fetch_completed_shipping_rate_hashes_http()
    try:
        return {
            normalized
            for h in ProductShippingRateImportBatch.objects.filter(status="completed")
            .exclude(raw_file_hash="")
            .values_list("raw_file_hash", flat=True)
            if isinstance(h, str)
            for normalized in (h.strip().lower(),)
            if HEX_64_RE.fullmatch(normalized)
        }
    except DatabaseError as err:
        if _is_insufficient_privilege(err):
            return _fetch_completed_shipping_rate_hashes_http()
        raise FinanceApiError(
            "无法从商品读取服务核验已入库快递费率文件哈希（已失败关闭）",
            code="products_reader_unavailable",
            status=503,
        ) from err


def poll_drive_folder(
    payload: dict[str, Any] | None = None,
    *,
    bridge: DriveBridgeClient | None = None,
) -> dict[str, Any]:
    """Poll Drive folder via 5792 bridge, run zero-write dry-run prechecks, and emit confirmation drafts."""
    req = payload or {}
    folder_id = str(req.get("folderId") or os.environ.get("TERUISI_FINANCE_DRIVE_FOLDER_ID") or "").strip()
    query = str(req.get("query") or os.environ.get("TERUISI_FINANCE_DRIVE_QUERY") or "").strip()
    if not folder_id and not query:
        return {
            "ok": True,
            "status": "not_configured",
            "message": "尚未配置 TERUISI_FINANCE_DRIVE_FOLDER_ID 或 TERUISI_FINANCE_DRIVE_QUERY，本次钉盘财报轮询已跳过",
            "folderId": "",
            "query": "",
            "polledCount": 0,
            "skippedSeenCount": 0,
            "candidateCount": 0,
            "rejectedCount": 0,
            "drafts": [],
            "rejectedFiles": [],
        }
    try:
        max_files = int(req.get("maxFiles", 10))
    except (TypeError, ValueError) as err:
        raise FinanceApiError("maxFiles 必须为整数", code="invalid_request", status=400) from err
    max_files = max(1, min(MAX_POLL_FILES, max_files))

    client = bridge or DriveBridgeClient()
    items = client.list_folder(folder_id=folder_id, query=query, limit=max_files * 2)

    seen_hashes = {
        str(h).lower()
        for h in FinanceImportBatch.objects.filter(status="completed").values_list("raw_file_hash", flat=True)
        if h
    }
    seen_hashes |= _load_completed_shipping_rate_hashes()
    for extra in req.get("seenHashes") or []:
        if isinstance(extra, str) and HEX_64_RE.fullmatch(extra.strip().lower()):
            seen_hashes.add(extra.strip().lower())

    # Collect stems that already have a .xlsx file in the folder so legacy .xls copies are skipped cleanly
    xlsx_stems: set[str] = set()
    for item in items:
        if str(item.get("type") or "").upper() == "FOLDER":
            continue
        nm = str(item.get("name") or "").strip()
        ex = str(item.get("extension") or "").lower().lstrip(".")
        if not ex and "." in nm:
            ex = nm.rsplit(".", 1)[-1].lower()
        if ex == "xlsx":
            stem = nm.rsplit(".", 1)[0].strip() if "." in nm else nm
            if stem:
                xlsx_stems.add(stem)

    drafts: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    skipped_seen = 0
    skipped_legacy_xls = 0
    processed = 0

    for item in items:
        if processed >= max_files:
            break
        node_type = str(item.get("type") or "").upper()
        if node_type == "FOLDER":
            continue
        name = str(item.get("name") or "")
        ext = str(item.get("extension") or "").lower().lstrip(".")
        if not ext and "." in name:
            ext = name.rsplit(".", 1)[-1].lower()
        if ext not in {"xlsx", "xls"}:
            continue
        node_id = str(item.get("nodeId") or item.get("fileId") or "").strip()
        if not node_id:
            continue

        if ext == "xls":
            stem = name.rsplit(".", 1)[0].strip() if "." in name else name.strip()
            if stem and stem in xlsx_stems:
                skipped_legacy_xls += 1
                continue
            processed += 1
            rejected.append({
                "nodeId": node_id,
                "fileName": name or f"{node_id}.xls",
                "rawFileHash": "",
                "workbookKind": "unknown",
                "errors": [
                    {
                        "code": "LEGACY_XLS_FORMAT_UNSUPPORTED",
                        "message": f"发现旧版 .xls 文件《{name or node_id}》，请另存为 .xlsx 投递",
                    }
                ],
                "warnings": [],
            })
            continue

        processed += 1
        downloaded = client.download_file(node_id, max_bytes=MAX_WORKBOOK_BYTES)
        raw_hash = downloaded["sha256"]
        if raw_hash in seen_hashes:
            skipped_seen += 1
            continue

        dry_run = dry_run_workbook_bytes(downloaded["bytes"], file_name=downloaded["fileName"])
        if dry_run["valid"]:
            drafts.append(_build_draft_payload(dry_run=dry_run, node_id=node_id, folder_id=folder_id))
        else:
            rejected.append({
                "nodeId": node_id,
                "fileName": downloaded["fileName"],
                "rawFileHash": raw_hash,
                "workbookKind": dry_run.get("workbookKind"),
                "errors": dry_run.get("errors", []),
                "warnings": dry_run.get("warnings", []),
            })

    return {
        "ok": True,
        "status": "ok",
        "folderId": folder_id,
        "query": query,
        "polledCount": processed,
        "skippedSeenCount": skipped_seen,
        "skippedDuplicateXlsCount": skipped_legacy_xls,
        "candidateCount": len(drafts),
        "rejectedCount": len(rejected),
        "drafts": drafts,
        "rejectedFiles": rejected,
    }


def _signed_internal_headers(method: str, path: str, query: str, body_bytes: bytes, principal) -> dict[str, str]:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise FinanceApiError("内部签名密钥未配置", code="service_unavailable", status=503)
    req_id = f"fin-drive-{hashlib.sha256(body_bytes).hexdigest()[:16]}"
    stamp = str(int(time.time()))
    encoded = (
        base64.urlsafe_b64encode(
            _canonical_json({
                "email": principal.email,
                "displayName": principal.display_name,
                "role": principal.role,
                "scope": principal.scope,
            }).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    sha = hashlib.sha256(body_bytes).hexdigest()
    msg = "\n".join(["v1", stamp, req_id, method.upper(), path, query, sha, encoded])
    sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": sha,
        "X-Teruisi-Principal": encoded,
        "X-Teruisi-Signature": f"v1={sig}",
    }


def _dispatch_products_shipping_import(normalized_payload: dict[str, Any], *, principal) -> dict[str, Any]:
    base_url = _validate_loopback_url(
        os.environ.get("TERUISI_DJANGO_PRODUCTS_WRITER_BASE_URL") or "http://127.0.0.1:8042",
        label="商品写入服务",
    )
    path = "/api/products/imports"
    body_bytes = _canonical_json(normalized_payload).encode("utf-8")
    headers = _signed_internal_headers("POST", path, "", body_bytes, principal)
    req = urllib.request.Request(f"{base_url}{path}", data=body_bytes, headers=headers, method="POST")
    try:
        with _loopback_urlopen(req, timeout=30) as resp:
            return json.loads(resp.read(2 * 1024 * 1024).decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read(2048).decode("utf-8", errors="replace")[:300]
        raise FinanceApiError(
            f"快递费率写入商品服务失败（HTTP {err.code}）：{detail}",
            code="products_import_failed",
            status=502 if err.code >= 500 else 422,
        ) from err
    except Exception as err:
        raise FinanceApiError(f"无法连接商品写入服务：{err}", code="service_unavailable", status=503) from err


def confirm_drive_import(
    payload: dict[str, Any],
    *,
    actor_email: str,
    principal=None,
    bridge: DriveBridgeClient | None = None,
    products_importer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Commit a 4-char confirmed Drive workbook import and generate post-import reconciliation XLSX workbooks."""
    if not isinstance(payload, dict):
        raise FinanceApiError("确认导入请求必须是 JSON 对象", code="invalid_request", status=400)
    raw_hash = str(payload.get("rawFileHash") or payload.get("fileDigest") or "").strip().lower()
    if not HEX_64_RE.fullmatch(raw_hash):
        raise FinanceApiError("缺少有效的 64 位 SHA-256 文件摘要（rawFileHash）", code="invalid_request", status=400)
    workbook_kind = str(payload.get("workbookKind") or "").strip()
    if workbook_kind not in {"monthly_finance", "shipping_rate"}:
        raise FinanceApiError("workbookKind 必须是 monthly_finance 或 shipping_rate", code="invalid_request", status=400)

    normalized = payload.get("normalizedPayload")
    if normalized is not None:
        if not isinstance(normalized, dict):
            raise FinanceApiError("normalizedPayload 格式无效", code="invalid_request", status=400)
        if str(normalized.get("rawFileHash") or "").lower() != raw_hash:
            raise FinanceApiError("normalizedPayload 文件摘要与确认摘要不一致", code="file_digest_mismatch", status=409)
    else:
        node_id = str(payload.get("nodeId") or "").strip()
        if not node_id:
            raise FinanceApiError("缺少 normalizedPayload 或 nodeId", code="invalid_request", status=400)
        client = bridge or DriveBridgeClient()
        downloaded = client.download_file(node_id, max_bytes=MAX_WORKBOOK_BYTES)
        if downloaded["sha256"] != raw_hash:
            raise FinanceApiError(
                "钉盘文件已被修改，SHA-256 与待确认摘要不一致，请重新轮询预检",
                code="file_digest_mismatch",
                status=409,
            )
        dry_run = dry_run_workbook_bytes(downloaded["bytes"], file_name=downloaded["fileName"])
        if not dry_run["valid"]:
            raise FinanceApiError(
                f"钉盘文件预检未通过：{dry_run.get('errors')}",
                code="dry_run_failed",
                status=422,
                payload={"errors": dry_run.get("errors", [])},
            )
        if dry_run["workbookKind"] != workbook_kind:
            raise FinanceApiError("钉盘文件类型与确认草稿类型不一致", code="file_digest_mismatch", status=409)
        normalized = dry_run["normalizedPayload"]

    if workbook_kind == "monthly_finance":
        # Only the draft's own marker counts; one inside the workbook payload is ignored.
        import_res = import_finance_payload(
            {k: v for k, v in normalized.items() if k != "confirmRemovalToken"},
            actor_email,
            confirm_removal_token=str(payload.get("confirmRemovalToken") or ""),
        )
        if not import_res.get("ok"):
            raise FinanceApiError(
                str(import_res.get("message") or "财报导入被拒绝"),
                code="finance_import_rejected",
                status=422,
                payload={"importResult": import_res},
            )
        months = [str(m["month"]) for m in (normalized.get("months") or []) if isinstance(m, dict) and m.get("month")]
        include_b64 = bool(payload.get("includeWorkbookBase64", True))
        reconciliations = generate_post_import_reconciliations(
            months,
            erp_shop_rows=payload.get("erpShopRows"),
            kingdee_rebates=payload.get("kingdeeRebates"),
            selfop_recon_rows=payload.get("selfopReconRows"),
            logistics_bill_rows=payload.get("logisticsBillRows"),
            include_base64=include_b64,
        )
        diff_doc = reconciliations["financeVsErpDiff"]
        selfop_doc = reconciliations["selfopRebateReconciliation"]
        generated_files = [
            {
                "kind": "finance_vs_erp_diff",
                "label": "月度财报 vs 吉客云逐店差异表",
                "format": "xlsx",
                "fileName": diff_doc["fileName"],
                "mimeType": diff_doc["mimeType"],
                "sha256": diff_doc["sha256"],
                "fileSizeBytes": diff_doc["fileSizeBytes"],
                **({"contentBase64": diff_doc["contentBase64"]} if "contentBase64" in diff_doc else {}),
            },
            {
                "kind": "selfop_rebate_reconciliation",
                "label": "自营对账 + 7类物流单 + 扣款月返点核销表",
                "format": "xlsx",
                "fileName": selfop_doc["fileName"],
                "mimeType": selfop_doc["mimeType"],
                "sha256": selfop_doc["sha256"],
                "fileSizeBytes": selfop_doc["fileSizeBytes"],
                **({"contentBase64": selfop_doc["contentBase64"]} if "contentBase64" in selfop_doc else {}),
            },
        ]
        return {
            "ok": True,
            "workbookKind": "monthly_finance",
            "status": import_res["status"],
            "rawFileHash": raw_hash,
            "importResult": import_res,
            "reconciliations": reconciliations,
            "generatedFiles": generated_files,
        }

    # shipping_rate -> dispatch to products writer
    if products_importer is not None:
        prod_res = products_importer(normalized)
    elif principal is not None and (
        os.environ.get("TERUISI_DJANGO_PRODUCTS_WRITER_BASE_URL")
        or getattr(settings, "DJANGO_PROCESS_ROLE", "") == "finance_writer"
    ):
        prod_res = _dispatch_products_shipping_import(normalized, principal=principal)
    else:
        from products.import_service import import_product_payload

        prod_res = import_product_payload(normalized, actor_email)
    return {
        "ok": True,
        "workbookKind": "shipping_rate",
        "status": str(prod_res.get("status") or "imported"),
        "rawFileHash": raw_hash,
        "importResult": prod_res,
        "reconciliations": None,
        "generatedFiles": [],
    }
