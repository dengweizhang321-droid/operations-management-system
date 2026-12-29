"""Tests for B2 Step 2.B:
- B2-3: Prefix-cache-friendly static skill catalog, dual skill library deduplication,
  on-demand read_skill_reference with domain auth, sales/inventory get_data_freshness preflight.
- B2-4: #E1 evidence minting, 16 KiB _fit_execution compaction, NUL stripping, live cost redaction.
- B2-5 & B2-1: 4-layer memory isolation, dynamic snapshot rejection, project-scoped direct chat,
  ephemeral conversations (no memory read/write, billing preserved, 24h expiry & lazy prune),
  cross-turn attachment staging, and untrusted handoffContext privilege stripping.
"""
from __future__ import annotations

import base64
import io
import json
import zipfile
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from access_control.models import AppUser
from sales.auth import Principal

from . import (
    chat,
    chat_attachments,
    evidence,
    memory,
    models as m,
    projects,
    report_library,
    skill_packages,
)
from .policy import AiError, canonical, mutation
from .skill_package_models import AiSkillPackage


def _make_simple_xlsx(row_count: int = 62) -> bytes:
    """Build a valid 62-row single-column XLSX (A1='销量', A2..A61=1, A62=900)."""
    rows = ['<row r="1"><c r="A1" t="s"><v>0</v></c></row>']
    for r in range(2, row_count):
        rows.append(f'<row r="{r}"><c r="A{r}"><v>1</v></c></row>')
    rows.append(f'<row r="{row_count}"><c r="A{row_count}"><v>900</v></c></row>')
    wb = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    ss = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>销量</t></si></sst>'
    )
    ws = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(rows)}</sheetData></worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", ss.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", ws.encode("utf-8"))
    return buf.getvalue()


def _tool_def(name: str, title: str) -> dict:
    return {
        "name": name,
        "title": title,
        "description": title,
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "risk": "read_only",
        "scopePolicy": "principal_scope",
        "execution": {
            "environment": "worker_inline",
            "mode": "direct",
            "allowedSurfaces": ["ai_chat"],
            "timeoutMs": 12000,
            "maxResultCharacters": 40000,
            "maxCallsPerRequest": 4,
        },
    }


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DialogueUxB2ChatTests(TestCase):
    def setUp(self):
        now = timezone.now()
        AppUser.objects.get_or_create(
            email="b2-admin@teruisi.local",
            defaults={
                "display_name": "B2管理员",
                "role_id": "admin",
                "status": "active",
                "created_at": now,
                "updated_at": now,
            },
        )
        AppUser.objects.get_or_create(
            email="b2-store-staff@teruisi.local",
            defaults={
                "display_name": "单店员工",
                "role_id": "viewer",
                "status": "active",
                "scope": {"channels": ["志高商用设备旗舰店"], "platforms": ["京东"], "warehouses": []},
                "created_at": now,
                "updated_at": now,
            },
        )
        self.admin = Principal(
            email="b2-admin@teruisi.local",
            display_name="B2管理员",
            role="admin",
            scope=None,
            can_view_cost=True,
        )
        self.no_cost_admin = Principal(
            email="b2-admin@teruisi.local",
            display_name="B2管理员",
            role="admin",
            scope=None,
            can_view_cost=False,
        )
        self.scoped_staff = Principal(
            email="b2-store-staff@teruisi.local",
            display_name="单店员工",
            role="viewer",
            scope={"warehouses": [], "channels": ["志高商用设备旗舰店"], "platforms": ["京东"]},
            pages=("promotion", "product-performance"),
            can_view_cost=False,
        )
        self.model = m.AiModels.objects.create(
            id="model-b2-chat-test",
            name="B2TestModel",
            model_name="gpt-b2-test",
            protocol="openai_compatible",
            model_type="text",
            base_url="https://api.openai.com/v1",
            api_key_encrypted="enc-b2",
            status="enabled",
            is_default_text_model=1,
            max_tokens=4096,
            max_tool_rounds=4,
            max_total_tool_calls=6,
        )
        self.catalog = [
            _tool_def("get_sales_summary", "销售汇总"),
            _tool_def("get_inventory_health", "库存健康"),
            _tool_def("get_data_freshness", "数据水位"),
            _tool_def("get_jd_promotion_diagnostic", "京东推广诊断"),
            _tool_def("read_skill_reference", "按需读取技能规范"),
            _tool_def("inspect_chat_attachment", "深读对话附件"),
        ]

    def test_static_prefix_byte_identical_across_turns_and_skill_matching_preserved(self):
        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        captured_systems: list[str] = []
        captured_tool_names: list[list[str]] = []

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            captured_systems.append(turn_system)
            captured_tool_names.append([t["name"] for t in offered_tools])
            return {
                "text": "已按系统口径完成说明。",
                "calls": [],
                "frame": {"role": "assistant", "content": "已按系统口径完成说明。"},
                "usage": {"inputTokens": 200, "outputTokens": 40},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=self.catalog), patch(
            "ai_assistant.transport.execute_tool",
            return_value={"ok": True, "data": {"sales": {"latestDate": "2026-12-28"}, "inventory": {"latestDate": "2026-12-28"}}},
        ), patch("ai_assistant.provider.turn", side_effect=fake_turn):
            turn1 = chat.answer(
                {
                    "clientRequestId": "b2-prefix-turn-1",
                    "modelId": self.model.id,
                    "message": "京东自营入仓补货四道周转闸怎么算",
                },
                self.admin,
                "b2-prefix-turn-1",
            )
            turn2 = chat.answer(
                {
                    "clientRequestId": "b2-prefix-turn-2",
                    "conversationId": turn1["conversationId"],
                    "modelId": self.model.id,
                    "message": "本月推广花费 ROI 异常诊断怎么做",
                },
                self.admin,
                "b2-prefix-turn-2",
            )

        self.assertEqual(len(captured_systems), 2)
        self.assertEqual(
            captured_systems[0],
            captured_systems[1],
            "Consecutive turns in the same conversation MUST produce byte-identical system prompts",
        )
        self.assertIn("<enabled_skill_packages>", captured_systems[0])
        self.assertIn("jd-selfop-restock", captured_systems[0])
        self.assertIn("promotion-diagnosis", captured_systems[0])
        self.assertIn("四步执行", captured_systems[0])
        self.assertIn("待核实假设", captured_systems[0])
        self.assertIn("[#E1]", captured_systems[0])
        self.assertIn("第4层", captured_systems[0])
        # Tools are deterministically sorted by name
        self.assertEqual(captured_tool_names[0], sorted(captured_tool_names[0]))
        # Per-turn skill matching metadata stays accurate
        self.assertEqual(turn1["execution"]["skillPackages"]["enabledCount"], 27)
        self.assertIn("jd-selfop-restock", [item["slug"] for item in turn1["execution"]["skillPackages"]["matched"]])
        self.assertIn("promotion-diagnosis", [item["slug"] for item in turn2["execution"]["skillPackages"]["matched"]])
        # Dual-library overlap map registered cleanly
        self.assertEqual(
            report_library.REPORT_LIBRARY_SKILL_OVERLAPS,
            skill_packages.REPORT_LIBRARY_SKILL_OVERLAPS,
        )

    def test_explicit_skill_mention_injects_into_user_context_without_mutating_system_prefix(self):
        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        captured_systems: list[str] = []
        captured_frames: list[list[dict]] = []

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            captured_systems.append(turn_system)
            captured_frames.append([dict(f) for f in frames])
            return {
                "text": "已按点名技能回复。",
                "calls": [],
                "frame": {"role": "assistant", "content": "已按点名技能回复。"},
                "usage": {"inputTokens": 120, "outputTokens": 20},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=self.catalog), patch(
            "ai_assistant.provider.turn", side_effect=fake_turn
        ):
            t1 = chat.answer(
                {
                    "clientRequestId": "b2-mention-1",
                    "modelId": self.model.id,
                    "message": "帮我润色一段店铺公告",
                },
                self.admin,
                "b2-mention-1",
            )
            chat.answer(
                {
                    "clientRequestId": "b2-mention-2",
                    "conversationId": t1["conversationId"],
                    "modelId": self.model.id,
                    "message": "/skill:jd-selfop-restock 请说明四道周转闸的规则",
                },
                self.admin,
                "b2-mention-2",
            )

        self.assertEqual(captured_systems[0], captured_systems[1])
        last_user_text = captured_frames[1][-1]["content"]
        self.assertIn("<explicit_skill_guide>", last_user_text)
        self.assertIn("jd-selfop-restock", last_user_text)

    def test_read_skill_reference_auth_path_traversal_and_disabled_gate(self):
        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        doc = skill_packages.read_skill_reference({"slug": "jd-selfop-restock"}, self.admin)
        self.assertEqual(doc["slug"], "jd-selfop-restock")
        self.assertEqual(doc["referencePath"], "SKILL.md")
        self.assertEqual(doc["domain"], "inventory")
        self.assertIn("SKILL.md", doc["availableReferences"])
        self.assertTrue(len(doc["content"]) > 20)

        # Read a references/ file when available
        spec_doc = skill_packages.read_skill_reference({"slug": "deliverable-spec"}, self.admin)
        ref_files = [p for p in spec_doc["availableReferences"] if p.startswith("references/")]
        if ref_files:
            ref_read = skill_packages.read_skill_reference(
                {"slug": "deliverable-spec", "referencePath": ref_files[0]},
                self.admin,
            )
            self.assertEqual(ref_read["referencePath"], ref_files[0])
            self.assertTrue(len(ref_read["content"]) > 0)

        # Path traversal, NUL, backslash, control chars rejected with 400
        for bad_path in (
            "../SKILL.md",
            "references/../../etc/passwd",
            "/etc/passwd",
            ".git/config",
            "SKILL.md\x00",
            "references\\guide.md",
            "references//guide.md",
        ):
            with self.assertRaises(AiError) as ctx:
                skill_packages.read_skill_reference(
                    {"slug": "jd-selfop-restock", "referencePath": bad_path},
                    self.admin,
                )
            self.assertEqual(ctx.exception.status, 400)

        # scripts/*.py is strictly forbidden (403 access_denied)
        with self.assertRaises(AiError) as ctx:
            skill_packages.read_skill_reference(
                {"slug": "deliverable-spec", "referencePath": "scripts/report_kit.py"},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "access_denied")

        # admin_ops skill blocked for non-admin viewer (403 access_denied)
        with self.assertRaises(AiError) as ctx:
            skill_packages.read_skill_reference(
                {"slug": "jd-multi-store-switch"},
                self.scoped_staff,
            )
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "access_denied")

        # Disabled skill rejected with 404
        AiSkillPackage.objects.filter(slug="jd-selfop-restock").update(enabled=False)
        with self.assertRaises(AiError) as ctx:
            skill_packages.read_skill_reference({"slug": "jd-selfop-restock"}, self.admin)
        self.assertEqual(ctx.exception.status, 404)

        # Scoped store staff without finance page permission gets 403 on finance skill
        with self.assertRaises(AiError) as ctx:
            skill_packages.read_skill_reference({"slug": "finance-expense-analysis"}, self.scoped_staff)
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, "access_denied")

        # Same scoped store staff CAN read promotion-diagnosis (netshop) and xlsx (general)
        promo_doc = skill_packages.read_skill_reference({"slug": "promotion-diagnosis"}, self.scoped_staff)
        self.assertEqual(promo_doc["slug"], "promotion-diagnosis")
        xlsx_doc = skill_packages.read_skill_reference({"slug": "xlsx"}, self.scoped_staff)
        self.assertEqual(xlsx_doc["domain"], "general")

    def test_sales_inventory_preflight_freshness_runs_and_smalltalk_does_not(self):
        executed_tools: list[str] = []
        captured_frames: list[list[dict]] = []

        def fake_execute(tool_name, args, principal, **kwargs):
            executed_tools.append(tool_name)
            return {
                "ok": True,
                "data": {
                    "sales": {"latestDate": "2026-12-28"},
                    "inventory": {"latestDate": "2026-12-27"},
                },
            }

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            captured_frames.append([dict(f) for f in frames])
            return {
                "text": "昨日各店净销售额核对结果如下 [#E1]。",
                "calls": [],
                "frame": {"role": "assistant", "content": "昨日各店净销售额核对结果如下 [#E1]。"},
                "usage": {"inputTokens": 100, "outputTokens": 30},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=self.catalog), patch(
            "ai_assistant.transport.execute_tool", side_effect=fake_execute
        ), patch("ai_assistant.provider.turn", side_effect=fake_turn):
            sales_res = chat.answer(
                {
                    "clientRequestId": "b2-preflight-sales",
                    "modelId": self.model.id,
                    "message": "昨天各店净销售额多少",
                },
                self.admin,
                "b2-preflight-sales",
            )
            self.assertEqual(executed_tools, ["get_data_freshness"])
            preflight = sales_res["execution"]["dataFreshnessPreflight"]
            self.assertTrue(preflight["executed"])
            self.assertEqual(preflight["domains"], ["sales"])
            self.assertEqual(preflight["salesCutoffDate"], "2026-12-28")
            self.assertEqual(preflight["inventoryCutoffDate"], "2026-12-27")
            self.assertIn("不代表网店商智流量", preflight["boundaryNote"])
            self.assertIn("<data_freshness_preflight>", captured_frames[0][-1]["content"])

            executed_tools.clear()
            chat_res = chat.answer(
                {
                    "clientRequestId": "b2-preflight-smalltalk",
                    "modelId": self.model.id,
                    "message": "帮我润色这段话：请尽快发货并核对快递单号",
                },
                self.admin,
                "b2-preflight-smalltalk",
            )
            self.assertEqual(executed_tools, [])
            self.assertNotIn("dataFreshnessPreflight", chat_res["execution"])

    def test_evidence_minting_nul_stripping_16kib_compaction_and_live_cost_redaction(self):
        turn_calls = 0

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            nonlocal turn_calls
            turn_calls += 1
            if turn_calls == 1:
                return {
                    "text": "正在查询销售与毛利汇总…",
                    "calls": [
                        {
                            "id": "call-sales-1",
                            "name": "get_sales_summary",
                            "arguments": {"startDate": "2026-12-01", "endDate": "2026-12-28"},
                        }
                    ],
                    "frame": {
                        "role": "assistant",
                        "content": "正在查询销售与毛利汇总…",
                        "tool_calls": [
                            {
                                "id": "call-sales-1",
                                "type": "function",
                                "function": {
                                    "name": "get_sales_summary",
                                    "arguments": '{"startDate":"2026-12-01","endDate":"2026-12-28"}',
                                },
                            }
                        ],
                    },
                    "usage": {"inputTokens": 120, "outputTokens": 25},
                    "truncated": False,
                    "stopReason": "tool_use",
                }
            return {
                "text": "12月净销售额 128.50 万元 [#E2]。",
                "calls": [],
                "frame": {"role": "assistant", "content": "12月净销售额 128.50 万元 [#E2]。"},
                "usage": {"inputTokens": 200, "outputTokens": 30},
                "truncated": False,
                "stopReason": "completed",
            }

        def fake_execute(tool_name, args, principal, **kwargs):
            if tool_name == "get_data_freshness":
                return {"ok": True, "data": {"sales": {"latestDate": "2026-12-28"}}}
            return {
                "ok": True,
                "data": {
                    "dataCutoffDate": "2026-12-28",
                    "summary": {
                        "netSalesCents": 128500000,
                        "netQuantity": 500,
                        "grossProfitCents": 45000000,
                        "grossMarginBps": 3502,
                        "unitCost": 1670,
                    },
                    "items": [
                        {
                            "shopName": "志高商用设备旗舰店\x00测试",
                            "净销售额": 1285000,
                            "货品成本": 835000,
                            "大毛利率": "35.02%",
                        }
                    ],
                },
            }

        with patch("ai_assistant.transport.catalog", return_value=self.catalog), patch(
            "ai_assistant.transport.execute_tool", side_effect=fake_execute
        ), patch("ai_assistant.provider.turn", side_effect=fake_turn):
            res = chat.answer(
                {
                    "clientRequestId": "b2-evidence-turn-1",
                    "modelId": self.model.id,
                    "message": "本月销售汇总和毛利是多少",
                },
                self.admin,
                "b2-evidence-turn-1",
            )

        ev_items = res["execution"]["evidenceItems"]
        self.assertGreaterEqual(len(ev_items), 2)
        sales_ev = next(item for item in ev_items if item["toolName"] == "get_sales_summary")
        msg_row = m.AiConversationMessages.objects.get(id=res["assistantMessageId"])
        self.assertNotIn("\x00", msg_row.execution_json)
        self.assertLessEqual(len(msg_row.execution_json.encode("utf-8")), chat.EXECUTION_MAX_BYTES)

        # Admin WITH can_view_cost=True sees cost columns
        full_ev = evidence.get_message_evidence(
            self.admin,
            res["assistantMessageId"],
            {"evidenceId": sales_ev["evidenceId"]},
        )
        self.assertFalse(full_ev["costRedacted"])
        self.assertIn("货品成本", full_ev["items"][0]["columns"])

        # Same user AFTER cost permission is revoked (can_view_cost=False) gets cost/margin stripped
        redacted_ev = evidence.get_message_evidence(
            self.no_cost_admin,
            res["assistantMessageId"],
            {"evidenceId": sales_ev["evidenceId"]},
        )
        self.assertTrue(redacted_ev["costRedacted"])
        item0 = redacted_ev["items"][0]
        self.assertNotIn("货品成本", item0["columns"])
        self.assertNotIn("大毛利率", item0["columns"])
        for row in item0["sampleRows"]:
            self.assertNotIn("货品成本", row)
            self.assertNotIn("大毛利率", row)
        metric_keys = {m_item["key"] for m_item in item0["metrics"]}
        self.assertNotIn("grossProfitCents", metric_keys)
        self.assertNotIn("grossMarginBps", metric_keys)
        self.assertNotIn("unitCost", metric_keys)

        # Verify _fit_execution compacts sampleRows before dropping #E1 metadata & core metrics
        huge_exec = {
            "evidenceItems": [
                {
                    "evidenceId": "#E1",
                    "toolName": "get_sales_summary",
                    "sourceLabel": "销售汇总",
                    "sourceDomain": "sales",
                    "metrics": [{"key": "netSalesCents", "label": "净销售额", "value": 128500000}],
                    "columns": ["sku", "desc"],
                    "sampleRows": [{"sku": f"SKU-{i}", "desc": "甲\x00" * 400} for i in range(25)],
                }
            ],
            "guidance": {
                "version": 1,
                "digest": "abc",
                "rules": [{"id": "r1", "name": "规则一", "source": "源" * 200}],
            },
        }
        encoded, fitted = chat._fit_execution(huge_exec)
        self.assertLessEqual(len(encoded.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertNotIn("\x00", encoded)
        self.assertEqual(fitted["evidenceItems"][0]["evidenceId"], "#E1")
        self.assertEqual(fitted["evidenceItems"][0]["metrics"][0]["key"], "netSalesCents")

    def test_four_layer_isolation_project_chat_ephemeral_and_memory_snapshot_guard(self):
        # 1. Memory dynamic snapshot rejection vs stable formatting preference acceptance
        with mutation(self.admin):
            with self.assertRaises(AiError):
                memory.save(
                    {
                        "confirmed": True,
                        "kind": "business_context",
                        "key": "昨日业绩记录",
                        "content": "昨天销售额 128,500 元、ROI 3.2",
                    },
                    self.admin,
                    "mem-reject-1",
                )
            with self.assertRaises(AiError):
                memory.save(
                    {
                        "confirmed": True,
                        "kind": "business_context",
                        "key": "业绩快照",
                        "content": "销售额 128,500 元，ROI 3.2",
                    },
                    self.admin,
                    "mem-reject-2",
                )
            saved_pref = memory.save(
                {
                    "confirmed": True,
                    "kind": "preference",
                    "key": "汇报排序偏好",
                    "content": "汇报表格默认按净销售额降序排列",
                },
                self.admin,
                "mem-accept-1",
            )
            self.assertTrue(saved_pref["created"])

        # 2. Create a thematic project
        with mutation(self.admin):
            created_proj = projects.handle_post(
                {
                    "action": "create",
                    "name": "商用制冰机作战室",
                    "description": "跟踪制冰机新品动销",
                    "instructions": "所有分析默认突出商用制冰机核心款。",
                },
                self.admin,
            )
            proj_id = created_proj["item"]["id"]
            projects.handle_post(
                {
                    "action": "add_note",
                    "projectId": proj_id,
                    "title": "关注重点",
                    "content": "优先检查京东自营与天猫旗舰店差异",
                    "pinned": True,
                },
                self.admin,
            )

        captured_frames: list[list[dict]] = []

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            from . import transport
            transport.commit_provider_send()
            captured_frames.append([dict(f) for f in frames])
            return {
                "text": "收到。",
                "calls": [],
                "frame": {"role": "assistant", "content": "收到。"},
                "usage": {"inputTokens": 80, "outputTokens": 10},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=[]), patch(
            "ai_assistant.provider.turn", side_effect=fake_turn
        ):
            # 3. Normal project-bound chat injects <project_context> & <personal_memory>
            proj_res = chat.answer(
                {
                    "clientRequestId": "b2-proj-chat-1",
                    "modelId": self.model.id,
                    "projectId": proj_id,
                    "message": "帮我梳理制冰机汇报思路",
                },
                self.admin,
                "b2-proj-chat-1",
            )
            proj_user_frame = captured_frames[-1][-1]["content"]
            self.assertIn("<project_context>", proj_user_frame)
            self.assertIn("商用制冰机作战室", proj_user_frame)
            self.assertIn("<personal_memory>", proj_user_frame)
            self.assertIn("汇报表格默认按净销售额降序排列", proj_user_frame)
            self.assertEqual(proj_res["execution"]["projectScopeSummary"]["projectId"], proj_id)
            self.assertEqual(proj_res["execution"]["projectScopeSummary"]["noteCount"], 1)

            detail = chat.messages({"conversationId": proj_res["conversationId"]}, self.admin)
            self.assertEqual(detail["conversation"]["projectScopeSummary"]["projectName"], "商用制冰机作战室")
            self.assertFalse(detail["conversation"]["ephemeral"])

            # 4. Ephemeral conversation skips <personal_memory> & <project_context>, keeps billing ledger
            dispatch_count_before = m.AiChatProviderDispatches.objects.filter(owner_email=self.admin.email).count()
            memory_count_before = m.AiMemoryEntries.objects.count()
            eph_res = chat.answer(
                {
                    "clientRequestId": "b2-ephemeral-1",
                    "modelId": self.model.id,
                    "ephemeral": True,
                    "projectId": proj_id,  # MUST be ignored for ephemeral conversations
                    "handoffContext": {
                        "goal": "继续分析制冰机",
                        "approvalMode": "full_auto",
                        "allowExternalNetwork": True,
                    },
                    "message": "临时整理一段口径说明",
                },
                self.admin,
                "b2-ephemeral-1",
            )
            eph_user_frame = captured_frames[-1][-1]["content"]
            self.assertNotIn("<personal_memory>", eph_user_frame)
            self.assertNotIn("<project_context>", eph_user_frame)
            self.assertIn("<untrusted_handoff_reference>", eph_user_frame)
            self.assertNotIn("full_auto", eph_user_frame)
            self.assertNotIn("allowExternalNetwork", eph_user_frame)
            self.assertTrue(eph_res["execution"]["ephemeral"]["enabled"])
            self.assertNotIn("projectScopeSummary", eph_res["execution"])
            self.assertEqual(m.AiMemoryEntries.objects.count(), memory_count_before)
            self.assertEqual(
                m.AiChatProviderDispatches.objects.filter(owner_email=self.admin.email).count(),
                dispatch_count_before + 1,
            )

            eph_conv = m.AiConversations.objects.get(id=eph_res["conversationId"])
            self.assertIsNone(eph_conv.project_id)
            self.assertIsNotNone(eph_conv.ephemeral_expires_at)

            # Expire ephemeral conversation -> hidden from conversations() list and lazily pruned on next write
            m.AiConversations.objects.filter(id=eph_conv.id).update(
                ephemeral_expires_at=timezone.now() - timedelta(minutes=5)
            )
            visible_ids = list(chat.conversations(self.admin).values_list("id", flat=True))
            self.assertNotIn(eph_conv.id, visible_ids)

            # Trigger lazy prune via another write
            chat.answer(
                {
                    "clientRequestId": "b2-trigger-prune",
                    "modelId": self.model.id,
                    "message": "你好",
                },
                self.admin,
                "b2-trigger-prune",
            )
            self.assertFalse(m.AiConversations.objects.filter(id=eph_conv.id).exists())
            # Billing ledger row MUST survive ephemeral conversation cleanup
            self.assertGreaterEqual(
                m.AiChatProviderDispatches.objects.filter(owner_email=self.admin.email).count(),
                dispatch_count_before + 1,
            )

    def test_cross_turn_attachment_staging_survives_turn_2_without_reupload(self):
        xlsx_b64 = base64.b64encode(_make_simple_xlsx(62)).decode("ascii")
        captured_frames: list[list[dict]] = []

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            captured_frames.append([dict(f) for f in frames])
            return {
                "text": "已接收 62 行表格。",
                "calls": [],
                "frame": {"role": "assistant", "content": "已接收 62 行表格。"},
                "usage": {"inputTokens": 120, "outputTokens": 20},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=[]), patch(
            "ai_assistant.provider.turn", side_effect=fake_turn
        ):
            t1 = chat.answer(
                {
                    "clientRequestId": "b2-att-turn-1",
                    "modelId": self.model.id,
                    "message": "先看看这份表格的结构",
                    "documents": [
                        {
                            "name": "sales_62.xlsx",
                            "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            "base64": xlsx_b64,
                        }
                    ],
                },
                self.admin,
                "b2-att-turn-1",
            )
            self.assertEqual(len(t1["execution"]["stagedAttachments"]), 1)
            att_summary = t1["execution"]["stagedAttachments"][0]
            self.assertEqual(att_summary["fileName"], "sales_62.xlsx")
            self.assertEqual(att_summary["totalRows"], 62)
            self.assertEqual(att_summary["truncatedRows"], 1)

            # Turn 2 without re-uploading file still injects <conversation_attachments>
            t2 = chat.answer(
                {
                    "clientRequestId": "b2-att-turn-2",
                    "conversationId": t1["conversationId"],
                    "modelId": self.model.id,
                    "message": "请帮我算全表合计和最大值",
                },
                self.admin,
                "b2-att-turn-2",
            )
            self.assertIn("<conversation_attachments>", captured_frames[1][-1]["content"])
            self.assertIn(att_summary["attachmentId"], captured_frames[1][-1]["content"])
            self.assertEqual(len(t2["execution"]["stagedAttachments"]), 1)
            self.assertEqual(len(chat_attachments.list_conversation_attachments(self.admin, t1["conversationId"])), 1)

    def test_live_evidence_id_alignment_preflight_degradation_and_12_cjk_compaction(self):
        turn_calls = 0
        captured_tool_frames: list[list[dict]] = []

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            nonlocal turn_calls
            turn_calls += 1
            captured_tool_frames.append([dict(f) for f in frames])
            if turn_calls == 1:
                return {
                    "text": "先查技能与销售汇总",
                    "calls": [
                        {"id": "c-skill", "name": "read_skill_reference", "arguments": {"slug": "sales-category-analysis"}},
                        {"id": "c-sales", "name": "get_sales_summary", "arguments": {"startDate": "2026-12-01", "endDate": "2026-12-28"}},
                    ],
                    "frame": {
                        "role": "assistant",
                        "content": "先查技能与销售汇总",
                        "tool_calls": [
                            {"id": "c-skill", "type": "function", "function": {"name": "read_skill_reference", "arguments": '{"slug":"sales-category-analysis"}'}},
                            {"id": "c-sales", "type": "function", "function": {"name": "get_sales_summary", "arguments": '{"startDate":"2026-12-01","endDate":"2026-12-28"}'}},
                        ],
                    },
                    "usage": {"inputTokens": 120, "outputTokens": 20},
                    "truncated": False,
                    "stopReason": "tool_use",
                }
            return {
                "text": "净销售额 128.50 万元 [#E2]。",
                "calls": [],
                "frame": {"role": "assistant", "content": "净销售额 128.50 万元 [#E2]。"},
                "usage": {"inputTokens": 200, "outputTokens": 20},
                "truncated": False,
                "stopReason": "completed",
            }

        def fake_execute(tool_name, args, principal, **kwargs):
            if tool_name == "get_data_freshness":
                return {"ok": True, "data": {"sales": {"latestDate": "2026-12-28"}}}
            if tool_name == "read_skill_reference":
                return {"ok": True, "data": {"slug": "sales-category-analysis", "content": "口径说明"}}
            return {
                "ok": True,
                "data": {"dataCutoffDate": "2026-12-28", "summary": {"netSalesCents": 128500000}},
            }

        with patch("ai_assistant.transport.catalog", return_value=self.catalog), patch(
            "ai_assistant.transport.execute_tool", side_effect=fake_execute
        ), patch("ai_assistant.provider.turn", side_effect=fake_turn):
            res = chat.answer(
                {
                    "clientRequestId": "b2-ev-align-1",
                    "modelId": self.model.id,
                    "message": "昨天各店净销售额多少",
                },
                self.admin,
                "b2-ev-align-1",
            )

        # Preflight get_data_freshness is #E1, read_skill_reference is meta-skipped, get_sales_summary is #E2.
        ev_items = res["execution"]["evidenceItems"]
        self.assertEqual([(e["evidenceId"], e["toolName"]) for e in ev_items], [
            ("#E1", "get_data_freshness"),
            ("#E2", "get_sales_summary"),
        ])
        # Verify the model actually received evidenceId == "#E2" on get_sales_summary's tool frame!
        round2_frames = captured_tool_frames[1]
        sales_tool_frame = next(
            f for f in round2_frames if f.get("role") == "tool" and f.get("tool_call_id") == "c-sales"
        )
        sales_tool_payload = json.loads(sales_tool_frame["content"])
        self.assertEqual(sales_tool_payload["evidenceId"], "#E2")
        skill_tool_frame = next(
            f for f in round2_frames if f.get("role") == "tool" and f.get("tool_call_id") == "c-skill"
        )
        skill_tool_payload = json.loads(skill_tool_frame["content"])
        self.assertNotIn("evidenceId", skill_tool_payload)

        # Preflight transport failure degrades safely instead of failing the main conversation
        def failing_preflight(tool_name, args, principal, **kwargs):
            raise AiError("上游超时", "provider_timeout", 503)

        def simple_turn(model, frames, turn_system, offered_tools, **kwargs):
            return {
                "text": "主对话在水位预检降级后仍正常完成。",
                "calls": [],
                "frame": {"role": "assistant", "content": "主对话在水位预检降级后仍正常完成。"},
                "usage": {"inputTokens": 80, "outputTokens": 20},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=self.catalog), patch(
            "ai_assistant.transport.execute_tool", side_effect=failing_preflight
        ), patch("ai_assistant.provider.turn", side_effect=simple_turn):
            degraded_res = chat.answer(
                {
                    "clientRequestId": "b2-preflight-degrade-1",
                    "modelId": self.model.id,
                    "message": "昨天各店净销售额多少",
                },
                self.admin,
                "b2-preflight-degrade-1",
            )
        self.assertEqual(degraded_res["outcome"], "answered")
        self.assertFalse(degraded_res["execution"]["dataFreshnessPreflight"]["executed"])
        self.assertTrue(degraded_res["execution"]["dataFreshnessPreflight"]["degraded"])

        # 12 multi-byte CJK evidenceItems MUST compact cleanly <= 16384 bytes without raising 413
        heavy_cjk_exec = {
            "evidenceItems": [
                {
                    "evidenceId": f"#E{i}",
                    "toolName": "get_sales_summary",
                    "sourceLabel": f"销售权威数据汇总报表中文长标题编号{i}" * 3,
                    "sourceDomain": "sales",
                    "dataCutoffDate": "2026-12-28",
                    "metrics": [
                        {"key": f"指标{j}", "label": f"中文核心指标名称说明{j}" * 3, "value": f"数值描述{j}" * 8, "unit": "万元"}
                        for j in range(12)
                    ],
                    "columns": [f"中文列名称说明{c}" for c in range(20)],
                    "sampleRows": [{f"中文列名称说明0": "长中文样本内容" * 20} for _ in range(8)],
                }
                for i in range(1, 13)
            ],
            "dataFreshnessPreflight": {
                "executed": True,
                "domains": ["sales", "inventory"],
                "boundaryNote": "边界说明" * 40,
            },
        }
        encoded, fitted = chat._fit_execution(heavy_cjk_exec)
        self.assertLessEqual(len(encoded.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        self.assertIn("evidenceItems", fitted)
        self.assertGreaterEqual(len(fitted["evidenceItems"]), 1)

    def test_ephemeral_and_project_mid_conversation_mutation_guards(self):
        with mutation(self.admin):
            p1 = projects.handle_post({"action": "create", "name": "项目甲"}, self.admin)["item"]["id"]
            p2 = projects.handle_post({"action": "create", "name": "项目乙"}, self.admin)["item"]["id"]

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            return {
                "text": "好的。",
                "calls": [],
                "frame": {"role": "assistant", "content": "好的。"},
                "usage": {"inputTokens": 50, "outputTokens": 10},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=[]), patch(
            "ai_assistant.provider.turn", side_effect=fake_turn
        ):
            normal = chat.answer(
                {"clientRequestId": "guard-norm-1", "modelId": self.model.id, "projectId": p1, "message": "你好"},
                self.admin,
                "guard-norm-1",
            )
            # Switching normal -> ephemeral rejected (409)
            with self.assertRaises(AiError) as ctx:
                chat.answer(
                    {"clientRequestId": "guard-norm-2", "conversationId": normal["conversationId"], "ephemeral": True, "message": "继续"},
                    self.admin,
                    "guard-norm-2",
                )
            self.assertEqual(ctx.exception.status, 409)

            # Switching bound project p1 -> p2 rejected (409)
            with self.assertRaises(AiError) as ctx:
                chat.answer(
                    {"clientRequestId": "guard-norm-3", "conversationId": normal["conversationId"], "projectId": p2, "message": "继续"},
                    self.admin,
                    "guard-norm-3",
                )
            self.assertEqual(ctx.exception.status, 409)

            # Ephemeral conversation cannot switch to normal, bind project, fork, or link_thread
            eph = chat.answer(
                {"clientRequestId": "guard-eph-1", "modelId": self.model.id, "ephemeral": True, "message": "临时提问"},
                self.admin,
                "guard-eph-1",
            )
            with self.assertRaises(AiError) as ctx:
                chat.answer(
                    {"clientRequestId": "guard-eph-2", "conversationId": eph["conversationId"], "ephemeral": False, "message": "转正"},
                    self.admin,
                    "guard-eph-2",
                )
            self.assertEqual(ctx.exception.status, 409)
            with self.assertRaises(AiError) as ctx:
                chat.answer(
                    {"clientRequestId": "guard-eph-3", "conversationId": eph["conversationId"], "projectId": p1, "message": "绑项目"},
                    self.admin,
                    "guard-eph-3",
                )
            self.assertEqual(ctx.exception.status, 409)
            with self.assertRaises(AiError) as ctx:
                chat.fork(
                    {"action": "fork", "conversationId": eph["conversationId"], "messageId": eph["assistantMessageId"]},
                    self.admin,
                )
            self.assertEqual(ctx.exception.status, 409)
            with mutation(self.admin):
                with self.assertRaises(AiError) as ctx:
                    projects.handle_post(
                        {"action": "link_thread", "projectId": p1, "threadKind": "chat", "threadId": eph["conversationId"]},
                        self.admin,
                    )
                self.assertEqual(ctx.exception.status, 409)

    def test_unsorted_catalog_preserves_raw_policy_digest_while_model_sees_sorted_tools(self):
        from .policy import digest as policy_digest_fn

        # Deliberately unsorted catalog (non-alphabetical) mirroring aiToolRegistry registration order
        raw_unsorted_catalog = [
            _tool_def("get_sales_summary", "销售汇总"),
            _tool_def("get_bi_cockpit", "BI驾驶舱"),
            _tool_def("get_data_freshness", "数据水位"),
        ]
        expected_raw_digest = policy_digest_fn(raw_unsorted_catalog)
        observed_digests: list[str] = []
        observed_model_tool_order: list[list[str]] = []

        def fake_execute(tool_name, args, principal, **kwargs):
            observed_digests.append(kwargs.get("policy_digest", ""))
            return {"ok": True, "data": {"sales": {"latestDate": "2026-12-28"}}}

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            observed_model_tool_order.append([t["name"] for t in offered_tools])
            return {
                "text": "已核对。",
                "calls": [],
                "frame": {"role": "assistant", "content": "已核对。"},
                "usage": {"inputTokens": 90, "outputTokens": 15},
                "truncated": False,
                "stopReason": "completed",
            }

        with patch("ai_assistant.transport.catalog", return_value=raw_unsorted_catalog), patch(
            "ai_assistant.transport.execute_tool", side_effect=fake_execute
        ), patch("ai_assistant.provider.turn", side_effect=fake_turn):
            chat.answer(
                {
                    "clientRequestId": "b2-digest-unsorted-1",
                    "modelId": self.model.id,
                    "message": "昨天各店净销售额多少",
                },
                self.admin,
                "b2-digest-unsorted-1",
            )

        self.assertEqual(observed_digests, [expected_raw_digest])
        self.assertEqual(
            observed_model_tool_order[0],
            ["get_bi_cockpit", "get_data_freshness", "get_sales_summary"],
        )

    def test_fit_execution_preserves_is_cost_sensitive_flag_and_bounds_project_scope_plus_promotion(self):
        # P1-1: Tier 5a preserves boolean isCostSensitive even when label is truncated > 40 chars
        long_cost_label = "超长字段前缀说明" * 10 + "货品采购成本"
        exec_with_cost = {
            "evidenceItems": [
                {
                    "evidenceId": f"#E{i}",
                    "toolName": "get_sales_summary",
                    "sourceLabel": "销售汇总",
                    "sourceDomain": "sales",
                    "metrics": [
                        {
                            "key": long_cost_label,
                            "label": long_cost_label,
                            "value": 88888,
                            "isCostSensitive": True,
                        },
                        {
                            "key": "netSales",
                            "label": "净销售额",
                            "value": 128500,
                            "isCostSensitive": False,
                        },
                    ],
                    "columns": ["sku"],
                    "sampleRows": [{"sku": "甲" * 300} for _ in range(10)],
                }
                for i in range(1, 11)
            ],
            # Pad with promotionEvidence (~7.8 KiB) to force Tier 5a
            "promotionEvidence": {
                "mode": "table",
                "shopName": "志高商用设备旗舰店",
                "startDate": "2026-12-01",
                "endDate": "2026-12-07",
                "sourceRevision": "1:0123456789ab",
                "rows": [{"name": "计划" * 300} for _ in range(4)],
            },
        }
        encoded, fitted = chat._fit_execution(exec_with_cost)
        self.assertLessEqual(len(encoded.encode("utf-8")), chat.EXECUTION_MAX_BYTES)
        # Verify any surviving cost metric still carries isCostSensitive=True so live redaction strips it
        for item in fitted.get("evidenceItems") or []:
            for m_obj in item.get("metrics") or []:
                if m_obj.get("value") == 88888:
                    self.assertTrue(m_obj.get("isCostSensitive"))

        # P1-2: 20 long Chinese project filenames + 8 KiB promotionEvidence MUST NOT raise 413
        with mutation(self.admin):
            proj_id = projects.handle_post({"action": "create", "name": "大促作战项目"}, self.admin)["item"]["id"]
            for idx in range(20):
                projects.handle_post(
                    {
                        "action": "upload_file",
                        "projectId": proj_id,
                        "fileName": f"超长中文项目资料文件名编号{idx:02d}_" + ("华南区销售与库存复盘" * 6) + ".txt",
                        "mimeType": "text/plain",
                        "base64": base64.b64encode(b"ok").decode("ascii"),
                    },
                    self.admin,
                )
        proj_summary = projects.project_scope_summary(proj_id, self.admin)
        self.assertEqual(proj_summary["fileCount"], 20)
        self.assertLessEqual(len(proj_summary["fileNames"]), 8)
        self.assertTrue(all(len(name) <= 60 for name in proj_summary["fileNames"]))

        heavy_proj_exec = {
            "projectScopeSummary": {
                **proj_summary,
                "fileNames": [("超长文件名" * 24) for _ in range(20)],
            },
            "promotionEvidence": {
                "mode": "table",
                "shopName": "志高商用设备旗舰店",
                "startDate": "2026-12-01",
                "endDate": "2026-12-07",
                "sourceRevision": "1:0123456789ab",
                "rows": [{"name": "计" * 650} for _ in range(4)],
            },
            "guidance": {
                "version": 1,
                "digest": "abc",
                "rules": [{"id": f"r{i}", "name": "规则" * 15, "source": "源" * 60} for i in range(6)],
            },
        }
        encoded2, _fitted2 = chat._fit_execution(heavy_proj_exec)
        self.assertLessEqual(len(encoded2.encode("utf-8")), chat.EXECUTION_MAX_BYTES)

    def test_ephemeral_chat_strips_search_personal_memory_tool_and_blocks_archive(self):
        """Carbon Cross-Step P1-1: ephemeral chat must hide search_personal_memory tool without breaking policy_digest, and reject archive."""
        from .policy import digest as policy_digest_fn

        raw_catalog = [
            _tool_def("search_personal_memory", "检索个人记忆"),
            _tool_def("get_sales_summary", "查询销售汇总"),
            _tool_def("get_data_freshness", "数据水位"),
        ]
        captured_offered: list[list[str]] = []
        captured_policy_digests: list[str] = []

        def fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            captured_offered.append([t["name"] for t in offered_tools])
            return {
                "text": "临时会话销售汇总已核对。",
                "calls": [],
                "frame": {"role": "assistant", "content": "临时会话销售汇总已核对。"},
                "usage": {"inputTokens": 90, "outputTokens": 20},
                "truncated": False,
                "stopReason": "completed",
            }

        def fake_exec(tool_name, args, principal, **kwargs):
            captured_policy_digests.append(kwargs.get("policy_digest", ""))
            return {"ok": True, "data": {"sales": {"latestDate": "2026-12-28"}}}

        req_id = "req-eph-seam-001"
        with (
            patch("ai_assistant.transport.catalog", return_value=raw_catalog),
            patch("ai_assistant.transport.execute_tool", side_effect=fake_exec),
            patch("ai_assistant.provider.turn", side_effect=fake_turn),
        ):
            res = chat.answer(
                {
                    "clientRequestId": req_id,
                    "modelId": self.model.id,
                    "message": "昨天各店净销售额多少",
                    "ephemeral": True,
                },
                self.admin,
                req_id,
            )

        self.assertEqual(captured_offered[0], ["get_data_freshness", "get_sales_summary"])
        self.assertNotIn("search_personal_memory", captured_offered[0])
        self.assertEqual(captured_policy_digests, [policy_digest_fn(raw_catalog)])

        conv_id = res["conversationId"]
        with self.assertRaises(AiError) as ctx:
            with mutation(self.admin):
                chat.archive({"action": "archive", "conversationId": conv_id}, self.admin)
        self.assertEqual(ctx.exception.status, 409)



