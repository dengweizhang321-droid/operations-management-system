from __future__ import annotations

import base64
import os
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from access_control.models import AppUser
from ai_assistant import chat, configuration, embedding_client, knowledge, knowledge_rag
from ai_assistant import models as m
from ai_assistant.knowledge_rag_models import AiKnowledgeChunk, AiKnowledgeDocument
from ai_assistant.policy import AiError, Principal


class Phase5ProductKnowledgeRagTests(TestCase):
    def setUp(self):
        self._old_key = os.environ.get("AI_SECRET_ENCRYPTION_KEY")
        os.environ["AI_SECRET_ENCRYPTION_KEY"] = "teruisi-phase5-rag-test-key-32bytes-ok!"
        now = timezone.now()
        AppUser.objects.create(
            email="admin@teruisi.local",
            display_name="Admin",
            role_id="admin",
            status="active",
            created_at=now,
            updated_at=now,
        )
        self.admin = Principal(
            email="admin@teruisi.local",
            display_name="Admin",
            role="admin",
            scope=None,
        )

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("AI_SECRET_ENCRYPTION_KEY", None)
        else:
            os.environ["AI_SECRET_ENCRYPTION_KEY"] = self._old_key

    def _create_embedding_model(self):
        return configuration.save_model(
            {
                "name": "BGE-M3 Embedding",
                "modelName": "bge-m3",
                "protocol": "openai_compatible",
                "modelType": "embedding",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-emb-test-1234567890",
                "status": "enabled",
            },
            self.admin,
        )

    def _create_rerank_model(self):
        return configuration.save_model(
            {
                "name": "BGE Rerank",
                "modelName": "bge-reranker-v2-m3",
                "protocol": "openai_compatible",
                "modelType": "rerank",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-rerank-test-1234567890",
                "status": "enabled",
            },
            self.admin,
        )

    def test_5a_structured_table_one_row_one_card_and_lexical_fallback(self):
        csv_text = (
            "品牌,品类,型号,SKU编码,额定功率,水箱容量,机身尺寸,质保政策\n"
            "志高,直饮机,ZG-70L,100088001,3000W,70L,420x400x1320mm,整机质保1年，核心加热管3年\n"
            "志高,直饮机,ZG-40L,100088002,2200W,40L,380x360x1180mm,整机质保1年\n"
        )
        res = knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "2026志高商用直饮机参数表",
                "docKind": "structured_table",
                "fileName": "zg_specs.csv",
                "mimeType": "text/csv",
                "base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                "version": "2.0",
            },
            self.admin,
        )
        doc = res["item"]
        self.assertEqual(doc["chunkCount"], 2)
        self.assertTrue(res["indexReport"]["degradedToLexical"])

        # Exact model code query hits ZG-70L as #1 even without embedding model
        search_res = knowledge_rag.hybrid_search("ZG-70L 额定功率和机身尺寸是多少？", self.admin, limit=3)
        self.assertTrue(search_res["degradedToLexical"])
        self.assertEqual(search_res["items"][0]["productCode"], "ZG-70L")
        self.assertTrue(search_res["items"][0]["exactCodeHit"])
        self.assertEqual(search_res["items"][0]["citation"], "[出处：2026志高商用直饮机参数表 v2.0 · ZG-70L]")
        self.assertIn("3000W", search_res["items"][0]["content"])

    def test_5b_independent_embedding_rerank_models_and_sha256_incremental_reuse(self):
        emb = self._create_embedding_model()
        self._create_rerank_model()
        # Embedding/Rerank models must NOT appear in Chat's selectable text/vision models
        chat_models = chat.listing({}, self.admin)["models"]
        self.assertNotIn(emb["id"], [item["id"] for item in chat_models])
        with self.assertRaises(AiError):
            configuration.resolve_model(emb["id"])

        # First ingest embeds 2 chunks
        def fake_embed(texts, *, model=None):
            vecs = []
            for t in texts:
                if "水垢" in t or "除垢" in t or "清洗" in t:
                    vecs.append([0.95, 0.05, 0.0, 0.0])
                elif "漏水" in t or "密封圈" in t:
                    vecs.append([0.05, 0.95, 0.0, 0.0])
                else:
                    vecs.append([0.1, 0.1, 0.9, 0.0])
            return vecs, emb["id"]

        md_v1 = (
            "# 日常维护与除垢指南\n"
            "商用开水器每3个月使用食品级柠檬酸除垢清洗一次，避免加热管结垢影响效率。\n\n"
            "# 故障排查与漏水处理\n"
            "如发现底部滴水，请先检查进水阀密封圈是否老化松动，联系售后免费寄送备件。\n"
        )
        with patch.object(embedding_client, "embed_texts", side_effect=fake_embed) as mock_emb:
            first = knowledge_rag.handle_post(
                {
                    "action": "ingest",
                    "title": "商用开水器售后手册",
                    "docKind": "after_sales_qa",
                    "fileName": "after_sales.md",
                    "textContent": md_v1,
                    "category": "开水器",
                    "brand": "志高",
                    "version": "1.0",
                },
                self.admin,
            )
            self.assertEqual(first["indexReport"]["embedded"], 2)
            self.assertEqual(first["indexReport"]["reused"], 0)
            self.assertEqual(mock_emb.call_count, 1)

        # Re-upload v1.1 where section 1 is UNCHANGED and section 2 is edited -> reuses section 1 vector!
        md_v2 = (
            "# 日常维护与除垢指南\n"
            "商用开水器每3个月使用食品级柠檬酸除垢清洗一次，避免加热管结垢影响效率。\n\n"
            "# 故障排查与漏水处理\n"
            "如发现底部漏水，请先关闭水源并检查进水阀密封圈，全国联保48小时上门。\n"
        )
        with patch.object(embedding_client, "embed_texts", side_effect=fake_embed) as mock_emb:
            second = knowledge_rag.handle_post(
                {
                    "action": "ingest",
                    "documentId": first["item"]["id"],
                    "title": "商用开水器售后手册",
                    "docKind": "after_sales_qa",
                    "fileName": "after_sales.md",
                    "textContent": md_v2,
                    "category": "开水器",
                    "brand": "志高",
                    "version": "1.1",
                },
                self.admin,
            )
            self.assertEqual(second["indexReport"]["reused"], 1)
            self.assertEqual(second["indexReport"]["embedded"], 1)
            self.assertEqual(mock_emb.call_count, 1)

        # Hybrid RRF + Rerank semantic query (query uses "水垢" matching vector [0.95, 0.05, ...])
        with (
            patch.object(embedding_client, "embed_texts", side_effect=fake_embed),
            patch.object(embedding_client, "rerank_candidates", return_value=[(0, 0.98)]),
        ):
            res = knowledge_rag.hybrid_search("机器里有白色水垢怎么清洗", self.admin, limit=3)
            self.assertEqual(res["matchMode"], "hybrid_rrf")
            self.assertTrue(res["reranked"])
            self.assertIn("柠檬酸", res["items"][0]["content"])
            self.assertIn("v1.1", res["items"][0]["citation"])

        # Graceful degradation when embedding endpoint errors
        with patch.object(embedding_client, "embed_texts", side_effect=AiError("timeout", "timeout", 503)):
            degraded = knowledge_rag.hybrid_search("密封圈 漏水", self.admin, limit=3)
            self.assertTrue(degraded["degradedToLexical"])
            self.assertEqual(len(degraded["items"]), 1)
            self.assertIn("密封圈", degraded["items"][0]["content"])

    def test_5c_chat_context_injects_product_knowledge_with_citations(self):
        # Empty product KB keeps knowledge.context() returning "" for unmatched query
        self.assertEqual(knowledge.context("完全不存在的关键词xyz", self.admin), "")

        # Ingest product spec card
        csv_text = "品牌,品类,型号,电压,额定功率\n志高,冰沙机,ZG-950S,220V,1800W\n"
        knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "冰沙机参数库",
                "docKind": "structured_table",
                "fileName": "blender.csv",
                "base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                "version": "3.0",
            },
            self.admin,
        )
        ctx = knowledge.context("ZG-950S 电压和功率是多少", self.admin)
        self.assertIn("<product_knowledge>", ctx)
        self.assertIn("[出处：冰沙机参数库 v3.0 · ZG-950S]", ctx)
        self.assertIn("1800W", ctx)
        self.assertIn("产品知识库未收录该参数", chat.SYSTEM)

        # search() also attaches productKnowledge without breaking legacy fields
        s_res = knowledge.search("ZG-950S", self.admin, limit=4)
        self.assertEqual(s_res["matchMode"], "deterministic_lexical")
        self.assertIn("productKnowledge", s_res)
        self.assertEqual(s_res["productKnowledge"]["items"][0]["productCode"], "ZG-950S")

        # Cleanup via handle_delete
        doc = AiKnowledgeDocument.objects.first()
        deleted = knowledge_rag.handle_delete({"id": doc.id}, self.admin)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(AiKnowledgeChunk.objects.count(), 0)
