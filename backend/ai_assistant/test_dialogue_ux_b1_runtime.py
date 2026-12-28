"""Focused regression tests for Batch 1 Step 1.2:
- B1-6: Full-query model code extraction (no 80/180-char hard truncation, ReDoS-free) + similar-suffix/dot/1-char anti-bleed
- B1-6: Knowledge-base search read-only bypass + ingest/reindex external lock removal & receipt convergence + row-locked safe writeback
- B1-6: Removal of legacy assistant name from backend default globalPrompt
- B1-8: Pi transport 5-level fault classification + strict identity type check + bounded read-only state-poll recovery with lease-expiry/deadline guards
"""
from __future__ import annotations

import base64
import http.client
import os
import secrets
import time
from datetime import timedelta
from unittest.mock import Mock, patch

from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from access_control.models import AppUser
from ai_assistant import (
    configuration,
    embedding_client,
    knowledge,
    knowledge_rag,
    models as m,
    pi_service as service,
    pi_transport,
    pi_worker as worker,
    prompt_settings,
)
from ai_assistant.control_models import AiDataRevision, AiMutationAudit, AiWriteReceipt
from ai_assistant.knowledge_rag_models import AiKnowledgeChunk, AiKnowledgeDocument
from ai_assistant.pi_models import PiDispatch, PiOperation, PiSession
from ai_assistant.policy import AiError, Principal, canonical
from ai_assistant import tests as domain


class PromptSettingsDefaultNameTests(SimpleTestCase):
    def test_default_global_prompt_replaces_legacy_name(self):
        prompt = prompt_settings.DEFAULT_CONFIG["globalPrompt"]
        self.assertIn("你是智能管理系统 AI 助理，面向内部运营同事。", prompt)
        self.assertNotIn("小特", prompt)


class KnowledgeModelExtractionTests(TestCase):
    user = domain.AiDomainTests.user

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self._old_key = os.environ.get("AI_SECRET_ENCRYPTION_KEY")
        os.environ["AI_SECRET_ENCRYPTION_KEY"] = "teruisi-b1-step12-kb-test-key-32bytes!!"
        now = timezone.now()
        AppUser.objects.get_or_create(
            email="kb-admin@teruisi.local",
            defaults={
                "display_name": "KB Admin",
                "role_id": "admin",
                "status": "active",
                "created_at": now,
                "updated_at": now,
            },
        )
        self.admin = Principal(
            email="kb-admin@teruisi.local",
            display_name="KB Admin",
            role="admin",
            scope=None,
        )

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("AI_SECRET_ENCRYPTION_KEY", None)
        else:
            os.environ["AI_SECRET_ENCRYPTION_KEY"] = self._old_key

    def test_extract_model_codes_handles_compound_suffixes_skus_stopwords_and_long_queries(self):
        filler = "请结合近期京东渠道销售表现与客服反馈做个完整核对，" * 12  # > 260 chars
        raw_query = (
            f"{filler}Please see the pro note for max detail, date 20261228, phone 13812345678, "
            "最后重点核查 A Pro、ZG-70L Pro、NH-012 Max、V2.0 和 SKU 100088001 的参数，"
            "2026-12-28 之前请回复。"
        )
        self.assertGreater(len(raw_query), 280)
        codes = knowledge_rag._extract_model_codes(raw_query)
        self.assertEqual(codes, ["A Pro", "ZG-70L Pro", "NH-012 Max", "V2.0", "100088001"])

        retrieval_query, q_codes = knowledge_rag._build_retrieval_query(raw_query, max_chars=200)
        self.assertLessEqual(len(retrieval_query), 200)
        self.assertIn("ZG-70L Pro", retrieval_query)
        self.assertIn("100088001", retrieval_query)
        self.assertEqual(q_codes, {"a pro", "zg-70l pro", "nh-012 max", "v2.0", "100088001"})

    def test_stopword_filter_keeps_numeric_models_like_in100_as200_go50(self):
        q = "请查一下 IN-100、AS-200、GO-50，不要误提 the pro 和 this air。"
        codes = knowledge_rag._extract_model_codes(q)
        self.assertEqual(codes, ["IN-100", "AS-200", "GO-50"])

    def test_extract_model_codes_is_linear_time_and_redos_resistant(self):
        adversarial = "A" + "1" * 4000 + "-" * 4000
        started = time.perf_counter()
        result = knowledge_rag._extract_model_codes(adversarial)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.2, f"ReDoS regression: took {elapsed:.3f}s")
        self.assertEqual(len(result), 1)

    def test_unstructured_manual_infers_compound_model_code_and_exact_hits(self):
        res = knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "商用直饮机维护手册",
                "docKind": "manual_doc",
                "fileName": "manual.md",
                "textContent": "# ZG-70L Pro 维护\n定期清洗过滤网与加热管，保持最佳出水效率。",
                "version": "1.0",
                "autoIndex": False,
            },
            self.admin,
        )
        doc_id = res["item"]["id"]
        chunk = AiKnowledgeChunk.objects.get(document_id=doc_id)
        self.assertEqual(chunk.product_code, "ZG-70L Pro")

        search_res = knowledge_rag.hybrid_search("ZG-70L Pro 维护", self.admin, limit=3)
        self.assertEqual(search_res["items"][0]["productCode"], "ZG-70L Pro")
        self.assertTrue(search_res["items"][0]["exactCodeHit"])

    def test_long_query_model_after_char_220_hits_rag_and_legacy_context(self):
        csv_text = (
            "品牌,品类,型号,SKU编码,额定功率,水箱容量\n"
            "志高,直饮机,ZG-70L,100088001,3000W,70L\n"
            "志高,直饮机,ZG-70L Pro,100088009,4200W,75L\n"
        )
        knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "商用直饮机全系参数表",
                "docKind": "structured_table",
                "fileName": "specs.csv",
                "mimeType": "text/csv",
                "base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                "version": "1.0",
                "autoIndex": False,
            },
            self.admin,
        )
        m.AiKnowledgeEntries.objects.create(
            id="knowledge-zg70l-pro-policy",
            source_type="business_metric",
            source_ref="after_sales",
            title="ZG-70L Pro 质保口径",
            content="ZG-70L Pro 整机质保两年，加热模块质保三年。",
            tags_json='["ZG-70L Pro"]',
            allowed_roles_json='["admin","analyst"]',
            content_digest="b" * 64,
        )
        long_prefix = "本轮需要同步梳理华南区商用客户的直饮机选型和售后条款，先列出背景说明供核对，" * 7  # > 250 chars
        query = f"{long_prefix}请问 ZG-70L Pro 的额定功率和质保口径分别是什么？"
        self.assertGreater(query.index("ZG-70L Pro"), 220)

        ctx = knowledge.context(query, self.admin)
        self.assertIn("<knowledge>", ctx)
        self.assertIn("knowledge-zg70l-pro-policy", ctx)
        self.assertIn("<product_knowledge>", ctx)
        self.assertIn("4200W", ctx)
        self.assertIn("ZG-70L Pro", ctx)

        # Explicit legacy search() validation limit (80 chars) remains compatible
        with self.assertRaises(AiError):
            knowledge.search("x" * 81, self.admin)

    def test_similar_suffix_dot_and_single_char_boundaries_prevent_bleed(self):
        csv_text = (
            "品牌,品类,型号,SKU编码,额定功率,卖点\n"
            "特瑞斯,净水器,A,200010001,800W,基础标准版\n"
            "特瑞斯,净水器,A Pro,200010002,1600W,双芯旗舰升级版\n"
            "志高,直饮机,ZG-70L,200010003,3000W,标准水箱版\n"
            "志高,直饮机,ZG-70L Pro,200010004,4200W,变频旗舰版\n"
            "特瑞斯,控制器,V2.0,200010005,10W,固件老版本\n"
            "特瑞斯,控制器,V2.0.1,200010006,12W,固件修复版\n"
        )
        knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "净水与直饮机型号对照表",
                "docKind": "structured_table",
                "fileName": "models.csv",
                "mimeType": "text/csv",
                "base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                "version": "1.0",
                "autoIndex": False,
            },
            self.admin,
        )

        # A Pro must not give exactCodeHit to base A
        res_a_pro = knowledge_rag.hybrid_search("请查一下 A Pro 的额定功率和卖点", self.admin, limit=6)
        self.assertEqual(res_a_pro["items"][0]["productCode"], "A Pro")
        self.assertTrue(res_a_pro["items"][0]["exactCodeHit"])
        base_a = [item for item in res_a_pro["items"] if item["productCode"] == "A"]
        if base_a:
            self.assertFalse(base_a[0]["exactCodeHit"])

        # Generic Chinese phrases like "A 级能效" or "A/B 对比" must NOT exact-hit single-char model A
        for non_model_q in ("A 级能效标准和功率说明", "A/B 对比测试卖点"):
            res_noise = knowledge_rag.hybrid_search(non_model_q, self.admin, limit=6)
            hit_a = [item for item in res_noise["items"] if item["productCode"] == "A"]
            if hit_a:
                self.assertFalse(hit_a[0]["exactCodeHit"], non_model_q)

        # Explicit model context ("型号 A" / "A款") DOES exact-hit single-char model A
        for model_q in ("请问型号 A 的功率是多少", "A款额定功率和卖点"):
            res_a = knowledge_rag.hybrid_search(model_q, self.admin, limit=6)
            self.assertEqual(res_a["items"][0]["productCode"], "A", model_q)
            self.assertTrue(res_a["items"][0]["exactCodeHit"], model_q)

        # Dot boundary: V2.0.1 must not grant exactCodeHit to V2.0
        res_v = knowledge_rag.hybrid_search("请问 V2.0.1 固件有什么升级？", self.admin, limit=6)
        self.assertEqual(res_v["items"][0]["productCode"], "V2.0.1")
        self.assertTrue(res_v["items"][0]["exactCodeHit"])
        base_v = [item for item in res_v["items"] if item["productCode"] == "V2.0"]
        if base_v:
            self.assertFalse(base_v[0]["exactCodeHit"])

        # ZG-70L Pro vs ZG-70L
        res_zg_pro = knowledge_rag.hybrid_search("ZG-70L Pro 额定功率是多少？", self.admin, limit=6)
        self.assertEqual(res_zg_pro["items"][0]["productCode"], "ZG-70L Pro")
        self.assertTrue(res_zg_pro["items"][0]["exactCodeHit"])
        base_zg = [item for item in res_zg_pro["items"] if item["productCode"] == "ZG-70L"]
        if base_zg:
            self.assertFalse(base_zg[0]["exactCodeHit"])

        # Asking to compare BOTH variants grants exactCodeHit to both
        res_both = knowledge_rag.hybrid_search("对比 ZG-70L Pro 和 ZG-70L 的功率差异", self.admin, limit=6)
        hits = {item["productCode"]: item["exactCodeHit"] for item in res_both["items"]}
        self.assertTrue(hits.get("ZG-70L Pro"))
        self.assertTrue(hits.get("ZG-70L"))

    def test_boolean_validation_rejects_non_bool_auto_index_and_force(self):
        with self.assertRaises(AiError):
            knowledge_rag.handle_post(
                {
                    "action": "ingest",
                    "title": "坏布尔值测试",
                    "textContent": "正文内容",
                    "autoIndex": "false",
                },
                self.admin,
            )
        doc = knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "正常文档",
                "textContent": "正文内容",
                "autoIndex": False,
            },
            self.admin,
        )["item"]
        with self.assertRaises(AiError):
            knowledge_rag.handle_post(
                {
                    "action": "reindex",
                    "documentId": doc["id"],
                    "force": "false",
                },
                self.admin,
            )


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class KnowledgeWriteLockAndReindexTests(TransactionTestCase):
    """Uses TransactionTestCase so connection.in_atomic_block accurately reflects
    views.write(external=True) and read-only search bypassing AiDataRevision lock.
    """

    user = domain.AiDomainTests.user
    call = domain.AiDomainTests.call

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self._old_key = os.environ.get("AI_SECRET_ENCRYPTION_KEY")
        os.environ["AI_SECRET_ENCRYPTION_KEY"] = "teruisi-b1-step12-lock-test-key-32byte!"
        self.admin = self.user("kb-lock-admin@example.invalid", "admin", None)
        self.emb = configuration.save_model(
            {
                "name": "BGE-M3 Embedding",
                "modelName": "bge-m3",
                "protocol": "openai_compatible",
                "modelType": "embedding",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-emb-lock-test-1234567890",
                "status": "enabled",
            },
            self.admin,
        )

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("AI_SECRET_ENCRYPTION_KEY", None)
        else:
            os.environ["AI_SECRET_ENCRYPTION_KEY"] = self._old_key

    def test_knowledge_base_post_actions_run_outside_global_lock_and_search_leaves_no_receipt(self):
        atomic_states: list[tuple[str, bool]] = []

        def fake_embed(texts, *, model=None):
            atomic_states.append(("embed", connection.in_atomic_block))
            return [[0.9, 0.1, 0.0, 0.0] for _ in texts], self.emb["id"]

        def fake_rerank(query, docs, *, top_n=5):
            atomic_states.append(("rerank", connection.in_atomic_block))
            return [(0, 0.99)]

        with (
            patch.object(embedding_client, "embed_texts", side_effect=fake_embed),
            patch.object(embedding_client, "rerank_candidates", side_effect=fake_rerank),
        ):
            ingest_resp = self.call(
                "/api/ai/knowledge-base",
                {
                    "action": "ingest",
                    "title": "锁外向量化测试文档",
                    "docKind": "manual_doc",
                    "fileName": "lock_test.md",
                    "textContent": "# ZG-70L Pro 维护\n定期清洗过滤网与加热管。",
                    "version": "1.0",
                },
                self.admin,
                request_id="kb-ext-ingest-1",
            )
            self.assertEqual(ingest_resp.status_code, 200, ingest_resp.content)
            doc_id = ingest_resp.json()["item"]["id"]

            reindex_resp = self.call(
                "/api/ai/knowledge-base",
                {"action": "reindex", "documentId": doc_id, "force": True},
                self.admin,
                request_id="kb-ext-reindex-1",
            )
            self.assertEqual(reindex_resp.status_code, 200, reindex_resp.content)

            rev_before_search = AiDataRevision.objects.get(domain="ai-assistant").revision
            receipts_before_search = AiWriteReceipt.objects.count()
            audits_before_search = AiMutationAudit.objects.count()

            # Read-only search must NOT create AiWriteReceipt, AiMutationAudit, or bump revision
            search_resp = self.call(
                "/api/ai/knowledge-base",
                {"action": "search", "query": "ZG-70L Pro 清洗", "limit": 3},
                self.owner,  # non-admin viewer/analyst can search
                request_id="kb-ext-search-1",
            )
            self.assertEqual(search_resp.status_code, 200, search_resp.content)
            self.assertEqual(AiDataRevision.objects.get(domain="ai-assistant").revision, rev_before_search)
            self.assertEqual(AiWriteReceipt.objects.count(), receipts_before_search)
            self.assertEqual(AiMutationAudit.objects.count(), audits_before_search)

        self.assertGreaterEqual(len(atomic_states), 4)
        self.assertTrue(all(in_atomic is False for _, in_atomic in atomic_states), atomic_states)
        self.assertFalse(AiWriteReceipt.objects.filter(status__in=["processing", "stale_manual_review"]).exists())

    def test_knowledge_base_errors_never_leak_processing_write_receipts(self):
        # 1. Non-admin 403 rejected BEFORE write() -> zero receipt created
        resp_403 = self.call(
            "/api/ai/knowledge-base",
            {"action": "ingest", "title": "无权限上传", "textContent": "denied"},
            self.owner,
            request_id="kb-err-403",
        )
        self.assertEqual(resp_403.status_code, 403)
        self.assertFalse(AiWriteReceipt.objects.filter(request_id="kb-err-403").exists())

        # 2. Admin invalid input (400) -> receipt cleanly closed as completed (status 400), never processing
        resp_400 = self.call(
            "/api/ai/knowledge-base",
            {"action": "ingest", "title": "缺正文文档"},
            self.admin,
            request_id="kb-err-400",
        )
        self.assertEqual(resp_400.status_code, 400)
        receipt_400 = AiWriteReceipt.objects.get(request_id="kb-err-400")
        self.assertEqual((receipt_400.status, receipt_400.response_status), ("completed", 400))

        # 3. Admin reindex non-existent doc (404) -> receipt cleanly closed as completed (status 404)
        resp_404 = self.call(
            "/api/ai/knowledge-base",
            {"action": "reindex", "documentId": "ai-kb-doc-missing"},
            self.admin,
            request_id="kb-err-404",
        )
        self.assertEqual(resp_404.status_code, 404)
        receipt_404 = AiWriteReceipt.objects.get(request_id="kb-err-404")
        self.assertEqual((receipt_404.status, receipt_404.response_status), ("completed", 404))

        # Zero processing / stale_manual_review rows remain
        self.assertFalse(AiWriteReceipt.objects.filter(status__in=["processing", "stale_manual_review"]).exists())

    def test_corrupted_xlsx_nul_csv_and_unexpected_exception_never_leak_processing_receipts(self):
        # 1. Corrupted .xlsx ("not-a-valid-zip") -> clean 400 + completed receipt
        resp_xlsx = self.call(
            "/api/ai/knowledge-base",
            {
                "action": "ingest",
                "title": "损坏表格",
                "docKind": "structured_table",
                "fileName": "broken.xlsx",
                "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "base64": base64.b64encode(b"not-a-valid-zip").decode("ascii"),
                "autoIndex": False,
            },
            self.admin,
            request_id="kb-corrupt-xlsx-1",
        )
        self.assertEqual(resp_xlsx.status_code, 400)
        r_xlsx = AiWriteReceipt.objects.get(request_id="kb-corrupt-xlsx-1")
        self.assertEqual((r_xlsx.status, r_xlsx.response_status), ("completed", 400))

        # 2. CSV with NUL bytes (\x00) and incomplete rows -> clean 400 + completed receipt (no csv.Error 500)
        resp_csv = self.call(
            "/api/ai/knowledge-base",
            {
                "action": "ingest",
                "title": "含空字节损坏CSV",
                "docKind": "structured_table",
                "fileName": "nul_broken.csv",
                "mimeType": "text/csv",
                "base64": base64.b64encode(b"brand,model\x00").decode("ascii"),
                "autoIndex": False,
            },
            self.admin,
            request_id="kb-corrupt-csv-1",
        )
        self.assertEqual(resp_csv.status_code, 400)
        r_csv = AiWriteReceipt.objects.get(request_id="kb-corrupt-csv-1")
        self.assertEqual((r_csv.status, r_csv.response_status), ("completed", 400))

        # 3. Unexpected non-AiError exception in mutate_knowledge_base -> clean 503 + completed receipt
        with patch.object(knowledge_rag, "handle_post", side_effect=RuntimeError("synthetic unexpected error")):
            resp_503 = self.call(
                "/api/ai/knowledge-base",
                {
                    "action": "ingest",
                    "title": "意外异常测试",
                    "textContent": "正文内容",
                    "autoIndex": False,
                },
                self.admin,
                request_id="kb-unexpected-503",
            )
        self.assertEqual(resp_503.status_code, 503)
        r_503 = AiWriteReceipt.objects.get(request_id="kb-unexpected-503")
        self.assertEqual((r_503.status, r_503.response_status), ("completed", 503))

        self.assertFalse(AiWriteReceipt.objects.filter(status__in=["processing", "stale_manual_review"]).exists())

    def test_reindex_skips_safely_on_concurrent_mutation_deletion_or_bad_vector_type(self):
        doc_res = knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "并发删改测试文档",
                "docKind": "manual_doc",
                "fileName": "concurrent.md",
                "textContent": "# 章节一\n原始参数内容 3000W。",
                "version": "1.0",
                "autoIndex": False,
            },
            self.admin,
        )
        doc_id = doc_res["item"]["id"]

        # Case 1: Malformed vector (ValueError/TypeError) degrades gracefully to failed without 500
        with patch.object(embedding_client, "embed_texts", side_effect=ValueError("malformed vector")):
            report_bad_vec = knowledge_rag.reindex_document(doc_id)
        self.assertEqual(report_bad_vec["failed"], 1)
        self.assertTrue(report_bad_vec["degradedToLexical"])

        # Reset status to pending for next checks
        AiKnowledgeChunk.objects.filter(document_id=doc_id).update(embedding_status="pending")

        # Case 2: Chunk content_sha256 changes while embed_texts is in flight -> safely skipped, no 500
        def mutate_chunk_during_embed(texts, *, model=None):
            self.assertFalse(connection.in_atomic_block)
            AiKnowledgeChunk.objects.filter(document_id=doc_id).update(
                content="已被并发修改的新内容",
                content_sha256="1" * 64,
            )
            return [[0.5, 0.5, 0.0, 0.0] for _ in texts], self.emb["id"]

        with patch.object(embedding_client, "embed_texts", side_effect=mutate_chunk_during_embed):
            report_mutated = knowledge_rag.reindex_document(doc_id)
        self.assertEqual(report_mutated["embedded"], 0)
        self.assertEqual(
            AiKnowledgeChunk.objects.get(document_id=doc_id).embedding_status,
            "pending",
        )

        # Case 3: Document deleted while embed_texts is in flight -> safely skipped, no 500
        def delete_doc_during_embed(texts, *, model=None):
            self.assertFalse(connection.in_atomic_block)
            AiKnowledgeDocument.objects.filter(id=doc_id).delete()
            return [[0.5, 0.5, 0.0, 0.0] for _ in texts], self.emb["id"]

        with patch.object(embedding_client, "embed_texts", side_effect=delete_doc_during_embed):
            report_deleted = knowledge_rag.reindex_document(doc_id)
        self.assertTrue(report_deleted.get("skippedDeleted"))
        self.assertEqual(report_deleted["embedded"], 0)


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiTransportAndWorkerRecoveryTests(TestCase):
    setUp = domain.AiDomainTests.setUp
    user = domain.AiDomainTests.user
    call = domain.AiDomainTests.call

    def _base_request(self, command="state"):
        return {
            "operationId": "op-b1-8",
            "ownerId": "owner@example.invalid",
            "conversationId": "conv-b1-8",
            "epoch": 1,
            "generation": 1,
            "seq": 1,
            "command": command,
            "payload": {},
        }

    def _signed_mock_connection(self, body: bytes, *, status=200, content_type="application/json", valid_sig=True):
        key = b"synthetic-b1-8-signing-key-1234567890"
        sent_headers: dict[str, str] = {}
        reply = Mock(status=status)
        reply.read.return_value = body

        def getheader(name, default=""):
            if name == "Content-Type":
                return content_type
            if name == "X-Signature":
                if not valid_sig:
                    return "0" * 64
                return pi_transport.signature(
                    key, sent_headers["X-Timestamp"], sent_headers["X-Nonce"], body, "response"
                )
            return default

        reply.getheader.side_effect = getheader
        return key, sent_headers, reply

    def test_transport_raises_integrity_error_on_hmac_content_type_size_identity_and_bool_type_mismatch(self):
        # 1. Invalid HMAC signature
        req = self._base_request("state")
        body = canonical({**{k: req[k] for k in ("operationId", "ownerId", "conversationId", "epoch", "generation", "seq")}, "status": "running"}).encode()
        key, sent_headers, reply = self._signed_mock_connection(body, valid_sig=False)
        with patch.object(pi_transport, "secret", return_value=key), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
            conn.return_value.request.side_effect = lambda m, p, r, h: sent_headers.update(h)
            conn.return_value.getresponse.return_value = reply
            with self.assertRaises(pi_transport.RunnerIntegrityError) as err:
                pi_transport.command(req)
        self.assertIsInstance(err.exception, pi_transport.RunnerIntegrityError)
        self.assertNotIsInstance(err.exception, pi_transport.StatePollTransientError)
        self.assertEqual((err.exception.code, err.exception.status), ("pi_runner_unknown", 503))

        # 2. Non-JSON Content-Type
        key, sent_headers, reply = self._signed_mock_connection(body, content_type="text/plain", valid_sig=True)
        with patch.object(pi_transport, "secret", return_value=key), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
            conn.return_value.request.side_effect = lambda m, p, r, h: sent_headers.update(h)
            conn.return_value.getresponse.return_value = reply
            with self.assertRaises(pi_transport.RunnerIntegrityError) as err:
                pi_transport.command(req)
        self.assertEqual(err.exception.code, "pi_runner_unknown")

        # 3. Body over MAX_RESPONSE
        oversized = b"x" * (pi_transport.MAX_RESPONSE + 1)
        key, sent_headers, reply = self._signed_mock_connection(oversized, valid_sig=True)
        with patch.object(pi_transport, "secret", return_value=key), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
            conn.return_value.request.side_effect = lambda m, p, r, h: sent_headers.update(h)
            conn.return_value.getresponse.return_value = reply
            with self.assertRaises(pi_transport.RunnerIntegrityError) as err:
                pi_transport.command(req)
        self.assertEqual(err.exception.code, "pi_runner_unknown")

        # 4. Identity field value mismatch AND bool-for-int type mismatch (True == 1 bypass guard)
        for bad_field, bad_val in (
            ("operationId", "wrong-op"),
            ("ownerId", "wrong@example.invalid"),
            ("conversationId", "wrong-conv"),
            ("epoch", 99),
            ("epoch", True),
            ("generation", 99),
            ("generation", True),
            ("seq", 99),
            ("seq", True),
        ):
            payload = {
                "operationId": req["operationId"],
                "ownerId": req["ownerId"],
                "conversationId": req["conversationId"],
                "epoch": req["epoch"],
                "generation": req["generation"],
                "seq": req["seq"],
                "status": "running",
                bad_field: bad_val,
            }
            bad_body = canonical(payload).encode()
            key, sent_headers, reply = self._signed_mock_connection(bad_body, valid_sig=True)
            with self.subTest(bad_field=bad_field, bad_val=bad_val):
                with patch.object(pi_transport, "secret", return_value=key), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
                    conn.return_value.request.side_effect = lambda m, p, r, h: sent_headers.update(h)
                    conn.return_value.getresponse.return_value = reply
                    with self.assertRaises(pi_transport.RunnerIntegrityError) as err:
                        pi_transport.command(req)
                self.assertNotIsInstance(err.exception, pi_transport.StatePollTransientError)
                self.assertEqual(err.exception.code, "pi_runner_unknown")

    def test_transport_raises_state_poll_transient_only_for_state_and_never_for_writes(self):
        for exc in (OSError("connection reset"), http.client.RemoteDisconnected("closed")):
            with self.subTest(exc=type(exc).__name__):
                with patch.object(pi_transport, "secret", return_value=b"x" * 32), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
                    conn.return_value.request.side_effect = exc
                    with self.assertRaises(pi_transport.StatePollTransientError) as err:
                        pi_transport.command(self._base_request("state"))
                self.assertEqual((err.exception.code, err.exception.status), ("pi_state_poll_transient", 503))

        for write_cmd in ("create", "prompt", "abort", "dispose", "skills", "workspace"):
            with self.subTest(write_cmd=write_cmd):
                with patch.object(pi_transport, "secret", return_value=b"x" * 32), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
                    conn.return_value.request.side_effect = OSError("synthetic write glitch")
                    with self.assertRaises(AiError) as err:
                        pi_transport.command(self._base_request(write_cmd))
                self.assertNotIsInstance(err.exception, pi_transport.StatePollTransientError)
                self.assertEqual(err.exception.code, "pi_runner_unknown")
                self.assertEqual(conn.call_count, 1)

        # Malformed JSON on state poll must NOT be classified as transient
        key, sent_headers, reply = self._signed_mock_connection(b"{not-json", valid_sig=True)
        with patch.object(pi_transport, "secret", return_value=key), patch.object(pi_transport.http.client, "HTTPConnection") as conn:
            conn.return_value.request.side_effect = lambda m, p, r, h: sent_headers.update(h)
            conn.return_value.getresponse.return_value = reply
            with self.assertRaises(AiError) as err:
                pi_transport.command(self._base_request("state"))
        self.assertNotIsInstance(err.exception, pi_transport.StatePollTransientError)
        self.assertEqual(err.exception.code, "pi_runner_unknown")

    def _claimed_op(self):
        session_id = service.create_session({"clientRequestId": secrets.token_hex(8)}, self.owner)["session"]["id"]
        service.prompt(session_id, {"clientRequestId": secrets.token_hex(8), "message": "测试瞬断恢复"}, self.owner)
        return worker.claim()

    def _settled_state_reply(self, op, event_seq=1):
        return {
            **worker.identity(op),
            "status": "settled",
            "events": [{**worker.identity(op), "eventSeq": event_seq, "type": "agent_settled"}],
            "files": [],
            "filesCollected": True,
            "terminalReceipt": {"operationId": op.id, "status": "settled", "eventSeq": event_seq, "files": []},
        }

    def test_worker_recovers_after_three_transient_state_poll_errors_and_resets_counter(self):
        op = self._claimed_op()
        state_calls = 0

        def runner_dispatch_stub(operation, command, payload, **kwargs):
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            if command == "prompt":
                return {"status": "running", "events": []}
            raise AssertionError(f"unexpected runner_dispatch command: {command}")

        def transport_stub(req):
            nonlocal state_calls
            if req["command"] == "ack":
                return {}
            self.assertEqual(req["command"], "state")
            state_calls += 1
            if state_calls <= 3:
                raise pi_transport.StatePollTransientError()
            if state_calls == 4:
                return {**worker.identity(op), "status": "running", "events": []}
            if state_calls == 5:
                raise pi_transport.StatePollTransientError()
            return self._settled_state_reply(op, event_seq=1)

        with (
            patch.object(worker, "STATE_POLL_TRANSIENT_BACKOFFS", (0.0, 0.0, 0.0)),
            patch.object(worker, "heartbeat"),
            patch.object(worker, "runner_dispatch", side_effect=runner_dispatch_stub),
            patch("ai_assistant.pi_transport.command", side_effect=transport_stub),
        ):
            worker.perform(op)

        self.assertEqual(state_calls, 6)
        self.assertEqual(PiOperation.objects.get(pk=op.pk).status, "succeeded")
        self.assertEqual(PiSession.objects.get(pk=op.session_id).status, "idle")

    def test_worker_freezes_when_transient_state_failures_exceed_three(self):
        op = self._claimed_op()
        state_calls = 0

        def runner_dispatch_stub(operation, command, payload, **kwargs):
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            return {"status": "running", "events": []}

        def transport_stub(req):
            nonlocal state_calls
            if req["command"] == "state":
                state_calls += 1
                raise pi_transport.StatePollTransientError()
            return {}

        with (
            patch.object(worker, "STATE_POLL_TRANSIENT_BACKOFFS", (0.0, 0.0, 0.0)),
            patch.object(worker, "heartbeat"),
            patch.object(worker, "runner_dispatch", side_effect=runner_dispatch_stub),
            patch("ai_assistant.pi_transport.command", side_effect=transport_stub),
        ):
            worker.perform(op)

        self.assertEqual(state_calls, 4)
        final_op = PiOperation.objects.get(pk=op.pk)
        final_session = PiSession.objects.get(pk=op.session_id)
        self.assertEqual(final_op.status, "unknown")
        self.assertEqual(final_op.error_code, "pi_state_poll_transient")
        self.assertEqual(final_session.status, "unknown")

    def test_worker_freezes_immediately_on_integrity_mismatch_without_retry(self):
        op = self._claimed_op()
        state_calls = 0

        def runner_dispatch_stub(operation, command, payload, **kwargs):
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            return {"status": "running", "events": []}

        def transport_stub(req):
            nonlocal state_calls
            if req["command"] == "state":
                state_calls += 1
                raise pi_transport.RunnerIntegrityError()
            return {}

        with (
            patch.object(worker, "STATE_POLL_TRANSIENT_BACKOFFS", (0.0, 0.0, 0.0)),
            patch.object(worker, "heartbeat"),
            patch.object(worker, "runner_dispatch", side_effect=runner_dispatch_stub),
            patch("ai_assistant.pi_transport.command", side_effect=transport_stub),
        ):
            worker.perform(op)

        self.assertEqual(state_calls, 1)
        final_op = PiOperation.objects.get(pk=op.pk)
        self.assertEqual(final_op.status, "unknown")
        self.assertEqual(final_op.error_code, "pi_runner_unknown")

    def test_worker_freezes_immediately_if_lease_drifts_or_expires_before_state_retry(self):
        # Case 1: lease_token drifted
        op1 = self._claimed_op()
        calls1 = 0

        def runner_dispatch_stub(operation, command, payload, **kwargs):
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            return {"status": "running", "events": []}

        def transport_drift(req):
            nonlocal calls1
            if req["command"] == "state":
                calls1 += 1
                PiOperation.objects.filter(pk=op1.pk).update(lease_token="stolen-lease-token")
                raise pi_transport.StatePollTransientError()
            return {}

        with (
            patch.object(worker, "STATE_POLL_TRANSIENT_BACKOFFS", (0.0, 0.0, 0.0)),
            patch.object(worker, "heartbeat"),
            patch.object(worker, "runner_dispatch", side_effect=runner_dispatch_stub),
            patch("ai_assistant.pi_transport.command", side_effect=transport_drift),
        ):
            worker.perform(op1)

        self.assertEqual(calls1, 1)
        self.assertEqual(PiOperation.objects.get(pk=op1.pk).status, "unknown")

        # Case 2: lease_expires_at already expired -> must NOT retry state poll
        op2 = self._claimed_op()
        calls2 = 0

        def transport_expired(req):
            nonlocal calls2
            if req["command"] == "state":
                calls2 += 1
                PiOperation.objects.filter(pk=op2.pk).update(
                    lease_expires_at=timezone.now() - timedelta(seconds=1)
                )
                raise pi_transport.StatePollTransientError()
            return {}

        with (
            patch.object(worker, "STATE_POLL_TRANSIENT_BACKOFFS", (0.0, 0.0, 0.0)),
            patch.object(worker, "heartbeat"),
            patch.object(worker, "runner_dispatch", side_effect=runner_dispatch_stub),
            patch("ai_assistant.pi_transport.command", side_effect=transport_expired),
        ):
            worker.perform(op2)

        self.assertEqual(calls2, 1)
        self.assertEqual(PiOperation.objects.get(pk=op2.pk).status, "unknown")

    def test_worker_does_not_sleep_when_task_deadline_already_elapsed(self):
        op = self._claimed_op()
        state_calls = 0

        def runner_dispatch_stub(operation, command, payload, **kwargs):
            if command == "create":
                return {"status": "idle", "state": {"commands": []}}
            return {"status": "running", "events": []}

        def transport_deadline(req):
            nonlocal state_calls
            if req["command"] == "state":
                state_calls += 1
                # Expire the recorded control:deadline so remaining_seconds(op) raises immediately
                PiDispatch.objects.filter(
                    operation=op, kind="control:deadline", request_id="deadline"
                ).update(
                    response_json=canonical(
                        {"deadlineAt": int((timezone.now() - timedelta(seconds=5)).timestamp() * 1000), "deadlineUnit": "unix_milliseconds_decimal"}
                    )
                )
                raise pi_transport.StatePollTransientError()
            return {}

        started = time.perf_counter()
        with (
            patch.object(worker, "STATE_POLL_TRANSIENT_BACKOFFS", (5.0, 5.0, 5.0)),
            patch.object(worker, "heartbeat"),
            patch.object(worker, "runner_dispatch", side_effect=runner_dispatch_stub),
            patch("ai_assistant.pi_transport.command", side_effect=transport_deadline),
        ):
            worker.perform(op)
        elapsed = time.perf_counter() - started

        self.assertEqual(state_calls, 1)
        self.assertLess(elapsed, 2.0)
        final_op = PiOperation.objects.get(pk=op.pk)
        self.assertEqual(final_op.status, "unknown")
        self.assertEqual(final_op.error_code, "pi_task_deadline")
