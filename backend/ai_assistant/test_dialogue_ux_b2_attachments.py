"""Tests for B2 Step 2.A: controlled chat attachments, migration 0108 contracts,
isolated-container full-sheet compute, PDF page vision + cost accounting,
internal @ mentions, live re-authorized #E1..#En evidence lookup, and R1 security/correctness fixes.
"""
from __future__ import annotations

import ast
import base64
import io
import json
import math
import re
import struct
import time
import zipfile
import zlib
from datetime import timedelta
from http.server import HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from pandas_runner.protocol import validate_job, validate_result
from pandas_runner.server import Handler
from sales.auth import Principal

from . import (
    chat_attachments,
    document_parser,
    evidence,
    mentions,
    model_cost_summary,
    models as m,
    pandas_sandbox,
    provider,
    tests as support,
    transport,
)
from .control_models import AiDataRevision, AiWriteAuthority, AiWriteReceipt
from .database_contract import MODELS, READ_TABLES, WRITER_PRIVILEGES
from .policy import AiError, canonical, mutation
from .secrets import encrypt
from .table_manifest import AI_TABLES, AI_TABLES_PRE_B2_ATTACHMENTS, B2_ATTACHMENT_TABLES

IMAGE_DIGEST = "sha256:" + "b" * 64
BROKER_KEY = b"k" * 32
TEST_ENC_KEY = "b2-test-key-0123456789abcdef0123456789abcdef"


def _build_xlsx_with_cells(sheet_name: str, row_specs: list[tuple[int, list[dict[str, Any]]]]) -> bytes:
    """Build a valid OpenXML .xlsx file supporting strings, numbers, cached formulas, and uncached formulas."""
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in shared_idx:
            shared_idx[s] = len(shared)
            shared.append(s)
        return shared_idx[s]

    row_xmls: list[str] = []
    for r_num, cells in row_specs:
        c_xmls: list[str] = []
        for cell in cells:
            coord = cell["coord"]
            if "formula" in cell:
                f_xml = f"<f>{cell['formula']}</f>"
                v_xml = f"<v>{cell['value']}</v>" if "value" in cell and cell["value"] is not None else ""
                c_xmls.append(f'<c r="{coord}">{f_xml}{v_xml}</c>')
            elif isinstance(cell.get("value"), (int, float)):
                c_xmls.append(f'<c r="{coord}"><v>{cell["value"]}</v></c>')
            else:
                idx = intern(str(cell.get("value", "")))
                c_xmls.append(f'<c r="{coord}" t="s"><v>{idx}</v></c>')
        row_xmls.append(f'<row r="{r_num}">{"".join(c_xmls)}</row>')

    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + "".join(f"<si><t>{s}</t></si>" for s in shared)
        + "</sst>"
    )
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xmls)}</sheetData></worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", ss_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml.encode("utf-8"))
    return buf.getvalue()


def _build_two_page_scanned_pdf() -> bytes:
    """Build a 2-page PDF: page 1 has extractable text (>30 chars), page 2 is a scanned RGB image."""
    p1_stream = zlib.compress(b"BT /F1 12 Tf 72 720 Td (TERUISI Quarterly Operations Report Page One Summary 2026) Tj ET")
    rgb_pixels = zlib.compress(b"\xff\x00\x00" * 16)
    p2_stream = zlib.compress(b"q 4 0 0 4 0 0 cm /Im1 Do Q")
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Pages /Kids [2 0 R 3 0 R] /Count 2 >> endobj\n"
        b"2 0 obj << /Type /Page /Parent 1 0 R /Contents 4 0 R >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 1 0 R /Contents 5 0 R /Resources << /XObject << /Im1 6 0 R >> >> >> endobj\n"
        b"4 0 obj << /Filter /FlateDecode /Length " + str(len(p1_stream)).encode("ascii") + b" >>\nstream\n" + p1_stream + b"\nendstream\nendobj\n"
        b"5 0 obj << /Filter /FlateDecode /Length " + str(len(p2_stream)).encode("ascii") + b" >>\nstream\n" + p2_stream + b"\nendstream\nendobj\n"
        b"6 0 obj << /Type /XObject /Subtype /Image /Width 4 /Height 4 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode /Length "
        + str(len(rgb_pixels)).encode("ascii") + b" >>\nstream\n" + rgb_pixels + b"\nendstream\nendobj\n"
        b"%%EOF"
    )


def _parse_finite_float(raw_v: Any) -> float | None:
    if raw_v is None:
        return None
    s = str(raw_v).replace(",", "").replace("¥", "").replace("￥", "").strip()
    if not s:
        return None
    try:
        num = float(s)
    except (ValueError, TypeError):
        return None
    return num if math.isfinite(num) else None


class _ProtocolVerifiedContainerBroker:
    """In-test loopback broker exercising pandas_runner.server.Handler + protocol validation."""

    def __init__(self):
        self.key = BROKER_KEY
        self.image = IMAGE_DIGEST
        self.poisoned = False
        self.package_digest = "a" * 64
        self.calls: list[dict[str, Any]] = []

    def reserve(self, nonce: str, stamp: str) -> None:
        return None

    def preflight(self) -> None:
        return None

    @staticmethod
    def _filter_rows(rows_in: list[dict[str, Any]], filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        filtered = []
        for rec in rows_in:
            ok = True
            for flt in filters:
                val = rec.get(flt["key"])
                op = flt["op"]
                target = flt["value"]
                if op in ("gt", "gte", "lt", "lte"):
                    num = _parse_finite_float(val)
                    if num is None:
                        ok = False
                        break
                    if op == "gt" and not (num > float(target)):
                        ok = False
                    elif op == "gte" and not (num >= float(target)):
                        ok = False
                    elif op == "lt" and not (num < float(target)):
                        ok = False
                    elif op == "lte" and not (num <= float(target)):
                        ok = False
                elif op == "contains":
                    if str(target).lower() not in str(val or "").lower():
                        ok = False
                elif op in ("eq", "ne"):
                    if isinstance(target, bool):
                        eq_match = str(val or "").strip().lower() == ("true" if target else "false")
                    elif isinstance(target, (int, float)):
                        num = _parse_finite_float(val)
                        eq_match = (num is not None and num == float(target)) or (
                            str(val or "").replace(",", "").replace("¥", "").replace("￥", "").strip() == str(target)
                        )
                    else:
                        s_val = str(val or "").strip()
                        t_val = str(target).strip()
                        eq_match = (s_val == t_val) or (
                            s_val.replace(",", "").replace("¥", "").replace("￥", "")
                            == t_val.replace(",", "").replace("¥", "").replace("￥", "")
                        )
                    if op == "eq" and not eq_match:
                        ok = False
                    if op == "ne" and eq_match:
                        ok = False
                if not ok:
                    break
            if ok:
                filtered.append(rec)
        return filtered

    def execute(self, job: dict[str, Any], diagnostic_stage=None) -> dict[str, Any]:
        validate_job(job)
        ast.parse(job["code"])
        self.calls.append({"frames": list(job["frames"].keys()), "rowCount": sum(len(v) for v in job["frames"].values())})

        if "distincts" in job["frames"]:
            grouped_d: dict[tuple[str, str], set[str]] = {}
            for r in job["frames"]["distincts"]:
                grouped_d.setdefault((str(r["group_key"])[:72], str(r["col_key"])), set()).add(str(r["val"]))
            out_rows = [
                {"group_key": g, "col_key": tk, "nunique": len(vals)}
                for (g, tk), vals in sorted(grouped_d.items())
            ]
            result = validate_result({"columns": ["group_key", "col_key", "nunique"], "rows": out_rows})
            return {"result": result, "image": self.image, "cleanupVerified": True}

        if "data" in job["frames"]:
            m_spec = re.search(r"spec\s*=\s*json\.loads\((.+)\)", job["code"])
            assert m_spec is not None
            spec = json.loads(ast.literal_eval(m_spec.group(1)))
            filtered = self._filter_rows(job["frames"]["data"], spec["filters"])

            if "maxDistinctRows" in spec:
                # Distinct-extractor map phase using 24-hex SHA-256 digest + byte budget
                import hashlib as _hl

                max_d = int(spec["maxDistinctRows"])
                max_b = int(spec.get("maxOutputBytes", 19000))
                est_b = 64
                groups: dict[str, list[dict[str, Any]]] = {}
                if spec["groupKeys"]:
                    for rec in filtered:
                        gkey = " | ".join(str(rec.get(k) if rec.get(k) is not None else "(空)").strip() for k in spec["groupKeys"])[:72]
                        groups.setdefault(gkey, []).append(rec)
                else:
                    groups["__ALL__"] = filtered
                out_d: list[dict[str, Any]] = []
                overflowed = False
                for gname in sorted(groups.keys()):
                    g_len = len(gname.encode("utf-8"))
                    for tk in spec["targetKeys"]:
                        seen: set[str] = set()
                        for rec in groups[gname]:
                            rv = rec.get(tk)
                            if rv is None:
                                continue
                            sv = str(rv).strip()
                            if not sv or sv in seen:
                                continue
                            seen.add(sv)
                            hval = _hl.sha256(sv.encode("utf-8")).hexdigest()[:24]
                            eb = g_len + len(tk) + 84
                            if len(out_d) >= max_d or est_b + eb > max_b:
                                overflowed = True
                                break
                            out_d.append({"group_key": gname, "col_key": tk, "val": hval})
                            est_b += eb
                        if overflowed:
                            break
                    if overflowed:
                        break
                if overflowed:
                    out_d = [{"group_key": "__NUNIQUE_OVERFLOW__", "col_key": "__NUNIQUE_OVERFLOW__", "val": "overflow"}]
                result = validate_result({"columns": ["group_key", "col_key", "val"], "rows": out_d})
                return {"result": result, "image": self.image, "cleanupVerified": True}

            # Standard aggregation map phase
            cols = ["group_key", "col_key", "matched_rows", "count", "sum", "mean", "min", "min_row", "max", "max_row", "nunique"]
            if not filtered:
                out_rows = [
                    {
                        "group_key": "__EMPTY__",
                        "col_key": tk,
                        "matched_rows": 0,
                        "count": 0,
                        "sum": None,
                        "mean": None,
                        "min": None,
                        "min_row": None,
                        "max": None,
                        "max_row": None,
                        "nunique": 0 if spec["singleBatch"] else None,
                    }
                    for tk in spec["targetKeys"]
                ]
            else:
                groups = {}
                if spec["groupKeys"]:
                    for rec in filtered:
                        gkey = " | ".join(str(rec.get(k) if rec.get(k) is not None else "(空)").strip() for k in spec["groupKeys"])[:72]
                        groups.setdefault(gkey, []).append(rec)
                else:
                    groups["__ALL__"] = filtered

                if spec["groupKeys"] and len(groups) > int(spec["maxGroups"]):
                    out_rows = [{
                        "group_key": "__OVERFLOW__",
                        "col_key": "__OVERFLOW__",
                        "matched_rows": len(filtered),
                        "count": len(groups),
                        "sum": None,
                        "mean": None,
                        "min": None,
                        "min_row": None,
                        "max": None,
                        "max_row": None,
                        "nunique": None,
                    }]
                else:
                    out_rows = []
                    for gname in sorted(groups.keys()):
                        gdf = groups[gname]
                        for tk in spec["targetKeys"]:
                            non_empty = [str(rec.get(tk)).strip() for rec in gdf if rec.get(tk) is not None and str(rec.get(tk)).strip() != ""]
                            nunique_val = len(set(non_empty)) if spec["singleBatch"] else None
                            valid_pairs: list[tuple[float, int]] = []
                            for rec in gdf:
                                num = _parse_finite_float(rec.get(tk))
                                if num is not None:
                                    valid_pairs.append((num, int(rec["_excel_row"])))
                            cnt = len(valid_pairs)
                            if cnt > 0:
                                s_val = float(sum(v for v, _ in valid_pairs))
                                min_val, min_row = min(valid_pairs, key=lambda pair: (pair[0], pair[1]))
                                max_val, max_row = max(valid_pairs, key=lambda pair: (pair[0], -pair[1]))
                                mean_val = float(s_val / cnt) if spec["singleBatch"] else None
                            else:
                                s_val = mean_val = min_val = min_row = max_val = max_row = None
                            out_rows.append({
                                "group_key": gname,
                                "col_key": tk,
                                "matched_rows": len(gdf),
                                "count": cnt,
                                "sum": s_val,
                                "mean": mean_val,
                                "min": min_val,
                                "min_row": min_row,
                                "max": max_val,
                                "max_row": max_row,
                                "nunique": nunique_val,
                            })
            result = validate_result({"columns": cols, "rows": out_rows})
            return {"result": result, "image": self.image, "cleanupVerified": True}

        # Reduce phase
        partials = job["frames"]["partials"]
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for p in partials:
            grouped.setdefault((p["group_key"], p["col_key"]), []).append(p)
        out_rows = []
        for (gname, tk) in sorted(grouped.keys()):
            grp = grouped[(gname, tk)]
            matched_cnt = sum(int(x["matched_rows"]) for x in grp)
            cnt = sum(int(x["count"]) for x in grp)
            if cnt > 0:
                s_val = float(sum(float(x["sum"]) for x in grp if x["sum"] is not None))
                mean_val = float(s_val / cnt)
                min_items = [(float(x["min"]), int(x["min_row"])) for x in grp if x["min"] is not None]
                max_items = [(float(x["max"]), int(x["max_row"])) for x in grp if x["max"] is not None]
                min_val, min_row = min(min_items, key=lambda pair: (pair[0], pair[1])) if min_items else (None, None)
                max_val, max_row = max(max_items, key=lambda pair: (pair[0], -pair[1])) if max_items else (None, None)
            else:
                s_val = mean_val = min_val = min_row = max_val = max_row = None
            out_rows.append({
                "group_key": gname,
                "col_key": tk,
                "matched_rows": matched_cnt,
                "count": cnt,
                "sum": s_val,
                "mean": mean_val,
                "min": min_val,
                "min_row": min_row,
                "max": max_val,
                "max_row": max_row,
                "nunique": None,
            })
        cols = ["group_key", "col_key", "matched_rows", "count", "sum", "mean", "min", "min_row", "max", "max_row", "nunique"]
        result = validate_result({"columns": cols, "rows": out_rows})
        return {"result": result, "image": self.image, "cleanupVerified": True}


@override_settings(
    DJANGO_PROCESS_ROLE="development",
    DJANGO_ENVIRONMENT="test",
    AI_WRITE_AUTHORITY_EPOCH="ab3213bd-2e10-4da1-b7a9-b0127eb76aaf",
    AI_WRITE_CUTOVER_ID="b2-step2a-fixture",
)
class B2Step2AAttachmentsAndContractsTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call

    def setUp(self):
        support.AiDomainTests.setUp(self)
        AiDataRevision.objects.get_or_create(domain="ai-assistant")
        AiWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": "ab3213bd-2e10-4da1-b7a9-b0127eb76aaf",
                "cutover_id": "b2-step2a-fixture",
                "migration_verify_run_id": "b2-verify",
                "activated_at": timezone.now(),
            },
        )
        self.admin_user = self.user("admin-b2@example.invalid", "admin", None)
        self.scoped_user = self.user(
            "shop-a@example.invalid",
            "analyst",
            {"warehouses": ["华南仓"], "channels": ["京东自营"], "platforms": ["京东"]},
        )
        self.other_user = self.user("other-b2@example.invalid", "analyst", None)
        with mutation(self.admin_user):
            self.conv = m.AiConversations.objects.create(
                id="conv-b2-main",
                title="B2 附件深读测试会话",
                model_id=self.model.id,
                created_by=self.admin_user.email.lower(),
            )
            m.AiConversationScopes.objects.create(
                conversation=self.conv,
                scope_json="null",
            )

    def _run_with_loopback_broker(self):
        broker = _ProtocolVerifiedContainerBroker()
        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.broker = broker
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return broker, server, thread

    def call_get(self, path: str, query_string: str, principal: Principal):
        import hashlib
        import hmac

        secret = "A-valid-isolated-signing-secret-13579-abcdefghijklmnopqrstuvwxyz"
        principal_payload = {
            "email": principal.email,
            "displayName": principal.display_name,
            "role": principal.role,
            "scope": principal.scope,
        }
        principal_b64 = base64.urlsafe_b64encode(
            canonical(principal_payload).encode("utf-8")
        ).decode("ascii").rstrip("=")
        ts = str(int(time.time()))
        req_id = f"b2-get-{int(time.time() * 1000)}"
        body_digest = hashlib.sha256(b"").hexdigest()
        msg = "\n".join(["v1", ts, req_id, "GET", path, query_string, body_digest, principal_b64])
        sig = "v1=" + hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "X-Teruisi-Principal": principal_b64,
            "X-Teruisi-Timestamp": ts,
            "X-Teruisi-Request-Id": req_id,
            "X-Teruisi-Content-SHA256": body_digest,
            "X-Teruisi-Signature": sig,
        }
        full_url = f"{path}?{query_string}" if query_string else path
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": secret}), \
                override_settings(DJANGO_INTERNAL_SECRET=secret):
            return self.client.get(full_url, headers=headers)

    def test_static_database_contract_and_manifest_consistency(self):
        self.assertEqual(set(AI_TABLES), set(MODELS))
        self.assertEqual(B2_ATTACHMENT_TABLES, ("ai_chat_attachments",))
        self.assertEqual(set(AI_TABLES) - set(AI_TABLES_PRE_B2_ATTACHMENTS), {"ai_chat_attachments"})
        self.assertIn("ai_chat_attachments", READ_TABLES)
        self.assertEqual(
            WRITER_PRIVILEGES["ai_chat_attachments"],
            ("SELECT", "INSERT", "UPDATE", "DELETE"),
        )
        index_names = {idx.name for idx in m.AiChatAttachment._meta.indexes}
        self.assertEqual(
            index_names,
            {"ai_chat_att_conv_idx", "ai_chat_att_exp_idx", "ai_chat_att_owner_idx"},
        )
        self.assertTrue(m.AiConversations._meta.get_field("ephemeral_expires_at").null)

        manifest_path = Path(__file__).resolve().parent.parent / "system_datasets" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        conv_spec = next(d for d in manifest["datasets"] if d["id"] == "rows_ai_conversations")
        self.assertIn("ephemeral_expires_at", conv_spec["excludedFields"])
        excluded_models = {entry["model"] for entry in manifest["excludedModels"]}
        self.assertIn("ai_assistant.AiChatAttachment", excluded_models)

    def test_benchmark_62_row_xlsx_preview_staging_and_isolated_container_compute(self):
        rows = [(1, [{"coord": "A1", "value": "销量"}])]
        for r in range(2, 62):
            rows.append((r, [{"coord": f"A{r}", "value": 1}]))
        rows.append((62, [{"coord": "A62", "value": 900}]))
        xlsx_bytes = _build_xlsx_with_cells("Sheet1", rows)

        parsed = document_parser.parse_attachment_detailed(
            {"name": "sales_62.xlsx", "rawBytes": xlsx_bytes}
        )
        self.assertTrue(parsed["truncated"])
        self.assertIn("共 62 行（表头 1 行 + 数据 61 行）× 1 列", parsed["text"])
        self.assertIn("仅预览前 60 行数据（已截断末尾 1 行，第 62 行起未在预览展示）", parsed["text"])
        self.assertIn("inspect_chat_attachment", parsed["text"])
        self.assertEqual(parsed["sheetSummaries"][0]["truncatedRows"], 1)

        staged = chat_attachments.stage_conversation_attachments(
            self.admin_user,
            self.conv,
            [{"name": "sales_62.xlsx", "rawBytes": xlsx_bytes}],
            parsed_detailed_list=[parsed],
        )
        att_id = staged[0]["attachmentId"]
        self.assertEqual(staged[0]["version"], 1)

        # Identical latest version reuses v1; A -> B -> A creates v3 as newest
        staged_same = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "sales_62.xlsx", "rawBytes": xlsx_bytes}]
        )
        self.assertEqual(staged_same[0]["attachmentId"], att_id)
        self.assertEqual(staged_same[0]["version"], 1)

        xlsx_b = _build_xlsx_with_cells("Sheet1", [(1, [{"coord": "A1", "value": "销量"}]), (2, [{"coord": "A2", "value": 5}])])
        staged_b = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "sales_62.xlsx", "rawBytes": xlsx_b}]
        )
        self.assertEqual(staged_b[0]["version"], 2)
        staged_a_again = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "sales_62.xlsx", "rawBytes": xlsx_bytes}]
        )
        self.assertEqual(staged_a_again[0]["version"], 3)

        ctx = chat_attachments.build_conversation_attachments_context(self.admin_user, self.conv.id)
        self.assertIn("<conversation_attachments>", ctx)
        self.assertIn(att_id, ctx)
        self.assertIn("62行(61数据行)×1列", ctx)

        rows_res = chat_attachments.inspect_attachment(
            {"attachmentId": att_id, "action": "rows", "startRow": 61, "endRow": 62},
            self.admin_user,
            "req-rows-62",
        )
        self.assertEqual(rows_res["returned"], 2)
        self.assertEqual(rows_res["rows"][1]["rowNumber"], 62)
        self.assertEqual(rows_res["rows"][1]["values"]["销量"], "900")
        self.assertEqual(rows_res["rows"][1]["cells"][0]["coord"], "A62")

        broker, server, thread = self._run_with_loopback_broker()
        try:
            with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                    patch("pandas_runner.native_isolation.native_port", return_value=server.server_port):
                comp = chat_attachments.inspect_attachment(
                    {"attachmentId": att_id, "action": "compute"},
                    self.admin_user,
                    "req-compute-62",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(comp["executionEnvironment"], "isolated_container")
        self.assertEqual(comp["chunkCount"], 1)
        self.assertEqual(comp["totalRows"], 62)
        self.assertEqual(comp["totalDataRows"], 61)
        self.assertEqual(comp["sum"], 960)
        self.assertEqual(comp["max"], 900)
        self.assertEqual(comp["maxRow"], 62)
        self.assertEqual(comp["maxCell"], "A62")
        self.assertEqual(comp["min"], 1)
        self.assertEqual(comp["minRow"], 2)
        self.assertEqual(comp["minCell"], "A2")
        self.assertEqual(len(broker.calls), 1)

    def test_large_sheet_2500_rows_chunks_and_reduces_inside_container(self):
        rows = [(1, [{"coord": "A1", "value": "销量"}])]
        for r in range(2, 2501):
            rows.append((r, [{"coord": f"A{r}", "value": 1}]))
        rows.append((2501, [{"coord": "A2501", "value": 5000}]))
        xlsx_bytes = _build_xlsx_with_cells("大表", rows)

        staged = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "big_2500.xlsx", "rawBytes": xlsx_bytes}]
        )
        att_id = staged[0]["attachmentId"]

        broker, server, thread = self._run_with_loopback_broker()
        try:
            with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                    patch("pandas_runner.native_isolation.native_port", return_value=server.server_port):
                comp = chat_attachments.inspect_attachment(
                    {"attachmentId": att_id, "action": "compute"},
                    self.admin_user,
                    "req-compute-2500",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(comp["chunkCount"], 2)
        self.assertEqual(len(broker.calls), 3)
        self.assertEqual(comp["totalDataRows"], 2500)
        self.assertEqual(comp["sum"], 7499)
        self.assertEqual(comp["max"], 5000)
        self.assertEqual(comp["maxRow"], 2501)
        self.assertEqual(comp["maxCell"], "A2501")

    def test_r1_groupby_high_cardinality_fails_closed_413_and_low_cardinality_merges_precisely(self):
        # 1) High-cardinality (>50 groups) across 2 chunks (2000 rows, 80 distinct shops) -> 413 fail-closed
        lines_hi = ["店铺,销量"] + [f"店{i % 80},10" for i in range(2000)]
        staged_hi = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "hi_group.csv", "rawBytes": "\n".join(lines_hi).encode("utf-8")}]
        )
        # 2) Low-cardinality (3 shops) across 2 chunks (2000 rows) -> exact merge
        lines_lo = ["店铺,销量"] + [f"店{i % 3},{10 if i < 1999 else 500}" for i in range(2000)]
        staged_lo = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "lo_group.csv", "rawBytes": "\n".join(lines_lo).encode("utf-8")}]
        )

        broker, server, thread = self._run_with_loopback_broker()
        try:
            with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                    patch("pandas_runner.native_isolation.native_port", return_value=server.server_port):
                with self.assertRaises(AiError) as overflow_err:
                    chat_attachments.inspect_attachment(
                        {
                            "attachmentId": staged_hi[0]["attachmentId"],
                            "action": "compute",
                            "groupBy": "店铺",
                            "targetColumns": ["销量"],
                        },
                        self.admin_user,
                        "req-group-overflow",
                    )
                self.assertEqual(overflow_err.exception.status, 413)
                self.assertEqual(overflow_err.exception.code, "payload_too_large")

                lo_res = chat_attachments.inspect_attachment(
                    {
                        "attachmentId": staged_lo[0]["attachmentId"],
                        "action": "compute",
                        "groupBy": "店铺",
                        "targetColumns": ["销量"],
                    },
                    self.admin_user,
                    "req-group-ok",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(lo_res["chunkCount"], 2)
        self.assertEqual(lo_res["matchedRows"], 2000)
        by_group = {g["group"]: g["metrics"]["销量"] for g in lo_res["groups"]}
        self.assertEqual(set(by_group.keys()), {"店0", "店1", "店2"})
        # Row index 1999 -> i=1999 -> 1999 % 3 == 1 (Excel row 2001 = header 1 + 2000th data row)
        self.assertEqual(by_group["店1"]["max"], 500)
        self.assertEqual(by_group["店1"]["maxCell"], "B2001")
        self.assertEqual(sum(m["sum"] for m in by_group.values()), 1999 * 10 + 500)

    def test_r1_string_nunique_single_and_cross_chunk_and_inf_guard(self):
        # Single-chunk string SKU nunique + INF/Infinity guard on numeric column
        csv_single = "SKU,销量\nZG-1,10\nZG-2,INF\nZG-1,-Infinity\nZG-3,30\n,Infinity\n".encode("utf-8")
        staged_s = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "sku_inf.csv", "rawBytes": csv_single}]
        )
        # Cross-chunk (2000 rows) string SKU nunique with 12 distinct SKUs
        lines_cross = ["SKU,销量"] + [f"SKU-{i % 12},5" for i in range(2000)]
        staged_c = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "sku_2000.csv", "rawBytes": "\n".join(lines_cross).encode("utf-8")}]
        )

        broker, server, thread = self._run_with_loopback_broker()
        try:
            with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                    patch("pandas_runner.native_isolation.native_port", return_value=server.server_port):
                sku_single = chat_attachments.inspect_attachment(
                    {
                        "attachmentId": staged_s[0]["attachmentId"],
                        "action": "compute",
                        "targetColumns": ["SKU"],
                        "metrics": ["nunique"],
                    },
                    self.admin_user,
                    "req-sku-nunique-1",
                )
                num_inf = chat_attachments.inspect_attachment(
                    {
                        "attachmentId": staged_s[0]["attachmentId"],
                        "action": "compute",
                        "targetColumns": ["销量"],
                    },
                    self.admin_user,
                    "req-inf-guard",
                )
                sku_cross = chat_attachments.inspect_attachment(
                    {
                        "attachmentId": staged_c[0]["attachmentId"],
                        "action": "compute",
                        "targetColumns": ["SKU"],
                        "metrics": ["nunique"],
                    },
                    self.admin_user,
                    "req-sku-nunique-2000",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(sku_single["nunique"], 3)
        self.assertEqual(sku_single["metrics"]["SKU"]["nunique"], 3)
        self.assertEqual(num_inf["count"], 2)
        self.assertEqual(num_inf["sum"], 40)
        self.assertEqual(num_inf["max"], 30)
        self.assertEqual(sku_cross["chunkCount"], 2)
        self.assertEqual(sku_cross["nunique"], 12)
        self.assertEqual(sku_cross["metrics"]["SKU"]["nunique"], 12)

    def test_compute_fails_closed_503_when_container_unavailable(self):
        xlsx_bytes = _build_xlsx_with_cells(
            "Sheet1",
            [(1, [{"coord": "A1", "value": "销量"}]), (2, [{"coord": "A2", "value": 10}])],
        )
        staged = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "small.xlsx", "rawBytes": xlsx_bytes}]
        )
        with patch.object(pandas_sandbox, "config", side_effect=pandas_sandbox.unavailable()), \
                self.assertRaises(AiError) as caught:
            chat_attachments.inspect_attachment(
                {"attachmentId": staged[0]["attachmentId"], "action": "compute"},
                self.admin_user,
                "req-fail-closed",
            )
        self.assertEqual(caught.exception.code, "sandbox_unavailable")
        self.assertEqual(caught.exception.status, 503)

    def test_cached_and_uncached_formulas_detection_and_compute_warnings(self):
        rows = [
            (1, [{"coord": "A1", "value": "销量"}, {"coord": "B1", "value": "公式列"}]),
            (2, [{"coord": "A2", "value": 10}, {"coord": "B2", "formula": "SUM(A2:A61)", "value": 60}]),
            (3, [{"coord": "A3", "value": 20}, {"coord": "B3", "formula": "A62*2", "value": None}]),
        ]
        xlsx_bytes = _build_xlsx_with_cells("公式表", rows)
        parsed = document_parser.parse_attachment_detailed({"name": "formulas.xlsx", "rawBytes": xlsx_bytes})
        sheet_sum = parsed["sheetSummaries"][0]
        self.assertEqual(sheet_sum["formulaCellCount"], 2)
        self.assertEqual(sheet_sum["uncachedFormulaCount"], 1)
        self.assertEqual(sheet_sum["uncachedFormulaCells"], ["B3"])
        self.assertIn("无缓存值公式", parsed["text"])

        staged = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "formulas.xlsx", "rawBytes": xlsx_bytes}]
        )
        att_id = staged[0]["attachmentId"]

        f_res = chat_attachments.inspect_attachment(
            {"attachmentId": att_id, "action": "formulas"}, self.admin_user, "req-formulas"
        )
        self.assertEqual(f_res["formulaCellCount"], 2)
        self.assertEqual(f_res["uncachedFormulaCount"], 1)
        by_coord = {f["coord"]: f for f in f_res["formulas"]}
        self.assertEqual(by_coord["B2"]["formula"], "=SUM(A2:A61)")
        self.assertEqual(by_coord["B2"]["cachedValue"], "60")
        self.assertTrue(by_coord["B2"]["hasCachedValue"])
        self.assertEqual(by_coord["B3"]["formula"], "=A62*2")
        self.assertIsNone(by_coord["B3"]["cachedValue"])
        self.assertFalse(by_coord["B3"]["hasCachedValue"])
        self.assertIn("uncachedFormulaWarning", by_coord["B3"])

        broker, server, thread = self._run_with_loopback_broker()
        try:
            with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                    patch("pandas_runner.native_isolation.native_port", return_value=server.server_port):
                comp = chat_attachments.inspect_attachment(
                    {"attachmentId": att_id, "action": "compute", "targetColumns": ["公式列"]},
                    self.admin_user,
                    "req-compute-formula",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(comp["sum"], 60)
        self.assertEqual(comp["count"], 1)
        self.assertEqual(comp["metrics"]["公式列"]["uncachedFormulaCount"], 1)
        self.assertEqual(comp["metrics"]["公式列"]["uncachedFormulaCells"], ["B3"])
        self.assertTrue(any("B3" in w and "无缓存值公式" in w for w in comp["uncachedFormulaWarnings"]))

    def test_r1_zip_fake_filesize_bomb_doctype_tail_and_linear_redos_resistance(self):
        # 1a) Spoofed ZIP header claiming file_size=10 while actual decompressed XML is 9 MiB -> blocked safely (zero OOM)
        huge_xml = b"<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body>" + (b"A" * (9 * 1024 * 1024)) + b"</w:body></w:document>"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", huge_xml)
        raw_zip = bytearray(buf.getvalue())
        cd_pos = raw_zip.rfind(b"PK\x01\x02")
        struct.pack_into("<I", raw_zip, 22, 10)
        struct.pack_into("<I", raw_zip, cd_pos + 24, 10)
        with self.assertRaises(AiError) as bomb_err:
            document_parser.parse_document(bytes(raw_zip), file_name="bomb.docx")
        self.assertIn(bomb_err.exception.status, {400, 413})

        # 1b) Streaming _safe_zip_read enforces actual decompressed byte ceiling (413 payload_too_large)
        med_xml = b"<w:document>" + (b"B" * (200 * 1024)) + b"</w:document>"
        buf_med = io.BytesIO()
        with zipfile.ZipFile(buf_med, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", med_xml)
        with zipfile.ZipFile(io.BytesIO(buf_med.getvalue()), "r") as zf:
            with self.assertRaises(AiError) as stream_err:
                document_parser._safe_zip_read(zf, "word/document.xml", max_member_bytes=64 * 1024, budget=[0])
        self.assertEqual(stream_err.exception.status, 413)
        self.assertEqual(stream_err.exception.code, "payload_too_large")

        # 2) DOCTYPE placed after 4KB must still be rejected
        late_doctype = b"<!-- " + (b"x" * 5000) + b" --><!DOCTYPE foo><w:document/>"
        buf_dt = io.BytesIO()
        with zipfile.ZipFile(buf_dt, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", late_doctype)
        with self.assertRaises(AiError) as dt_err:
            document_parser.parse_document(buf_dt.getvalue(), file_name="late_dt.docx")
        self.assertEqual(dt_err.exception.status, 400)

        # 3) 50KB unclosed '(' PDF stream parses linearly in < 100ms (zero ReDoS)
        evil_pdf_stream = b"BT " + (b"(" * 50_000) + b" ET"
        t0 = time.monotonic()
        res_txt = document_parser._extract_pdf_text_from_stream(evil_pdf_stream)
        elapsed_pdf = time.monotonic() - t0
        self.assertEqual(res_txt, "")
        self.assertLess(elapsed_pdf, 0.1)

        # 4) 50KB unclosed <table> HTML-XLS parses linearly in < 100ms (zero ReDoS)
        evil_html_xls = ("<table><tr><td>" * 3500).encode("utf-8")
        t1 = time.monotonic()
        parsed_html = document_parser.parse_document(evil_html_xls, file_name="evil.xls")
        elapsed_html = time.monotonic() - t1
        self.assertLess(elapsed_html, 0.1)
        self.assertEqual(parsed_html["kind"], "xls")

    def test_lifecycle_expiry_ephemeral_cascade_scope_and_consumer_receipt_convergence(self):
        csv_bytes = "品名\x00,销量\n测试\x00品,42\n".encode("utf-8")
        staged = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "clean.csv", "rawBytes": csv_bytes}]
        )
        att_id = staged[0]["attachmentId"]
        att_row = m.AiChatAttachment.objects.get(id=att_id)
        self.assertNotIn("\x00", att_row.summary_json)

        with self.assertRaises(AiError) as denied_other:
            chat_attachments.inspect_attachment(
                {"attachmentId": att_id, "action": "structure"}, self.other_user, "req-other"
            )
        self.assertEqual(denied_other.exception.status, 403)

        narrowed_admin = Principal(
            self.admin_user.email,
            self.admin_user.display_name,
            self.admin_user.role,
            {"warehouses": ["华南仓"], "channels": ["京东自营"], "platforms": ["京东"]},
        )
        with self.assertRaises(AiError) as denied_scope:
            chat_attachments.inspect_attachment(
                {"attachmentId": att_id, "action": "structure"}, narrowed_admin, "req-narrow"
            )
        self.assertEqual(denied_scope.exception.status, 403)

        # Consumer HTTP endpoint converges AiError (400 / 503) to completed AiWriteReceipt
        bad_resp = self.call(
            "/api/ai/consumer",
            {"operation": "chat-attachment-inspect", "attachmentId": att_id, "action": "invalid_action"},
            self.admin_user,
            request_id="req-att-bad-400",
        )
        self.assertEqual(bad_resp.status_code, 400)
        rcpt_400 = AiWriteReceipt.objects.get(request_id="req-att-bad-400")
        self.assertEqual(rcpt_400.status, "completed")
        self.assertEqual(rcpt_400.response_status, 400)

        with patch.object(pandas_sandbox, "config", side_effect=pandas_sandbox.unavailable()):
            unavail_resp = self.call(
                "/api/ai/consumer",
                {"operation": "chat-attachment-inspect", "attachmentId": att_id, "action": "compute"},
                self.admin_user,
                request_id="req-att-503",
            )
        self.assertEqual(unavail_resp.status_code, 503)
        rcpt_503 = AiWriteReceipt.objects.get(request_id="req-att-503")
        self.assertEqual(rcpt_503.status, "completed")
        self.assertEqual(rcpt_503.response_status, 503)
        self.assertEqual(rcpt_503.response_payload.get("code"), "sandbox_unavailable")

        # Expired ephemeral conversation blocks attachments, mentions, and evidence
        with mutation(self.admin_user):
            m.AiConversations.objects.filter(id=self.conv.id).update(
                ephemeral_expires_at=timezone.now() - timedelta(minutes=2)
            )
        with self.assertRaises(AiError) as eph_err:
            chat_attachments.inspect_attachment(
                {"attachmentId": att_id, "action": "structure"}, self.admin_user, "req-eph-expired"
            )
        self.assertEqual(eph_err.exception.status, 404)
        m_eph = mentions.search_mentions(self.admin_user, {"conversationId": self.conv.id, "kind": "file"})
        self.assertFalse(any(item["id"] == f"attachment:{att_id}" for item in m_eph["items"]))

        # Restore ephemeral_expires_at to None for attachment expiry & cascade tests
        with mutation(self.admin_user):
            m.AiConversations.objects.filter(id=self.conv.id).update(ephemeral_expires_at=None)
            m.AiChatAttachment.objects.filter(id=att_id).update(
                expires_at=timezone.now() - timedelta(minutes=5)
            )
        with self.assertRaises(AiError) as expired_err:
            chat_attachments.inspect_attachment(
                {"attachmentId": att_id, "action": "structure"}, self.admin_user, "req-expired"
            )
        self.assertEqual(expired_err.exception.code, "attachment_expired")
        self.assertEqual(chat_attachments.prune_expired_attachments(self.admin_user), 1)
        self.assertFalse(m.AiChatAttachment.objects.filter(id=att_id).exists())

        # Deleting AiConversations cascades to AiChatAttachment
        staged2 = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "cascade.csv", "rawBytes": b"a,b\n1,2\n"}]
        )
        att2_id = staged2[0]["attachmentId"]
        with mutation(self.admin_user):
            self.conv.delete()
        self.assertFalse(m.AiChatAttachment.objects.filter(id=att2_id).exists())

    def test_pdf_scanned_page_detection_vision_accounting_and_unknown_status(self):
        pdf_bytes = _build_two_page_scanned_pdf()
        parsed = document_parser.parse_attachment_detailed({"name": "scan.pdf", "rawBytes": pdf_bytes})
        self.assertEqual(parsed["pageCount"], 2)
        self.assertEqual(parsed["scannedPages"], [2])
        self.assertEqual(parsed["scannedOrChartPages"], [2])
        self.assertIn("第 2 页含内嵌图像/扫描内容", parsed["text"])

        imgs = document_parser.extract_pdf_page_images(pdf_bytes, 2)
        self.assertEqual(len(imgs), 1)
        self.assertEqual(imgs[0]["mimeType"], "image/png")
        self.assertTrue(imgs[0]["bytes"].startswith(b"\x89PNG\r\n\x1a\n"))

        with patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": TEST_ENC_KEY}):
            enc_key = encrypt("sk-vision-fixture")
            with mutation(self.admin_user):
                vision_model = m.AiModels.objects.create(
                    id="model-vision-b2",
                    name="视觉模型",
                    protocol="openai_compatible",
                    model_type="vision",
                    model_name="vision-v1",
                    base_url="https://api.openai.com/v1",
                    api_key_encrypted=enc_key,
                    api_key_suffix="ture",
                    is_default_text_model=0,
                    status="enabled",
                    generation_options_json=canonical({
                        "pricing": {
                            "inputPerMillion": 10,
                            "outputPerMillion": 20,
                            "cachedInputPerMillion": 1,
                        }
                    }),
                )

            staged = chat_attachments.stage_conversation_attachments(
                self.admin_user, self.conv, [{"name": "scan.pdf", "rawBytes": pdf_bytes}]
            )
            with patch.object(
                provider,
                "turn",
                return_value={
                    "text": "图片中销售总额为 128,500 元。",
                    "usage": {"prompt_tokens": 100_000, "completion_tokens": 50_000},
                },
            ) as mock_turn:
                vision_res = chat_attachments.inspect_attachment(
                    {"attachmentId": staged[0]["attachmentId"], "action": "pdf_page_vision", "pageNumber": 2},
                    self.admin_user,
                    "req-pdf-vision-2",
                )
            mock_turn.assert_called_once()
            self.assertEqual(vision_res["mode"], "vision")
            self.assertEqual(vision_res["citation"], "[出处：scan.pdf · 第 2 页]")
            self.assertIn("[出处：scan.pdf · 第 2 页]", vision_res["text"])
            self.assertGreater(vision_res["costCents"], 0)

            # Verify model_cost_summary rolls up non-zero tokens & costCents for pdf_page_vision!
            cost_rollup = model_cost_summary.summary(self.admin_user, days=7)
            v_item = next(item for item in cost_rollup["items"] if item["modelId"] == vision_model.id)
            self.assertEqual(v_item["inputTokens"], 100_000)
            self.assertEqual(v_item["outputTokens"], 50_000)
            self.assertEqual(v_item["costCents"], 200)  # 0.1M * 1000 + 0.05M * 2000 = 200 cents

            # Verify post-send transport failure marks receipt status='unknown' (not 'failed')
            post_send_err = transport.ProviderTransportError(
                stage="response_body", reason="timeout", request_started=True
            )
            with patch.object(provider, "turn", side_effect=post_send_err), self.assertRaises(AiError):
                chat_attachments.inspect_attachment(
                    {"attachmentId": staged[0]["attachmentId"], "action": "pdf_page_vision", "pageNumber": 2},
                    self.admin_user,
                    "req-pdf-vision-timeout",
                )
            unknown_rcpt = m.AiChatRequestReceipts.objects.filter(
                client_request_id__startswith="pdf-vision-req-pdf-vision-timeout"
            ).first()
            self.assertIsNotNone(unknown_rcpt)
            self.assertEqual(unknown_rcpt.status, "unknown")

            # Verify pre-connect DNS failure marks receipt status='failed'
            dns_err = transport.ProviderTransportError(
                stage="system_dns", reason="timeout", request_started=False
            )
            with patch.object(provider, "turn", side_effect=dns_err), self.assertRaises(AiError):
                chat_attachments.inspect_attachment(
                    {"attachmentId": staged[0]["attachmentId"], "action": "pdf_page_vision", "pageNumber": 2},
                    self.admin_user,
                    "req-pdf-vision-dns",
                )
            dns_rcpt = m.AiChatRequestReceipts.objects.filter(
                client_request_id__startswith="pdf-vision-req-pdf-vision-dns"
            ).first()
            self.assertIsNotNone(dns_rcpt)
            self.assertEqual(dns_rcpt.status, "failed")

    def test_mentions_scoping_versions_and_balanced_quota(self):
        with mutation(self.admin_user):
            # Create 15 owned active projects to verify balanced quota does not starve attachments or products
            for idx in range(15):
                proj = m.AiProject.objects.create(
                    id=f"proj-admin-{idx}",
                    owner_email=self.admin_user.email.lower(),
                    name=f"志高直饮机复盘-{idx}",
                    description="Q4 经营专题",
                    status="active",
                )
                if idx == 0:
                    m.AiProjectFile.objects.create(
                        id="pf-admin-1",
                        project=proj,
                        file_name="直饮机口径.xlsx",
                        parsed_summary="1个表 · 50行",
                    )
            proj_scoped = m.AiProject.objects.create(
                id="proj-scoped-1",
                owner_email=self.scoped_user.email.lower(),
                name="单店周报项目",
                description="本店数据",
                status="active",
            )
            m.AiProjectFile.objects.create(
                id="pf-scoped-1",
                project=proj_scoped,
                file_name="本店清单.csv",
                parsed_summary="1个表 · 20行",
            )
            kb_doc = m.AiKnowledgeDocument.objects.create(
                id="kb-doc-1",
                title="净水器规格手册",
                file_name="spec.pdf",
                brand="志高",
                category="直饮机",
                version="2.0",
                status="active",
            )
            m.AiKnowledgeChunk.objects.create(
                id="kb-chunk-1",
                document=kb_doc,
                chunk_index=0,
                product_code="ZG-70L",
                brand="志高",
                category="直饮机",
                heading_path="核心参数",
                content="额定功率 2200W",
                content_sha256="a" * 64,
            )

        chat_attachments.stage_conversation_attachments(
            self.admin_user,
            self.conv,
            [{"name": "周报底稿.xlsx", "rawBytes": _build_xlsx_with_cells("S", [(1, [{"coord": "A1", "value": "x"}])])}],
        )

        # Even with 15 projects and limit=12, attachments, project files, and KB products are all represented!
        resp_admin = self.call_get(
            "/api/ai/mentions",
            f"conversationId={self.conv.id}&limit=12",
            self.admin_user,
        )
        self.assertEqual(resp_admin.status_code, 200, resp_admin.content)
        data_admin = resp_admin.json()
        self.assertFalse(data_admin["scoped"])
        self.assertEqual(len(data_admin["items"]), 12)
        self.assertTrue(any(item["id"].startswith("attachment:") and item["version"] == "v1" for item in data_admin["items"]))
        self.assertTrue(any(item["kind"] == "project" for item in data_admin["items"]))
        self.assertTrue(any(item["id"] == "project-file:pf-admin-1" for item in data_admin["items"]))
        self.assertTrue(any(item["id"] == "product:ZG-70L" for item in data_admin["items"]))
        self.assertNotIn("project:proj-scoped-1", {item["id"] for item in data_admin["items"]})

        # Scoped single-shop analyst must NOT see global KB docs, global KB products, or admin's projects
        resp_scoped = self.call_get("/api/ai/mentions", "limit=20", self.scoped_user)
        self.assertEqual(resp_scoped.status_code, 200, resp_scoped.content)
        data_scoped = resp_scoped.json()
        self.assertTrue(data_scoped["scoped"])
        ids_scoped = {item["id"] for item in data_scoped["items"]}
        self.assertIn("project:proj-scoped-1", ids_scoped)
        self.assertIn("project-file:pf-scoped-1", ids_scoped)
        self.assertNotIn("kb-doc:kb-doc-1", ids_scoped)
        self.assertNotIn("product:ZG-70L", ids_scoped)

    def test_evidence_minting_and_live_reauthorization_full_cost_redaction(self):
        for sensitive in (
            "cost", "costAmountCents", "grossProfitCents", "grossMarginBps", "margin_rate",
            "purchasePrice", "breakEvenRoi", "break_even_roi", "settlementPrice", "inventoryValue",
            "supplierName", "supplier", "货品成本", "毛利率", "采购价", "采购单价",
            "保本ROI", "结算价", "货值", "库存货值", "供应商", "小毛利",
        ):
            self.assertTrue(evidence.is_cost_sensitive_key(sensitive), sensitive)
        for safe in ("customerCount", "netSalesCents", "allocatedAmountCents", "listUnitPriceCents", "returnRate", "净销售额", "客单价", "退货率"):
            self.assertFalse(evidence.is_cost_sensitive_key(safe), safe)

        traces = [
            {"status": "failed", "toolName": "get_sales_summary", "result": {"data": {"netSalesCents": 999}}},
            {
                "status": "succeeded",
                "toolName": "get_sales_summary",
                "arguments": {"startDate": "2026-12-01", "endDate": "2026-12-07", "shopName": "志高商用设备旗舰店"},
                "result": {
                    "source": {"domain": "sales"},
                    "dataCutoffDate": "2026-12-07",
                    "sourceRevision": "rev-1207",
                    "data": {
                        "summary": {
                            "netSalesCents": 1000000,
                            "costAmountCents": 600000,
                            "grossProfitCents": 400000,
                            "grossMarginBps": 4000,
                            "breakEvenRoi": 2.5,
                            "netQuantity": 100,
                        },
                        "items": [
                            {
                                "店铺": "志高商用设备旗舰店",
                                "净销售额": 10000,
                                "货品成本": 6000,
                                "毛利额": 4000,
                                "毛利率": "40.00%",
                                "保本ROI": 2.5,
                                "结算价": 60,
                                "货值": 120000,
                                "供应商": "测试工厂",
                                "extraJson": '{"sales":100,"profit":40,"supplier":"工厂A"}',
                            }
                        ],
                    },
                },
            },
            {
                "status": "succeeded",
                "toolName": "inspect_chat_attachment",
                "arguments": {"fileName": "成本明细.xlsx", "action": "compute"},
                "result": {
                    "data": {
                        "columnsSummary": [
                            {"column": "净销售额", "sum": 100000},
                            {"column": "货品成本", "sum": 60000},
                            {"column": "采购单价", "sum": 350},
                        ]
                    }
                },
            },
        ]
        minted = evidence.mint_evidence_items(traces, can_view_cost=True)
        self.assertEqual(len(minted), 2)
        self.assertEqual(minted[0]["evidenceId"], "#E1")
        self.assertEqual(minted[1]["evidenceId"], "#E2")

        with mutation(self.admin_user):
            msg = m.AiConversationMessages.objects.create(
                id="msg-b2-ev-1",
                conversation_id=self.conv.id,
                role="assistant",
                content="本期净销售额 1.00 万元 [#E1]。",
                execution_json=canonical({"evidenceItems": minted}),
                ordinal=1,
            )

        # 1) Owner with cost permission sees full evidence
        ok_resp = self.call_get(f"/api/ai/evidence/{msg.id}", "evidenceId=%23E1", self.admin_user)
        self.assertEqual(ok_resp.status_code, 200, ok_resp.content)
        self.assertFalse(ok_resp.json()["costRedacted"])

        # 2) Uppercase canViewCost=FALSE strips ALL cost/breakEven/settlement/inventoryValue/supplier/nested JSON/columnsSummary rows
        redacted_resp = self.call_get(f"/api/ai/evidence/{msg.id}", "canViewCost=FALSE", self.admin_user)
        self.assertEqual(redacted_resp.status_code, 200, redacted_resp.content)
        r_body = redacted_resp.json()
        self.assertTrue(r_body["costRedacted"])
        ev1 = r_body["items"][0]
        for forbidden_col in ("货品成本", "毛利额", "毛利率", "保本ROI", "结算价", "货值", "供应商"):
            self.assertNotIn(forbidden_col, ev1["columns"])
            self.assertNotIn(forbidden_col, ev1["sampleRows"][0])
        nested_parsed = json.loads(ev1["sampleRows"][0]["extraJson"])
        self.assertEqual(nested_parsed, {"sales": 100})
        for metric in ev1["metrics"]:
            self.assertFalse(evidence.is_cost_sensitive_key(metric["key"]))

        # #E2 columnsSummary descriptor rows for 货品成本 & 采购单价 must be completely evicted!
        ev2 = r_body["items"][1]
        remaining_cols = [r.get("column") for r in ev2["sampleRows"]]
        self.assertEqual(remaining_cols, ["净销售额"])

        # 3) Invalid canViewCost value returns 400
        bad_param_resp = self.call_get(f"/api/ai/evidence/{msg.id}", "canViewCost=maybe", self.admin_user)
        self.assertEqual(bad_param_resp.status_code, 400)

        # 4) Principal(can_view_cost=False) without query param -> still redacted
        no_cost_principal = Principal(
            self.admin_user.email,
            self.admin_user.display_name,
            self.admin_user.role,
            self.admin_user.scope,
            can_view_cost=False,
        )
        direct_redacted = evidence.get_message_evidence(no_cost_principal, msg.id, {"evidenceId": "#E1"})
        self.assertTrue(direct_redacted["costRedacted"])
        self.assertNotIn("货品成本", direct_redacted["items"][0]["sampleRows"][0])

        # 5) Scope-narrowed principal -> 403; other user -> 403
        narrowed_principal = Principal(
            self.admin_user.email,
            self.admin_user.display_name,
            self.admin_user.role,
            {"warehouses": ["华南仓"], "channels": ["京东自营"], "platforms": ["京东"]},
        )
        with self.assertRaises(AiError) as scope_denied:
            evidence.get_message_evidence(narrowed_principal, msg.id, {})
        self.assertEqual(scope_denied.exception.status, 403)
        other_resp = self.call_get(f"/api/ai/evidence/{msg.id}", "", self.other_user)
        self.assertEqual(other_resp.status_code, 403)

    def test_r2_single_col_cost_compute_redaction_deep_nesting_utf16_doctype_and_long_chinese_nunique(self):
        # 1) Single-column compute(targetColumns=["货品成本"]) -> top-level sum=60000 MUST NOT leak when can_view_cost=False
        self.assertTrue(evidence.is_cost_sensitive_key("COGSAmount"))
        self.assertTrue(evidence.is_cost_sensitive_key("进货价"))
        self.assertTrue(evidence.is_cost_sensitive_key("净利"))
        self.assertTrue(evidence.is_cost_sensitive_key("供货商"))

        cost_compute_trace = [
            {
                "status": "succeeded",
                "toolName": "inspect_chat_attachment",
                "arguments": {"fileName": "成本表.xlsx", "action": "compute"},
                "result": {
                    "data": {
                        "totalRows": 3,
                        "totalDataRows": 2,
                        "count": 2,
                        "sum": 60000,
                        "mean": 30000,
                        "max": 40000,
                        "maxCell": "A3",
                        "metrics": {
                            "货品成本": {"count": 2, "sum": 60000, "mean": 30000, "max": 40000, "maxCell": "A3"}
                        },
                        "columnsSummary": [
                            {"column": "货品成本", "count": 2, "sum": 60000, "max": 40000}
                        ],
                    }
                },
            }
        ]
        minted_cost = evidence.mint_evidence_items(cost_compute_trace, can_view_cost=True)
        # Generic unprefixed sum/mean/max must NOT be duplicated into metrics alongside 货品成本.sum
        self.assertNotIn("sum", {m_item["key"] for m_item in minted_cost[0]["metrics"]})
        redacted_cost, did_redact = evidence._redact_evidence_item(minted_cost[0])
        self.assertTrue(did_redact)
        remaining_keys = {m_item["key"] for m_item in redacted_cost["metrics"]}
        self.assertEqual(remaining_keys, {"totalRows", "totalDataRows"})
        self.assertNotIn("60000", json.dumps(redacted_cost, ensure_ascii=False))
        self.assertEqual(redacted_cost["sampleRows"], [])

        # Historical safety net: even if legacy evidenceItem had totalRows + unprefixed sum alongside 货品成本.sum, sum is stripped
        legacy_item = {
            "evidenceId": "#E1",
            "metrics": [
                {"key": "totalRows", "label": "totalRows", "value": 3, "isCostSensitive": False},
                {"key": "货品成本.sum", "label": "货品成本.sum", "value": 60000, "isCostSensitive": True},
                {"key": "sum", "label": "sum", "value": 60000, "isCostSensitive": False},
            ],
            "columns": [],
            "sampleRows": [],
        }
        legacy_cleaned, legacy_red = evidence._redact_evidence_item(legacy_item)
        self.assertTrue(legacy_red)
        self.assertEqual([m_item["key"] for m_item in legacy_cleaned["metrics"]], ["totalRows"])

        # Non-finite float filter value on eq operator rejected with 400
        staged_flt = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "flt_nan.csv", "rawBytes": b"a\n1\n"}]
        )
        with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                self.assertRaises(AiError) as nan_err:
            chat_attachments.inspect_attachment(
                {
                    "attachmentId": staged_flt[0]["attachmentId"],
                    "action": "compute",
                    "filters": [{"column": "a", "op": "eq", "value": float("nan")}],
                },
                self.admin_user,
                "req-nan-flt",
            )
        self.assertEqual(nan_err.exception.status, 400)

        # Also verify pure non-cost metric preserves "isCostSensitive": False and does NOT trigger false had_redaction=True
        pure_sales_trace = [
            {
                "status": "succeeded",
                "toolName": "get_sales_summary",
                "result": {"data": {"summary": {"netSalesCents": 500000, "netQuantity": 50}}},
            }
        ]
        minted_sales = evidence.mint_evidence_items(pure_sales_trace, can_view_cost=True)
        cleaned_sales, sales_redacted = evidence._redact_evidence_item(minted_sales[0])
        self.assertFalse(sales_redacted)
        self.assertEqual(cleaned_sales["metrics"][0]["isCostSensitive"], False)

        # 2) 9-level deep nested dict fail-closed redaction
        deep_obj: Any = {"profit": 9999}
        for lvl in range(10):
            deep_obj = {f"n{lvl}": deep_obj}
        redacted_deep, deep_hit = evidence._redact_nested_value(deep_obj)
        self.assertTrue(deep_hit)
        self.assertNotIn("9999", json.dumps(redacted_deep, ensure_ascii=False))
        self.assertIn("[已按成本权限脱敏]", json.dumps(redacted_deep, ensure_ascii=False))

        # 3) UTF-16LE / UTF-16BE <!DOCTYPE <!ENTITY>> XML must be rejected with 400
        for enc in ("utf-16-le", "utf-16-be"):
            bom = b"\xff\xfe" if enc == "utf-16-le" else b"\xfe\xff"
            xml_bytes = bom + '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><w:document/>'.encode(enc)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("word/document.xml", xml_bytes)
            with self.assertRaises(AiError) as utf16_err:
                document_parser.parse_document(buf.getvalue(), file_name="utf16_xxe.docx")
            self.assertEqual(utf16_err.exception.status, 400)

        # HTML5 .xls with omitted </td></tr> closing tags parses all cells cleanly
        html5_xls = b"<table><tr><td>SKU<td>Sales<tr><td>ZG-1<td>100<tr><td>ZG-2<td>200</table>"
        parsed_html5 = document_parser.parse_document(html5_xls, file_name="html5.xls")
        self.assertEqual(parsed_html5["rowCount"], 3)
        self.assertIn("ZG-2", parsed_html5["text"])

        # 4) Cross-chunk (>1800 rows) 150-char Chinese product names sharing first 120 chars -> exact hash nunique without collision or 24KB overflow
        long_prefix = "志高商用全自动步进式开水器智能双温直饮机豪华旗舰款企业学校工厂医院专用不锈钢机身节能省电大容量定制型号" * 3  # >140 chars
        lines = ["商品全称,销量"]
        for i in range(2000):
            suffix = f"后缀编号-{i % 45:02d}"
            lines.append(f"{long_prefix}{suffix},1")
        staged_long = chat_attachments.stage_conversation_attachments(
            self.admin_user,
            self.conv,
            [{"name": "long_cn_names.csv", "rawBytes": "\n".join(lines).encode("utf-8")}],
        )
        broker, server, thread = self._run_with_loopback_broker()
        try:
            with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                    patch("pandas_runner.native_isolation.native_port", return_value=server.server_port):
                res_long = chat_attachments.inspect_attachment(
                    {
                        "attachmentId": staged_long[0]["attachmentId"],
                        "action": "compute",
                        "targetColumns": ["商品全称"],
                        "metrics": ["nunique"],
                    },
                    self.admin_user,
                    "req-long-cn-nunique",
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(res_long["chunkCount"], 2)
        self.assertEqual(res_long["nunique"], 45)
        self.assertEqual(res_long["metrics"]["商品全称"]["nunique"], 45)

    def test_r3_bomless_utf16be_doctype_pypdf_filter_array_bomb_and_truncated_json_fallback(self):
        import sys
        import types

        # 1) BOM-less UTF-16-BE <!DOCTYPE> XML MUST be rejected with 400 (never bypassed by little-endian utf-16 break)
        bomless_be = '<!DOCTYPE foo [<!ENTITY xxe "boom">]><w:document/>'.encode("utf-16-be")
        buf_be = io.BytesIO()
        with zipfile.ZipFile(buf_be, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", bomless_be)
        with self.assertRaises(AiError) as be_err:
            document_parser.parse_document(buf_be.getvalue(), file_name="bomless_be.docx")
        self.assertEqual(be_err.exception.status, 400)

        # 2) Mock pypdf with /Filter ["/FlateDecode"] decompression bomb MUST trigger 413 without calling get_data()
        class _FakeXObj:
            def __init__(self, flt, raw_data):
                self._meta = {
                    "/Subtype": "/Image",
                    "/Width": 100,
                    "/Height": 100,
                    "/BitsPerComponent": 8,
                    "/ColorSpace": "/DeviceRGB",
                    "/Filter": flt,
                }
                self._data = raw_data

            def get(self, k, default=None):
                return self._meta.get(k, default)

            def get_data(self):
                raise AssertionError("unbounded obj.get_data() must never be called")

        class _FakePage:
            def __init__(self, xobj):
                self._xobj = xobj

            def get(self, k, default=None):
                return {"/XObject": {"/Im1": self._xobj}} if k == "/Resources" else default

        # Compress 33 MiB of zeros (> MAX_PDF_IMAGE_PIXELS_BYTES=32 MiB) into tiny FlateDecode stream
        bomb_stream = zlib.compress(b"\x00" * (33 * 1024 * 1024))
        fake_mod = types.ModuleType("pypdf")

        class _BombReader:
            is_encrypted = False

            def __init__(self, _stream):
                self.pages = [_FakePage(_FakeXObj(["/FlateDecode"], bomb_stream))]

        fake_mod.PdfReader = _BombReader  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"pypdf": fake_mod}):
            with self.assertRaises(AiError) as pdf_bomb_err:
                document_parser.extract_pdf_page_images(b"%PDF-1.4\n%%EOF", 1)
        self.assertEqual(pdf_bomb_err.exception.status, 413)

        # Multi-filter array ["/FlateDecode", "/ASCII85Decode"] must be rejected with 400
        class _MultiFilterReader:
            is_encrypted = False

            def __init__(self, _stream):
                self.pages = [_FakePage(_FakeXObj(["/FlateDecode", "/ASCII85Decode"], b"abc"))]

        fake_mod.PdfReader = _MultiFilterReader  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"pypdf": fake_mod}):
            with self.assertRaises(AiError) as mf_err:
                document_parser.extract_pdf_page_images(b"%PDF-1.4\n%%EOF", 1)
        self.assertEqual(mf_err.exception.status, 400)

        # 3) Truncated JSON >120 chars offset with 12-char Chinese word containing 成本 and space-separated "purchase price"
        pad = "a" * 150
        trunc_zh = '{"note":"' + pad + '","商品名称说明信息货成本额":888'
        clean_zh, hit_zh = evidence._redact_nested_value(trunc_zh)
        self.assertTrue(hit_zh)
        self.assertEqual(clean_zh, "[已按成本权限脱敏]")

        trunc_en = '{"note":"' + pad + '","purchase price":123'
        clean_en, hit_en = evidence._redact_nested_value(trunc_en)
        self.assertTrue(hit_en)
        self.assertEqual(clean_en, "[已按成本权限脱敏]")

        trunc_safe = '{"note":"' + pad + '","netSalesCents":100'
        clean_safe, hit_safe = evidence._redact_nested_value(trunc_safe)
        self.assertFalse(hit_safe)
        self.assertEqual(clean_safe, trunc_safe)

        # 4) Huge int causing float() OverflowError in numeric comparison filter -> 400
        staged_ov = chat_attachments.stage_conversation_attachments(
            self.admin_user, self.conv, [{"name": "ov.csv", "rawBytes": b"a\n1\n"}]
        )
        with patch.object(pandas_sandbox, "config", return_value=(BROKER_KEY, IMAGE_DIGEST)), \
                self.assertRaises(AiError) as ov_err:
            chat_attachments.inspect_attachment(
                {
                    "attachmentId": staged_ov[0]["attachmentId"],
                    "action": "compute",
                    "filters": [{"column": "a", "op": "gt", "value": 10**400}],
                },
                self.admin_user,
                "req-overflow-flt",
            )
        self.assertEqual(ov_err.exception.status, 400)
