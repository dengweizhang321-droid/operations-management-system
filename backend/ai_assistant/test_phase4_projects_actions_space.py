from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from access_control.models import AppUser
from ai_assistant import action_drafts, chat, dws_bridge, projects, space, space_references
from ai_assistant import models as m
from ai_assistant.policy import AiError, Principal, canonical
from ai_assistant.secrets import encrypt
from market.models import MarketImageCache
from netshop.models import NetshopImportBatch, NetshopRow


class Phase4ProjectsActionsSpaceTests(TestCase):
    def setUp(self):
        self._old_key = os.environ.get("AI_SECRET_ENCRYPTION_KEY")
        os.environ["AI_SECRET_ENCRYPTION_KEY"] = "teruisi-phase4-unit-test-key-32bytes-ok!"
        now = timezone.now()
        AppUser.objects.create(
            email="owner@teruisi.local",
            display_name="Owner",
            role_id="admin",
            status="active",
            created_at=now,
            updated_at=now,
        )
        self.owner = Principal(
            email="owner@teruisi.local",
            display_name="Owner",
            role="admin",
            scope=None,
        )

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("AI_SECRET_ENCRYPTION_KEY", None)
        else:
            os.environ["AI_SECRET_ENCRYPTION_KEY"] = self._old_key

    def test_4a_project_space_files_notes_threads_and_chat_context(self):
        created = projects.handle_post(
            {
                "action": "create",
                "name": "双11志高大促作战室",
                "description": "统筹大促库存、定价与推广节奏",
                "instructions": "所有分析默认对比2025年双11同期，突出高毛利核心款。",
            },
            self.owner,
        )
        proj_id = created["item"]["id"]

        # Upload & parse a Markdown reference file
        md_bytes = "# 活动目标\n\n目标净销售额 320 万元，整体推广费率控制在 6% 以内。\n".encode("utf-8")
        uploaded = projects.handle_post(
            {
                "action": "upload_file",
                "projectId": proj_id,
                "fileName": "double11_plan.md",
                "mimeType": "text/markdown",
                "base64": base64.b64encode(md_bytes).decode("ascii"),
            },
            self.owner,
        )
        self.assertEqual(uploaded["item"]["fileKind"], "text")
        self.assertIn("320", uploaded["item"]["parsedText"])

        # Add pinned note
        projects.handle_post(
            {
                "action": "add_note",
                "projectId": proj_id,
                "title": "核心底线",
                "content": "净水器主推款毛利率不低于 38%",
                "pinned": True,
            },
            self.owner,
        )

        # Link a chat conversation and verify _context injects <project_context>
        conv = m.AiConversations.objects.create(
            id="conv-proj-1",
            title="大促推广讨论",
            created_by=self.owner.email,
        )
        m.AiConversationMessages.objects.create(
            id="msg-proj-1",
            conversation_id=conv.id,
            role="user",
            content="请帮我制定预热期推广策略",
            ordinal=1,
        )
        projects.handle_post(
            {
                "action": "link_thread",
                "projectId": proj_id,
                "threadKind": "chat",
                "threadId": conv.id,
                "roleLabel": "推广分析子线程",
            },
            self.owner,
        )
        conv.refresh_from_db()
        self.assertEqual(conv.project_id, proj_id)

        frames = chat._context(conv, self.owner, "请帮我制定预热期推广策略")
        self.assertIn("<project_context>", frames[-1]["content"])
        self.assertIn("双11志高大促作战室", frames[-1]["content"])
        self.assertIn("净水器主推款毛利率不低于 38%", frames[-1]["content"])

        # Materialize project files to workspace
        with tempfile.TemporaryDirectory() as tmp:
            written = projects.materialize_project_files(proj_id, Path(tmp), self.owner)
            self.assertEqual(len(written), 1)
            self.assertTrue(Path(written[0]["materializedPath"]).exists())

        # Project detail rollup
        detail = projects.handle_get({"id": proj_id}, self.owner)["item"]
        self.assertEqual(detail["fileCount"], 1)
        self.assertEqual(detail["noteCount"], 1)
        self.assertEqual(detail["threadCount"], 1)
        self.assertEqual(detail["threads"][0]["liveTitle"], "大促推广讨论")

    def test_4b_dws_bridge_security_and_confirmed_action_drafts(self):
        # Loopback enforcement
        self.assertEqual(dws_bridge.validate_loopback_url("http://127.0.0.1:5792/"), "http://127.0.0.1:5792")
        with self.assertRaises(AiError):
            dws_bridge.validate_loopback_url("https://evil.example.com:5792")
        with self.assertRaises(AiError):
            dws_bridge.validate_loopback_url("http://192.168.1.10:5792")

        # HMAC sign & verify + expired timestamp rejection
        secret = "super-secret-loopback-key-123456"
        ts = str(int(time.time()))
        body = b'{"command":"todo.list"}'
        sig = dws_bridge.sign_request(secret, ts, body)
        self.assertTrue(dws_bridge.verify_signature(secret, ts, body, sig))
        self.assertFalse(dws_bridge.verify_signature(secret, str(int(time.time()) - 500), body, sig))
        self.assertFalse(dws_bridge.verify_signature(secret, ts, b"{}", sig))

        # JD promotion adjustment draft -> digest mismatch -> confirm -> idempotent replay
        created = action_drafts.handle_post(
            {
                "action": "create",
                "actionKind": "jd_promotion_adjustment_draft",
                "title": "志高京东旗舰店低ROI词降价建议",
                "summary": "近30天花费超500且ROI<1.0的3个计划下调出价",
                "payload": {
                    "shop": "志高商用电器京东自营旗舰店",
                    "platform": "京东",
                    "adjustments": [
                        {
                            "sku": "100088881234",
                            "campaign": "净水器核心词计划",
                            "actionType": "bid_adjust",
                            "currentValue": "2.40元",
                            "suggestedValue": "1.60元",
                            "reason": "近30天花费820元，ROI仅0.72",
                        }
                    ],
                },
            },
            self.owner,
        )
        draft = created["item"]
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["riskLevel"], "high")

        with self.assertRaises(AiError) as ctx:
            action_drafts.handle_post(
                {"action": "confirm", "id": draft["id"], "expectedDigest": "wrong-digest"},
                self.owner,
            )
        self.assertEqual(ctx.exception.code, "digest_mismatch")

        confirmed = action_drafts.handle_post(
            {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
            self.owner,
        )
        self.assertFalse(confirmed["replayed"])
        self.assertEqual(confirmed["item"]["status"], "executed")
        self.assertEqual(confirmed["item"]["receipt"]["adjustmentCount"], 1)

        replayed = action_drafts.handle_post(
            {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
            self.owner,
        )
        self.assertTrue(replayed["replayed"])

        # DWS write draft confirmed through mocked loopback bridge
        todo_draft = action_drafts.handle_post(
            {
                "action": "create",
                "actionKind": "dingtalk_todo_draft",
                "title": "跟进180天积压SKU清仓",
                "payload": {"title": "跟进180天积压SKU清仓", "description": "本周五前确认折扣方案"},
            },
            self.owner,
        )["item"]
        with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True, "taskId": "todo-99"}) as mock_exec:
            done = action_drafts.handle_post(
                {"action": "confirm", "id": todo_draft["id"], "expectedDigest": todo_draft["payloadDigest"]},
                self.owner,
            )
            self.assertEqual(done["item"]["status"], "executed")
            mock_exec.assert_called_once()

        # Calendar schedule draft + GET dws_readonly + local bridge v1.0.72 CLI arg mapping
        cal_draft = action_drafts.handle_post(
            {
                "action": "create",
                "actionKind": "dingtalk_calendar_draft",
                "title": "志高商用厨电月度复盘会",
                "payload": {
                    "title": "志高商用厨电月度复盘会",
                    "start": "2026-12-18T15:00:00+08:00",
                    "end": "2026-12-18T16:00:00+08:00",
                    "location": "二楼会议室",
                    "description": "复盘12月主图与推广ROI",
                },
            },
            self.owner,
        )["item"]
        self.assertEqual(cal_draft["actionKind"], "dingtalk_calendar_draft")
        with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True, "eventId": "evt-101"}) as mock_cal:
            cal_done = action_drafts.handle_post(
                {"action": "confirm", "id": cal_draft["id"], "expectedDigest": cal_draft["payloadDigest"]},
                self.owner,
            )
            self.assertEqual(cal_done["item"]["status"], "executed")
            self.assertEqual(mock_cal.call_args.args[0], "calendar.create")

        with patch.object(dws_bridge, "call_readonly", return_value={"ok": True, "command": "doc.recent", "result": {"items": []}}) as mock_ro:
            ro_res = action_drafts.handle_get(
                {"action": "dws_readonly", "command": "doc.recent", "params": '{"limit":10}'},
                self.owner,
            )
            self.assertTrue(ro_res["ok"])
            mock_ro.assert_called_once_with("doc.recent", {"limit": 10}, self.owner)

        import importlib.util
        from pathlib import Path
        bridge_path = Path(__file__).resolve().parents[2] / "tools/mac/dws_local_bridge.py"
        spec = importlib.util.spec_from_file_location("dws_local_bridge_test", bridge_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(
            mod.build_command_invocation("doc.recent", {"limit": 8, "operateType": "1"}),
            (["drive", "+recent", "--limit", "8", "--operate-type", "1", "--format", "json"], None),
        )
        self.assertEqual(
            mod.build_command_invocation("doc.search", {"query": "周报", "limit": 5}),
            (["doc", "+search", "--query", "周报", "--limit", "5", "--format", "json"], None),
        )
        self.assertEqual(
            mod.build_command_invocation("doc.read", {"nodeId": "node-abc", "scope": "outline"}),
            (["doc", "+fetch", "--node", "node-abc", "--scope", "outline", "--format", "json"], None),
        )
        self.assertEqual(
            mod.build_command_invocation("calendar.list", {"preset": "today"}),
            (["calendar", "+today", "--format", "json"], None),
        )
        self.assertEqual(
            mod.build_command_invocation("calendar.get", {"eventId": "evt-1"}),
            (["calendar", "+get", "--event", "evt-1", "--format", "json"], None),
        )
        self.assertEqual(mod.ALLOWLISTED_COMMANDS - mod.WRITE_COMMANDS, set(dws_bridge.READONLY_COMMANDS))
        self.assertEqual(
            mod.build_command_invocation("calendar.create", {"title": "周会", "start": "2026-12-18T15:00:00+08:00", "end": "2026-12-18T16:00:00+08:00"}),
            (["calendar", "+create", "--title", "周会", "--start", "2026-12-18T15:00:00+08:00", "--end", "2026-12-18T16:00:00+08:00", "--yes", "--format", "json"], None),
        )
        self.assertEqual(
            mod.build_command_invocation("todo.create", {"title": "核对推广预算", "dueAt": "2026-12-18T18:00:00+08:00"}),
            (["todo", "+remind", "--task", "核对推广预算", "--at", "2026-12-18T18:00:00+08:00", "--yes", "--format", "json"], None),
        )
        self.assertEqual(
            mod.build_command_invocation("doc.draft", {"title": "月度总结", "content": "# 月度总结\n正文"}),
            (["doc", "+create", "--name", "月度总结", "--content", "-", "--doc-format", "markdown", "--format", "json"], "# 月度总结\n正文"),
        )

    def test_4c_ai_space_v2_five_scenes_and_reference_images(self):
        # Seed own SKU image row & market competitor image cache
        NetshopRow.objects.create(
            source_row_key="space-ref-row-1",
            source_row_hash="h" * 64,
            first_import_batch_id="batch-space-ref-1",
            last_import_batch_id="batch-space-ref-1",
            source_row_number=1,
            source="jd_product_master",
            dataset="jd_product_master",
            platform="京东",
            shop_name="志高旗舰店",
            product_code="ZG-70L",
            product_name="志高70L商用立式直饮机",
            sku_id="SKU-ZG-70L",
            raw_json={
                "skuId": "SKU-ZG-70L",
                "productName": "志高70L商用立式直饮机",
                "brand": "志高",
                "mainImageUrl": "https://img14.360buyimg.com/n0/jfs/t1/own_white_bg.jpg",
            },
        )
        MarketImageCache.objects.create(
            source_url="https://img14.360buyimg.com/n0/jfs/t1/comp_ref.jpg",
            status="ready",
            object_key="market-images/comp_ref.jpg",
            content_sha256="a" * 64,
            mime_type="image/jpeg",
            size_bytes=20480,
            image_source="jd_ranking",
        )

        refs = space_references.list_reference_images({"kind": "all", "q": ""}, self.owner)
        sources = {item["source"] for item in refs["items"]}
        self.assertIn("own_sku", sources)
        self.assertIn("market_competitor", sources)

        # Create profile admitted for sku_spec & buyer_show_draft
        now = timezone.now()
        profile = m.AiSpaceModelProfiles.objects.create(
            id="prof-v2",
            name="ImageV2",
            protocol="openai_images",
            model_name="gpt-image-1",
            base_url="https://api.openai.com/v1",
            api_key_encrypted=encrypt("sk-test-1234567890"),
            api_key_suffix="7890",
            status="enabled",
            version=1,
            last_success_result=canonical({
                "kind": space.IMAGE_ADMISSION_KIND,
                "version": 1,
                "items": [
                    {"scene": "sku_spec", "size": "1024x1024", "testedAt": now.isoformat()},
                    {"scene": "buyer_show_draft", "size": "1024x1024", "testedAt": now.isoformat()},
                ],
            }),
        )
        tpl_spec = m.AiSpaceTemplates.objects.create(
            id="tpl-spec",
            scene="sku_spec",
            name="SKU规格图模板",
            prompt_template="为{brand}{product_name}生成清晰SKU规格图，突出{selling_points}",
            size="1024x1024",
            model_profile=profile,
            is_enabled=1,
            is_default=1,
        )
        tpl_buyer = m.AiSpaceTemplates.objects.create(
            id="tpl-buyer",
            scene="buyer_show_draft",
            name="买家秀内部草稿模板",
            prompt_template="为{brand}{product_name}生成家庭厨房摆放氛围参考草稿",
            size="1024x1024",
            model_profile=profile,
            is_enabled=1,
            is_default=1,
        )

        job_spec = space.create(
            {
                "clientRequestId": "req-space-v2-spec",
                "scene": "sku_spec",
                "templateId": tpl_spec.id,
                "modelProfileId": profile.id,
                "productName": "志高70L商用直饮机",
                "brand": "志高",
                "sku": "SKU-ZG-70L",
                "sellingPoints": "步进式加热；食品级304不锈钢内胆",
                "referenceImages": [
                    {"source": "own_sku", "imageUrl": "https://img14.360buyimg.com/n0/jfs/t1/own_white_bg.jpg", "label": "白底图"},
                    {"source": "market_competitor", "imageUrl": "https://img14.360buyimg.com/n0/jfs/t1/comp_ref.jpg", "label": "竞品构图"},
                ],
                "count": 1,
            },
            self.owner,
        )["item"]
        self.assertEqual(job_spec["scene"], "sku_spec")
        self.assertEqual(len(job_spec["referenceImages"]), 2)
        self.assertFalse(job_spec["draftOnly"])

        job_buyer = space.create(
            {
                "clientRequestId": "req-space-v2-buyer",
                "scene": "buyer_show_draft",
                "templateId": tpl_buyer.id,
                "modelProfileId": profile.id,
                "productName": "志高70L商用直饮机",
                "brand": "志高",
                "count": 1,
            },
            self.owner,
        )["item"]
        self.assertTrue(job_buyer["draftOnly"])
        self.assertIn("内部场景草稿", job_buyer["finalPrompt"])

        # True multi-reference /images/edits pipeline with real PNG + JPEG magic bytes
        import hashlib, struct, zlib

        def _mini_png(w=2, h=2):
            def _chunk(tag, data):
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
            ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
            raw_scan = b"".join(b"\x00" + b"\xff\x00\x00" * w for _ in range(h))
            return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw_scan)) + _chunk(b"IEND", b"")

        png_bytes = _mini_png(2, 2)
        jpg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        payloads = [
            {
                "source": "own_sku",
                "label": "自家白底图",
                "mimeType": "image/png",
                "sha256": hashlib.sha256(png_bytes).hexdigest(),
                "base64": base64.b64encode(png_bytes).decode("ascii"),
            },
            {
                "source": "market_competitor",
                "label": "竞品构图图",
                "mimeType": "image/jpeg",
                "sha256": hashlib.sha256(jpg_bytes).hexdigest(),
                "base64": base64.b64encode(jpg_bytes).decode("ascii"),
            },
        ]
        # Reject mismatched magic bytes
        with self.assertRaises(AiError):
            space._validate_reference_payloads([{
                "source": "own_sku",
                "mimeType": "image/png",
                "base64": base64.b64encode(b"NOT_A_PNG").decode("ascii"),
            }])

        job_edit = space.create(
            {
                "clientRequestId": "req-space-v2-edits",
                "scene": "sku_spec",
                "templateId": tpl_spec.id,
                "modelProfileId": profile.id,
                "productName": "志高70L商用直饮机",
                "brand": "志高",
                "referenceImages": [
                    {"source": "own_sku", "imageUrl": "/api/netshop/product-images/" + "a" * 64, "label": "自家白底图"},
                    {"source": "market_competitor", "imageUrl": "/api/market/images/" + "b" * 64, "label": "竞品构图图"},
                ],
                "referenceImagePayloads": payloads,
                "count": 1,
            },
            self.owner,
        )["item"]
        self.assertEqual(job_edit["referenceMode"], "images_edits")

        # Verify generate_image calls /images/edits with multipart/form-data and image[] parts
        fake_out_png = _mini_png(1024, 1024)
        fake_resp = {"data": [{"b64_json": base64.b64encode(fake_out_png).decode("ascii")}]}
        with patch.object(space.transport, "bounded_json", return_value=fake_resp) as mock_http:
            out_bytes, w, h, _ = space.generate_image(
                profile, "test prompt", "1024x1024", reference_payloads=payloads
            )
            self.assertEqual((w, h), (1024, 1024))
            self.assertEqual(out_bytes, fake_out_png)
            called_url, called_body, called_headers = mock_http.call_args.args
            self.assertTrue(called_url.endswith("/images/edits"))
            self.assertIsInstance(called_body, bytes)
            self.assertIn("multipart/form-data; boundary=", called_headers["Content-Type"])
            self.assertIn(b'name="image[]"; filename="ref_1.png"', called_body)
            self.assertIn(b'name="image[]"; filename="ref_2.jpg"', called_body)

        # Verify text-only call uses /images/generations WITHOUT any illegal reference_images field
        with patch.object(space.transport, "bounded_json", return_value=fake_resp) as mock_http:
            space.generate_image(profile, "test prompt", "1024x1024", reference_payloads=None)
            called_url, called_body, _ = mock_http.call_args.args
            self.assertTrue(called_url.endswith("/images/generations"))
            self.assertIsInstance(called_body, dict)
            self.assertNotIn("reference_images", called_body)
