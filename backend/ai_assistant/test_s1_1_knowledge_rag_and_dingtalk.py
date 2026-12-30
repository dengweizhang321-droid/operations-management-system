"""S1-1 regression tests:
1. Dual-process role isolation for consumer(operation='knowledge'):
   - ai_reader rejects operation='knowledge' with 403
   - ai_writer serves operation='knowledge' via lock-free credential_read with real
     model key decryption + mocked Embedding/Rerank HTTP (degradedToLexical=False,
     reranked=True), ZERO AiWriteReceipt, ZERO AiMutationAudit, ZERO AiDataRevision bump,
     and ZERO policy.mutation()/views.write() lock acquisition.
   - Structured filters (category, brand, product_code/productCode, sku_id/skuId,
     doc_kind/docKind) propagate end-to-end and report filtersApplied even when
     filtered items are empty; absence of active AiKnowledgeDocument omits productKnowledge.
2. Concurrency semaphore deadlock check:
   - Exhausting _primary_slots (2/2) and _consumer_slots (2/2) blocks /api/ai/chat (429)
     while concurrent /api/ai/consumer(operation='knowledge') completes immediately (200).
3. DingTalk bound account (regular role & L1 admin) <product_knowledge> injection
   with strict isolation from <personal_memory>, legacy <knowledge>, and <project_context>.
"""
from __future__ import annotations

import base64
from copy import deepcopy
import json
import os
import uuid
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import (
    chat,
    configuration,
    dingtalk,
    dingtalk_settings,
    embedding_client,
    knowledge_rag,
    memory,
    models as m,
    policy,
    projects,
    provider,
    tests as support,
    views,
)
from .control_models import AiDataRevision, AiMutationAudit, AiWriteAuthority, AiWriteReceipt
from .knowledge_rag_models import AiKnowledgeDocument
from .test_dataset_chat import wire


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class S11KnowledgeRagAndDingTalkTests(TestCase):
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call

    def setUp(self):
        self._old_key = os.environ.get("AI_SECRET_ENCRYPTION_KEY")
        os.environ["AI_SECRET_ENCRYPTION_KEY"] = "teruisi-s1-1-rag-test-key-32bytes-ok!!"
        support.AiDomainTests.setUp(self)
        self.admin = self.user("s1-admin@example.invalid", "admin", None)
        self.authority_epoch = str(uuid.UUID("11111111-1111-1111-1111-111111111111"))
        AiWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": uuid.UUID(self.authority_epoch),
                "cutover_id": "s1-1-cutover",
            },
        )

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("AI_SECRET_ENCRYPTION_KEY", None)
        else:
            os.environ["AI_SECRET_ENCRYPTION_KEY"] = self._old_key

    def _seed_embedding_and_rerank_models(self):
        emb = configuration.save_model(
            {
                "name": "S1-1 Embedding",
                "modelName": "bge-m3",
                "protocol": "openai_compatible",
                "modelType": "embedding",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-emb-s1-1-secret-99999",
                "status": "enabled",
            },
            self.admin,
        )
        rerank = configuration.save_model(
            {
                "name": "S1-1 Rerank",
                "modelName": "bge-reranker-v2-m3",
                "protocol": "openai_compatible",
                "modelType": "rerank",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-rerank-s1-1-secret-88888",
                "status": "enabled",
            },
            self.admin,
        )
        return emb, rerank

    def _fake_bounded_json(self, seen_auths: list[tuple[str, str]]):
        def _handler(url, payload, headers, **kwargs):
            seen_auths.append((url, headers.get("Authorization", "")))
            if url.endswith("/embeddings"):
                inputs = payload.get("input") or []
                data = []
                for idx, txt in enumerate(inputs):
                    if "直饮机" in txt or "ZG-70L" in txt or "3000W" in txt:
                        vec = [0.98, 0.02, 0.0, 0.0]
                    elif "开水器" in txt or "KS-50" in txt or "除垢" in txt:
                        vec = [0.02, 0.98, 0.0, 0.0]
                    else:
                        vec = [0.1, 0.1, 0.95, 0.0]
                    data.append({"index": idx, "embedding": vec})
                return {"data": data}
            if url.endswith("/rerank"):
                docs = payload.get("documents") or []
                top_n = int(payload.get("top_n") or len(docs))
                # Reverse order slightly or score highest for ZG-70L so rerank effect is observable
                scored = []
                for idx, doc_txt in enumerate(docs):
                    score = 0.99 if "ZG-70L" in doc_txt else (0.92 if "KS-50" in doc_txt else 0.70 - idx * 0.01)
                    scored.append({"index": idx, "relevance_score": score})
                scored.sort(key=lambda item: -item["relevance_score"])
                return {"results": scored[:top_n]}
            raise AssertionError(f"unexpected URL in fake bounded_json: {url}")

        return _handler

    def _seed_product_knowledge_docs(self, seen_auths: list[tuple[str, str]]):
        csv_text = (
            "品牌,品类,型号,SKU编码,额定功率,水箱容量\n"
            "志高,直饮机,ZG-70L,100088001,3000W,70L\n"
            "美菱,净水器,ML-200,200099002,800W,20L\n"
        )
        with patch.object(embedding_client.transport, "bounded_json", side_effect=self._fake_bounded_json(seen_auths)):
            knowledge_rag.handle_post(
                {
                    "action": "ingest",
                    "title": "2026商用直饮机参数表",
                    "docKind": "structured_table",
                    "fileName": "specs.csv",
                    "mimeType": "text/csv",
                    "base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                    "version": "2.0",
                },
                self.admin,
            )
            knowledge_rag.handle_post(
                {
                    "action": "ingest",
                    "title": "商用开水器除垢售后指南",
                    "docKind": "after_sales_qa",
                    "fileName": "ks50_qa.md",
                    "textContent": "# KS-50 除垢保养\n型号 KS-50 开水器建议每 3 个月使用柠檬酸除垢，功率 2500W。",
                    "category": "开水器",
                    "brand": "志高",
                    "version": "1.0",
                },
                self.admin,
            )

    def test_dual_process_role_hybrid_rag_lock_free_and_structured_filters(self):
        self._seed_embedding_and_rerank_models()
        seen_auths: list[tuple[str, str]] = []
        self._seed_product_knowledge_docs(seen_auths)
        seen_auths.clear()

        # 1. ai_reader MUST reject operation="knowledge" with 403
        with override_settings(
            DJANGO_PROCESS_ROLE="ai_reader",
            AI_WRITE_AUTHORITY_EPOCH=self.authority_epoch,
            AI_WRITE_CUTOVER_ID="s1-1-cutover",
        ):
            blocked = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "ZG-70L 额定功率"},
                principal=self.viewer,
            )
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(seen_auths, [])

        # 2. ai_writer executes lock-free credential_read with real decryption + Embedding + Rerank
        rev_before = policy.revision()
        receipts_before = AiWriteReceipt.objects.count()
        audits_before = AiMutationAudit.objects.count()

        with (
            override_settings(
                DJANGO_PROCESS_ROLE="ai_writer",
                AI_WRITE_AUTHORITY_EPOCH=self.authority_epoch,
                AI_WRITE_CUTOVER_ID="s1-1-cutover",
            ),
            patch.object(embedding_client.transport, "bounded_json", side_effect=self._fake_bounded_json(seen_auths)),
            patch.object(views, "write", side_effect=AssertionError("credential_read must never enter views.write")),
            patch.object(views, "mutation", side_effect=AssertionError("credential_read must never acquire mutation lock")),
            patch.object(policy, "mutation", side_effect=AssertionError("credential_read must never acquire AiDataRevision lock")),
        ):
            # Even viewer (read-only role) is allowed via write=False principal check
            res = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "ZG-70L 额定功率", "limit": 4},
                principal=self.viewer,
            )
            self.assertEqual(res.status_code, 200, res.content)
            body = res.json()
            self.assertIn("productKnowledge", body)
            pk = body["productKnowledge"]
            self.assertEqual(pk["matchMode"], "hybrid_rrf")
            self.assertFalse(pk["degradedToLexical"])
            self.assertTrue(pk["reranked"])
            self.assertEqual(pk["filtersApplied"], {})
            self.assertEqual(pk["items"][0]["productCode"], "ZG-70L")
            self.assertIn("3000W", pk["items"][0]["content"])

            # Verify real decrypted API keys were sent to both /embeddings and /rerank
            auth_by_suffix = {url.rsplit("/", 1)[-1]: auth for url, auth in seen_auths}
            self.assertEqual(auth_by_suffix.get("embeddings"), "Bearer sk-emb-s1-1-secret-99999")
            self.assertEqual(auth_by_suffix.get("rerank"), "Bearer sk-rerank-s1-1-secret-88888")

            # Verify ZERO receipts, ZERO mutation audits, ZERO revision increment
            self.assertEqual(AiWriteReceipt.objects.count(), receipts_before)
            self.assertEqual(AiMutationAudit.objects.count(), audits_before)
            self.assertEqual(policy.revision(), rev_before)
            self.assertEqual(str(AiDataRevision.objects.get(domain="ai-assistant").revision), rev_before)

            # 3. Verify all 5 structured filters + camelCase aliases
            r_cat = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "除垢 保养", "category": "开水器"},
                principal=self.owner,
            )
            self.assertEqual(r_cat.status_code, 200)
            pk_cat = r_cat.json()["productKnowledge"]
            self.assertEqual(pk_cat["filtersApplied"], {"category": "开水器"})
            self.assertEqual(len(pk_cat["items"]), 1)
            self.assertEqual(pk_cat["items"][0]["category"], "开水器")

            r_brand = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "功率", "brand": "美菱"},
                principal=self.owner,
            )
            self.assertEqual(r_brand.status_code, 200)
            pk_brand = r_brand.json()["productKnowledge"]
            self.assertEqual(pk_brand["filtersApplied"], {"brand": "美菱"})
            self.assertTrue(all(item["brand"] == "美菱" for item in pk_brand["items"]))
            self.assertEqual(pk_brand["items"][0]["productCode"], "ML-200")

            r_code = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "功率", "product_code": "ZG-70L", "sku_id": "100088001", "doc_kind": "structured_table"},
                principal=self.owner,
            )
            self.assertEqual(r_code.status_code, 200)
            pk_code = r_code.json()["productKnowledge"]
            self.assertEqual(
                pk_code["filtersApplied"],
                {"product_code": "ZG-70L", "sku_id": "100088001", "doc_kind": "structured_table"},
            )
            self.assertEqual(len(pk_code["items"]), 1)
            self.assertEqual(pk_code["items"][0]["skuId"], "100088001")

            # CamelCase alias compatibility
            r_camel = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "除垢", "productCode": "KS-50", "docKind": "after_sales_qa"},
                principal=self.owner,
            )
            self.assertEqual(r_camel.status_code, 200)
            pk_camel = r_camel.json()["productKnowledge"]
            self.assertEqual(pk_camel["filtersApplied"], {"product_code": "KS-50", "doc_kind": "after_sales_qa"})
            self.assertEqual(len(pk_camel["items"]), 1)
            self.assertEqual(pk_camel["items"][0]["docKind"], "after_sales_qa")

            # Active docs exist, but structured filter yields 0 items -> productKnowledge metadata still attached
            r_empty = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "功率", "brand": "不存在的品牌"},
                principal=self.owner,
            )
            self.assertEqual(r_empty.status_code, 200)
            pk_empty = r_empty.json()["productKnowledge"]
            self.assertEqual(pk_empty["items"], [])
            self.assertFalse(pk_empty["degradedToLexical"])
            self.assertEqual(pk_empty["filtersApplied"], {"brand": "不存在的品牌"})

            # Invalid doc_kind rejected with 400
            r_bad_kind = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "功率", "doc_kind": "not_a_doc_kind"},
                principal=self.owner,
            )
            self.assertEqual(r_bad_kind.status_code, 400)

        # 4. When no active AiKnowledgeDocument exists, productKnowledge key is omitted for legacy compat
        AiKnowledgeDocument.objects.all().delete()
        with override_settings(
            DJANGO_PROCESS_ROLE="ai_writer",
            AI_WRITE_AUTHORITY_EPOCH=self.authority_epoch,
            AI_WRITE_CUTOVER_ID="s1-1-cutover",
        ):
            r_no_docs = self.call(
                "/api/ai/consumer",
                {"operation": "knowledge", "query": "大毛利率"},
                principal=self.owner,
            )
        self.assertEqual(r_no_docs.status_code, 200)
        self.assertNotIn("productKnowledge", r_no_docs.json())

    def test_consumer_knowledge_never_deadlocks_when_primary_and_consumer_slots_are_exhausted(self):
        self._seed_embedding_and_rerank_models()
        seen_auths: list[tuple[str, str]] = []
        self._seed_product_knowledge_docs(seen_auths)

        # Exhaust both _primary_slots (simulating 2 live chats) AND _consumer_slots (2/2)
        self.assertTrue(views._primary_slots.acquire(blocking=False))
        self.assertTrue(views._primary_slots.acquire(blocking=False))
        self.assertTrue(views._consumer_slots.acquire(blocking=False))
        self.assertTrue(views._consumer_slots.acquire(blocking=False))
        try:
            # Verify /api/ai/chat is indeed blocked (429) while _primary_slots are full
            chat_blocked = self.call(
                "/api/ai/chat",
                {"clientRequestId": "s1-1-slot-busy", "message": "hi"},
                principal=self.owner,
            )
            self.assertEqual(chat_blocked.status_code, 429)

            # Meanwhile, a nested tool callback to consumer(operation="knowledge") must NOT deadlock or 429
            with (
                override_settings(
                    DJANGO_PROCESS_ROLE="ai_writer",
                    AI_WRITE_AUTHORITY_EPOCH=self.authority_epoch,
                    AI_WRITE_CUTOVER_ID="s1-1-cutover",
                ),
                patch.object(
                    embedding_client.transport,
                    "bounded_json",
                    side_effect=self._fake_bounded_json(seen_auths),
                ),
            ):
                res = self.call(
                    "/api/ai/consumer",
                    {"operation": "knowledge", "query": "ZG-70L 额定功率", "product_code": "ZG-70L"},
                    principal=self.owner,
                )
            self.assertEqual(res.status_code, 200, res.content)
            body = res.json()
            self.assertFalse(body["productKnowledge"]["degradedToLexical"])
            self.assertEqual(body["productKnowledge"]["items"][0]["productCode"], "ZG-70L")
        finally:
            views._consumer_slots.release()
            views._consumer_slots.release()
            views._primary_slots.release()
            views._primary_slots.release()

    def test_dingtalk_bound_accounts_inject_public_product_knowledge_without_private_context(self):
        # Seed public product knowledge
        csv_text = "品牌,品类,型号,SKU编码,额定功率\n志高,直饮机,ZG-70L,100088001,3000W\n"
        knowledge_rag.handle_post(
            {
                "action": "ingest",
                "title": "志高直饮机公开参数表",
                "docKind": "structured_table",
                "fileName": "public_specs.csv",
                "mimeType": "text/csv",
                "base64": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
                "version": "2.0",
            },
            self.admin,
        )

        # Seed sensitive private/internal items that MUST NEVER leak into DingTalk prompts
        for target_user in (self.owner, self.admin):
            memory.save(
                {
                    "confirmed": True,
                    "kind": "preference",
                    "key": "zg_70l_secret",
                    "content": "ZG-70L 私有记忆哨兵 SECRET_PERSONAL_MEM_TOKEN",
                },
                target_user,
                f"s1-1-mem-seed-{target_user.role}",
            )
            projects.handle_post(
                {
                    "action": "create",
                    "name": f"ZG-70L 内部项目-{target_user.role}",
                    "description": "SECRET_PROJECT_CTX_TOKEN",
                    "instructions": "ZG-70L 私有项目指令 SECRET_PROJECT_CTX_TOKEN",
                },
                target_user,
            )
        m.AiKnowledgeEntries.objects.create(
            id="legacy-internal-kb-zg70l",
            source_type="system_policy",
            source_ref="internal/zg70l",
            title="ZG-70L 内部旧口径词条",
            content="ZG-70L 内部旧知识哨兵 SECRET_LEGACY_KNOWLEDGE_TOKEN",
            tags_json='["ZG-70L"]',
            allowed_roles_json='["viewer","analyst","operator","admin"]',
            content_digest="f" * 64,
        )

        # Initialize DingTalk config binding both a regular role (analyst) and an L1 admin
        base_config = {
            "version": 1,
            "enabled": True,
            "profile": "corp:operator",
            "corpId": "corp",
            "unifiedAppId": "app",
            "robotCode": "robot",
            "robotName": "志高助手",
            "groups": [{"id": "group", "name": "测试群聊"}],
            "bindings": [
                {"senderId": "boss", "ownerEmail": self.admin.email, "role": "admin", "scope": None},
                {
                    "senderId": "staff",
                    "ownerEmail": self.owner.email,
                    "role": self.owner.role,
                    "scope": self.owner.scope,
                },
            ],
        }
        dingtalk_settings.initialize(base_config)
        cfg = dingtalk_settings.effective(base_config)

        entry = deepcopy(support.CATALOG[0])
        entry["name"] = "get_data_freshness"
        entry["execution"]["allowedSurfaces"] = ["dingtalk_chat"]
        fake_catalog = [entry]

        for sender_staff_id, conv_id, msg_id in (
            ("staff", "dm-staff", "dt-bound-regular-1"),
            ("boss", "dm-boss", "dt-bound-admin-1"),
        ):
            with self.subTest(sender=sender_staff_id):
                receipt_id = dingtalk.accept(
                    cfg,
                    {
                        "robotCode": "robot",
                        "senderCorpId": "corp",
                        "senderStaffId": sender_staff_id,
                        "conversationType": "1",
                        "conversationId": conv_id,
                        "msgtype": "text",
                        "msgId": msg_id,
                        "createAt": int(timezone.now().timestamp() * 1000),
                        "text": {"content": "ZG-70L 额定功率是多少？"},
                    },
                )
                sender = Mock()
                with (
                    patch.object(chat.transport, "catalog", return_value=fake_catalog),
                    patch.object(
                        chat.transport,
                        "execute_tool",
                        return_value={"ok": True, "auditStatus": "recorded", "data": {"asOf": "2026-12-29"}},
                    ),
                    patch.object(provider, "decrypt", return_value="test"),
                    patch.object(
                        provider,
                        "bounded_json",
                        return_value=wire("openai_compatible", answer="ZG-70L 额定功率为 3000W [出处：志高直饮机公开参数表 v2.0 · ZG-70L]。"),
                    ) as http_mock,
                ):
                    dingtalk.step(lambda: dingtalk_settings.effective(base_config), sender)
                    dingtalk.step(lambda: dingtalk_settings.effective(base_config), sender)

                row = m.AiDingTalkReceipt.objects.get(pk=receipt_id)
                self.assertEqual(row.status, "sent")
                messages = http_mock.call_args.args[1]["messages"]
                system_prompt = messages[0]["content"]
                user_prompt = messages[-1]["content"]

                # Public product knowledge IS injected + system prompt mentions it
                self.assertIn("<product_knowledge>", user_prompt)
                self.assertIn("3000W", user_prompt)
                self.assertIn("志高直饮机公开参数表 v2.0", user_prompt)
                self.assertIn("<product_knowledge>", system_prompt)

                # Private/internal contexts are STRICTLY excluded from injected user frames and full prompt
                self.assertNotIn("<personal_memory>", user_prompt)
                self.assertNotIn("<knowledge>", user_prompt)
                self.assertNotIn("<project_context>", user_prompt)
                combined = system_prompt + "\n" + user_prompt
                self.assertNotIn("SECRET_PERSONAL_MEM_TOKEN", combined)
                self.assertNotIn("SECRET_LEGACY_KNOWLEDGE_TOKEN", combined)
                self.assertNotIn("SECRET_PROJECT_CTX_TOKEN", combined)
