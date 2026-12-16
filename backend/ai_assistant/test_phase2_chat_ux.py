"""Tests for Phase 2 Batch 1: document_parser, archive/rewind/fork/compress, and pre-first-byte retry/fallback."""
from __future__ import annotations

import base64
import io
import json
import zipfile
import zlib
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from access_control.models import AccessRole, AppUser
from sales.auth import Principal

from . import chat, document_parser, models as m, transport
from .control_models import AiDataRevision, AiWriteAuthority
from .policy import AiError, canonical
from .secrets import encrypt


def _build_synthetic_docx(heading: str, paragraph: str, table_rows: list[list[str]]) -> bytes:
    tbl_xml = "<w:tbl>" + "".join(
        "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{cell}</w:t></w:r></w:p></w:tc>" for cell in row) + "</w:tr>"
        for row in table_rows
    ) + "</w:tbl>"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
        f'<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>{heading}</w:t></w:r></w:p>'
        f'<w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p>'
        f"{tbl_xml}"
        "</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
    return buf.getvalue()


def _build_synthetic_xlsx(sheet_name: str, rows: list[list[str | int]]) -> bytes:
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in shared_idx:
            shared_idx[s] = len(shared)
            shared.append(s)
        return shared_idx[s]

    row_xmls = []
    for r_i, row in enumerate(rows, start=1):
        cells = []
        for c_i, val in enumerate(row):
            col = chr(ord("A") + c_i)
            if isinstance(val, int):
                cells.append(f'<c r="{col}{r_i}"><v>{val}</v></c>')
            else:
                cells.append(f'<c r="{col}{r_i}" t="s"><v>{intern(str(val))}</v></c>')
        row_xmls.append(f'<row r="{r_i}">{"".join(cells)}</row>')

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


def _build_synthetic_pdf(text_line: str) -> bytes:
    stream_body = f"BT /F1 12 Tf 72 720 Td ({text_line}) Tj ET".encode("latin-1")
    compressed = zlib.compress(stream_body)
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Page >> endobj\n"
        b"2 0 obj << /Filter /FlateDecode /Length "
        + str(len(compressed)).encode("ascii")
        + b" >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF"
    )


class DocumentParserTests(TestCase):
    def test_docx_xlsx_csv_pdf_md_parsing(self):
        docx_bytes = _build_synthetic_docx(
            "产品规格说明",
            "志高直饮机额定功率 2200W，净重 18kg。",
            [["型号", "制热能力"], ["ZG-70L", "70L/H"]],
        )
        docx_res = document_parser.parse_document(docx_bytes, file_name="manual.docx")
        self.assertEqual(docx_res["kind"], "docx")
        self.assertIn("产品规格说明", docx_res["text"])
        self.assertIn("ZG-70L", docx_res["text"])
        self.assertEqual(len(docx_res["sections"]), 1)

        xlsx_bytes = _build_synthetic_xlsx("价格清单", [["编码", "单价元"], ["SKU-1", 1299], ["SKU-2", 1899]])
        xlsx_res = document_parser.parse_document(xlsx_bytes, file_name="prices.xlsx")
        self.assertEqual(xlsx_res["kind"], "xlsx")
        self.assertEqual(xlsx_res["sheetCount"], 1)
        self.assertEqual(xlsx_res["rowCount"], 3)
        self.assertIn("SKU-1", xlsx_res["text"])
        self.assertIn("1299", xlsx_res["text"])

        csv_bytes = "店铺,净销售额\n志高旗舰店,58200\n".encode("gb18030")
        csv_res = document_parser.parse_document(csv_bytes, file_name="sales.csv")
        self.assertEqual(csv_res["kind"], "csv")
        self.assertIn("志高旗舰店", csv_res["text"])

        pdf_bytes = _build_synthetic_pdf("TERUISI ZG-70L 2200W Spec")
        pdf_res = document_parser.parse_document(pdf_bytes, file_name="spec.pdf")
        self.assertEqual(pdf_res["kind"], "pdf")
        self.assertEqual(pdf_res["pageCount"], 1)
        self.assertIn("TERUISI ZG-70L 2200W Spec", pdf_res["text"])

    def test_rejects_xxe_doctype_and_path_traversal(self):
        bad_buf = io.BytesIO()
        with zipfile.ZipFile(bad_buf, "w") as zf:
            zf.writestr("word/document.xml", b'<!DOCTYPE foo [<!ENTITY xxe "boom">]><w:document/>')
        with self.assertRaises(AiError):
            document_parser.parse_document(bad_buf.getvalue(), file_name="evil.docx")

        trav_buf = io.BytesIO()
        with zipfile.ZipFile(trav_buf, "w") as zf:
            zf.writestr("../escape.xml", b"<x/>")
        with self.assertRaises(AiError):
            document_parser.parse_document(trav_buf.getvalue(), file_name="trav.docx")


@override_settings(
    DJANGO_PROCESS_ROLE="development",
    DJANGO_ENVIRONMENT="test",
    AI_WRITE_AUTHORITY_EPOCH="ab3213bd-2e10-4da1-b7a9-b0127eb76aaf",
    AI_WRITE_CUTOVER_ID="phase2-fixture",
)
class Phase2ChatControlsAndRetryTests(TestCase):
    def setUp(self):
        AiDataRevision.objects.get_or_create(domain="ai-assistant")
        AiWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": "ab3213bd-2e10-4da1-b7a9-b0127eb76aaf",
                "cutover_id": "phase2-fixture",
                "migration_verify_run_id": "phase2-verify",
                "activated_at": timezone.now(),
            },
        )
        AccessRole.objects.get_or_create(
            code="admin",
            defaults={"label": "admin", "description": "admin", "rank": 3, "permissions": []},
        )
        AppUser.objects.update_or_create(
            email="owner@example.invalid",
            defaults={
                "display_name": "Owner",
                "role_id": "admin",
                "scope": None,
                "created_at": timezone.now(),
                "updated_at": timezone.now(),
            },
        )
        self.principal = Principal("owner@example.invalid", "Owner", "admin", None)
        with patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "phase2-synthetic-encryption-key-0123456789abcdef"}):
            encrypted = encrypt("sk-synthetic-phase2-key")
        self.primary_model = m.AiModels.objects.create(
            id="model-primary",
            name="主力模型",
            protocol="openai_compatible",
            model_type="text",
            model_name="primary-v1",
            base_url="https://api.openai.com/v1",
            api_key_encrypted=encrypted,
            api_key_suffix="key",
            is_default_text_model=1,
            status="enabled",
            max_tokens=4096,
            max_tool_rounds=8,
            max_total_tool_calls=12,
            generation_options_json=canonical({"retryMaxAttempts": 2, "fallbackModelId": "model-fallback"}),
        )
        self.fallback_model = m.AiModels.objects.create(
            id="model-fallback",
            name="备用模型",
            protocol="openai_compatible",
            model_type="text",
            model_name="fallback-v1",
            base_url="https://api.openai.com/v1",
            api_key_encrypted=encrypted,
            api_key_suffix="key",
            is_default_text_model=0,
            status="enabled",
            max_tokens=4096,
            max_tool_rounds=8,
            max_total_tool_calls=12,
            generation_options_json="{}",
        )
        self.conv = m.AiConversations.objects.create(
            id="conv-phase2-1",
            title="直饮机复盘",
            model_id=self.primary_model.id,
            created_by=self.principal.email,
        )
        m.AiConversationScopes.objects.create(conversation=self.conv, scope_json="null")
        m.AiConversationWorkspace.objects.create(conversation=self.conv, module_key="ai", page_context_json="null")
        self.m1 = chat.append(self.conv.id, "user", "查 2026-11-01 至 2026-11-30 直饮机销售")
        self.m2 = chat.append(self.conv.id, "assistant", "2026-11-01 至 2026-11-30 直饮机净销售额 128.5 万元，大毛利率 42.3%，退货率 6.2%。")
        self.m3 = chat.append(self.conv.id, "user", "对比一下开水器")
        self.m4 = chat.append(self.conv.id, "assistant", "开水器同期净销售额 64.2 万元，大毛利率 38.1%。")

    def test_archive_and_unarchive_filter_listing(self):
        before = chat.listing({"workspaceModule": "ai"}, self.principal)
        self.assertEqual(len(before["items"]), 1)
        self.assertEqual(before["archivedCount"], 0)

        chat.archive({"action": "archive", "conversationId": self.conv.id}, self.principal)
        active_list = chat.listing({"workspaceModule": "ai"}, self.principal)
        self.assertEqual(len(active_list["items"]), 0)
        self.assertEqual(active_list["archivedCount"], 1)

        archived_list = chat.listing({"workspaceModule": "ai", "archived": "1"}, self.principal)
        self.assertEqual(len(archived_list["items"]), 1)
        self.assertIsNotNone(archived_list["items"][0]["archivedAt"])

        chat.archive({"action": "unarchive", "conversationId": self.conv.id}, self.principal)
        restored = chat.listing({"workspaceModule": "ai"}, self.principal)
        self.assertEqual(len(restored["items"]), 1)
        self.assertEqual(restored["archivedCount"], 0)

    def test_rewind_soft_supersedes_without_deleting_audit_rows(self):
        res = chat.rewind(
            {"action": "rewind", "conversationId": self.conv.id, "messageId": self.m2.id, "inclusive": False},
            self.principal,
        )
        self.assertEqual(res["supersededCount"], 2)
        visible = chat.messages({"conversationId": self.conv.id}, self.principal)
        self.assertEqual([item["id"] for item in visible["items"]], [self.m1.id, self.m2.id])
        # Underlying DB rows are preserved (never hard deleted)
        self.assertEqual(m.AiConversationMessages.objects.filter(conversation_id=self.conv.id).count(), 4)

    def test_fork_copies_prefix_into_new_branch(self):
        forked = chat.fork(
            {"action": "fork", "conversationId": self.conv.id, "messageId": self.m2.id},
            self.principal,
        )
        self.assertEqual(forked["copiedMessages"], 2)
        new_id = forked["item"]["id"]
        self.assertNotEqual(new_id, self.conv.id)
        self.assertIn("分支", forked["item"]["title"])
        msgs = chat.messages({"conversationId": new_id}, self.principal)
        self.assertEqual(len(msgs["items"]), 2)
        self.assertEqual(msgs["items"][0]["content"], self.m1.content)

    def test_compress_context_preserves_numbers_and_seeds_next_context(self):
        compressed = chat.compress_context({"action": "compress", "conversationId": self.conv.id}, self.principal)
        self.assertEqual(compressed["compressedCount"], 4)
        self.assertIn(chat.CONTEXT_SUMMARY_MARKER, compressed["message"]["content"])
        self.assertIn("128.5 万元", compressed["message"]["content"])
        self.assertIn("2026-11-01", compressed["message"]["content"])

        chat.append(self.conv.id, "user", "继续按店铺拆解")
        frames = chat._context(self.conv, self.principal, "继续按店铺拆解", private_context=False)
        self.assertEqual(len(frames), 3)
        self.assertIn(chat.CONTEXT_SUMMARY_MARKER, frames[0]["content"])
        self.assertEqual(frames[2]["content"], "继续按店铺拆解")

    def test_chat_documents_parsed_and_pre_first_byte_retry_plus_fallback(self):
        csv_b64 = base64.b64encode("SKU,销量\nSKU-A,42\n".encode("utf-8")).decode("ascii")
        calls = []

        def fake_turn(model, frames, system, tools, **kwargs):
            calls.append((model.id, frames[-1]["content"]))
            if len(calls) <= 3:
                raise transport.ProviderHttpError(429, b"", retry_after_seconds=2)
            return {
                "text": "已读取 CSV 并切换到备用模型完成分析。",
                "calls": [],
                "frame": {"role": "assistant", "content": "已读取 CSV 并切换到备用模型完成分析。"},
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
                "stopReason": "stop",
                "truncated": False,
            }

        events = []
        with patch.object(chat, "_rate_limit_sleep", lambda _s: None), \
             patch.object(chat.transport, "catalog", return_value=[]), \
             patch.object(chat.provider, "turn", side_effect=fake_turn), \
             patch.dict("os.environ", {"AI_SECRET_ENCRYPTION_KEY": "phase2-synthetic-encryption-key-0123456789abcdef"}):
            result = chat.answer(
                {
                    "clientRequestId": "phase2-doc-retry-1",
                    "conversationId": self.conv.id,
                    "workspaceModule": "ai",
                    "modelId": self.primary_model.id,
                    "message": "分析这份销量表",
                    "documents": [{"name": "sku-sales.csv", "mimeType": "text/csv", "base64": csv_b64}],
                },
                self.principal,
                "req-phase2-1",
                on_event=lambda ev, val: events.append((ev, val)),
            )

        # 1 initial + 2 retries on primary + 1 fallback attempt = 4 calls
        self.assertEqual([c[0] for c in calls], [
            self.primary_model.id,
            self.primary_model.id,
            self.primary_model.id,
            self.fallback_model.id,
        ])
        self.assertIn("<uploaded_documents>", calls[0][1])
        self.assertIn("SKU-A", calls[0][1])
        self.assertEqual(result["execution"]["transientRetries"], 2)
        self.assertEqual(result["execution"]["fallbackModelId"], self.fallback_model.id)
        phases = [val.get("phase") for ev, val in events if ev == "status"]
        self.assertIn("retry", phases)
        self.assertIn("fallback", phases)
