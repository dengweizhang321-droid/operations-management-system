"""Stage F: End-to-end & Red-Team Adversarial Tests for Full Bidirectional DingTalk Integration."""
from __future__ import annotations

import base64
from datetime import timedelta
import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.utils import timezone
from sales.auth import Principal
from workflow import automation_run_query

from . import (
    action_drafts,
    chat,
    dingtalk,
    dingtalk_settings,
    dingtalk_transport,
    document_parser,
    dws_bridge,
    file_generator,
    knowledge_rag,
    models as m,
    provider,
    system_actions,
    tests,
)
from .policy import AiError, EMPTY_BUSINESS_SCOPE
from .project_models import AiConfirmedActionDraft
from .test_dataset_chat import wire
from .tests import ADMIN


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DingTalkFullIntegrationTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.l2_operator = self.owner  # scoped analyst/operator
        self.l1_admin = self.user("boss@example.invalid", "admin", None)  # real AppUser L1 admin
        self.scoped_admin = self.user("scoped-admin@example.invalid", "admin", self.owner.scope)
        self.l3_colleague = Principal(
            "colleague-staff99@dingtalk.local",
            "钉钉同事(ff99)",
            "viewer",
            dict(EMPTY_BUSINESS_SCOPE),
        )
        self.base_config = {
            "version": 1,
            "enabled": True,
            "profile": "corp:operator",
            "corpId": "corp",
            "unifiedAppId": "app",
            "robotCode": "robot",
            "robotName": "志高助手",
            "groups": [{"id": "group", "name": "测试群聊"}],
            "bindings": [
                {"senderId": "boss", "ownerEmail": self.l1_admin.email, "role": "admin", "scope": None},
                {"senderId": "staff", "ownerEmail": self.l2_operator.email, "role": self.l2_operator.role, "scope": self.l2_operator.scope},
            ],
        }
        dingtalk_settings.initialize(self.base_config)

    def _msg(self, **overrides):
        return {
            "robotCode": "robot",
            "senderCorpId": "corp",
            "senderStaffId": "boss",
            "conversationType": "1",
            "conversationId": "dm-boss",
            "msgtype": "text",
            "msgId": "msg-1",
            "createAt": int(timezone.now().timestamp() * 1000),
            "text": {"content": "测试问题"},
            **overrides,
        }

    def _parse_doc(self, name: str, raw: bytes) -> dict:
        return document_parser.parse_document(raw, file_name=name)

    # --- Stage A: Multi-format parser & DWS allowlist ---
    def test_stage_a_legacy_xls_html_and_spreadsheetml_parsing(self):
        html_xls = "<html><body><table><tr><th>店铺</th><th>净销售额</th></tr><tr><td>志高旗舰店</td><td>12800</td></tr></table></body></html>".encode("utf-8")
        parsed_html = self._parse_doc("导出明细.xls", html_xls)
        self.assertEqual(parsed_html["kind"], "xls")
        self.assertIn("志高旗舰店", parsed_html["text"])
        self.assertIn("12800", parsed_html["text"])

        xml_xls = (
            '<?xml version="1.0"?><Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet">'
            '<Worksheet ss:Name="日报" xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
            '<Table><Row><Cell><Data ss:Type="String">品名</Data></Cell><Cell><Data ss:Type="Number">99</Data></Cell></Row></Table>'
            '</Worksheet></Workbook>'
        ).encode("utf-8")
        parsed_xml = self._parse_doc("erp_export.xls", xml_xls)
        self.assertEqual(parsed_xml["kind"], "xls")
        self.assertIn("品名", parsed_xml["text"])
        self.assertIn("99", parsed_xml["text"])

    def test_stage_a_dws_bridge_never_exposes_personal_chat_send(self):
        self.assertNotIn("chat.send", dws_bridge.WRITE_CONFIRM_COMMANDS)
        self.assertNotIn("chat.dm", dws_bridge.WRITE_CONFIRM_COMMANDS)
        self.assertNotIn("chat.send_to_group", dws_bridge.WRITE_CONFIRM_COMMANDS)
        self.assertIn("oa.approve", dws_bridge.WRITE_CONFIRM_COMMANDS)
        self.assertIn("mail.send", dws_bridge.WRITE_CONFIRM_COMMANDS)
        self.assertIn("drive.archive_file", dws_bridge.WRITE_CONFIRM_COMMANDS)
        with self.assertRaises(AiError) as ctx:
            dws_bridge.execute_confirmed_write("chat.dm", {}, "a" * 64, self.l1_admin)
        self.assertEqual(ctx.exception.status, 403)

    def test_autoimport_recent_runs_use_the_reader_contract(self):
        def run(run_id: str, day: str, status: str) -> dict:
            return {
                "logicalRunId": run_id, "chainKey": "jd_products", "planDate": day, "ruleKey": "jd-products-a",
                "overallStatus": status, "finalOutcome": "", "lastErrorClass": None, "lastFinishedAt": None,
            }

        seen: list[str] = []
        rows = [run("r-new", "2026-12-24", "finished"), run("r-old", "2026-12-20", "failed")]

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, _size=None):
                return json.dumps({"items": rows}).encode("utf-8")

        def urlopen(request, timeout=None):
            seen.append(request.full_url)
            return Response()

        with (
            patch("ai_assistant.system_actions._signed_internal_headers", return_value={}),
            patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=urlopen),
        ):
            recent = system_actions._fetch_recent_automation_runs(self.l1_admin, rule_key="jd-products-a")
            self.assertEqual(recent[0]["ruleKey"], "jd-products-a")
            self.assertEqual(recent[0]["businessDate"], "2026-12-24")
            query = parse_qs(urlsplit(seen[0]).query)
            self.assertEqual(query, {"page": ["1"], "pageSize": ["15"], "ruleKey": ["jd-products-a"]})
            options = automation_run_query.parse_run_list_options(
                {"ruleKey": query["ruleKey"][0]}, page=int(query["page"][0]), page_size=int(query["pageSize"][0])
            )
            self.assertEqual(options.rule_key, "jd-products-a")
            # The rule already succeeded on its latest day: the older failure is not queued again.
            with self.assertRaises(AiError) as ctx:
                system_actions.trigger_autoimport({"ruleKey": "jd-products-a"}, self.l1_admin)
            self.assertEqual(ctx.exception.status, 400)
        with patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=OSError("down")):
            self.assertIsNone(system_actions._fetch_recent_automation_runs(self.l1_admin))

    # --- Stage B: Red-Team 3-Tier RBAC Isolation ---
    def test_red_team_l2_and_l3_cannot_access_dws_system_actions_or_admin_drafts(self):
        for low_priv in (self.l2_operator, self.scoped_admin, self.l3_colleague):
            with self.subTest(actor=low_priv.email):
                with self.assertRaises(AiError) as e1:
                    dws_bridge.call_readonly("doc.recent", {}, low_priv)
                self.assertEqual(e1.exception.status, 403)

                with self.assertRaises(AiError) as e2:
                    system_actions.read_autoimport_status(low_priv)
                self.assertEqual(e2.exception.status, 403)

                with self.assertRaises(AiError) as e3:
                    action_drafts.create_draft(
                        {"actionKind": "dingtalk_todo_draft", "title": "越权待办", "payload": {"title": "越权待办"}},
                        low_priv,
                    )
                self.assertEqual(e3.exception.status, 403)

                with self.assertRaises(AiError) as e4:
                    action_drafts.generate_file_action({"format": "xlsx", "title": "越权报表"}, low_priv)
                self.assertEqual(e4.exception.status, 403)

    def test_stage_b_l3_colleague_toggle_and_zero_db_tool_rag_isolation(self):
        # Default allowAllColleagues=False -> unbound colleague rejected 403
        cfg_off = dingtalk_settings.effective(self.base_config)
        self.assertFalse(cfg_off["allowAllColleagues"])
        with self.assertRaises(AiError) as err:
            dingtalk.accept(cfg_off, self._msg(senderStaffId="unbound-colleague", msgId="l3-blocked"))
        self.assertEqual(err.exception.code, "dingtalk_sender_unbound")

        # Enable allowAllColleagues=True via settings save
        ver = dingtalk_settings.read(self.l1_admin)["config"]["version"]
        saved = dingtalk_settings.save(
            {
                "enabled": True,
                "allowAllColleagues": True,
                "groups": [{"id": "group", "name": "测试群聊", "enabled": True}],
                "expectedVersion": ver,
            },
            self.l1_admin,
        )
        self.assertTrue(saved["config"]["allowAllColleagues"])

        # Seed a public product knowledge doc via confirmed system_knowledge_ingest_draft
        kb_draft = action_drafts.create_draft(
            {
                "actionKind": "system_knowledge_ingest_draft",
                "title": "810切菜机规格表",
                "payload": {
                    "title": "810切菜机规格表",
                    "category": "切菜机",
                    "fileName": "810规格.md",
                    "content": "型号 810 全自动切菜机：额定功率 1500W，电压 220V，机身 304 不锈钢。",
                },
            },
            self.l1_admin,
        )["item"]
        kb_done = action_drafts.confirm_by_code(kb_draft["confirmCode"], self.l1_admin)
        self.assertEqual(kb_done["item"]["status"], "executed")

        cfg_on = dingtalk_settings.effective(self.base_config)
        receipt_id = dingtalk.accept(
            cfg_on,
            self._msg(senderStaffId="unbound-colleague", msgId="l3-allowed", text={"content": "810切菜机功率是多少"}),
        )
        sender = Mock()
        with patch.object(chat.transport, "catalog") as catalog_mock, \
                patch.object(chat.transport, "execute_tool") as exec_mock, \
                patch.object(provider, "decrypt", return_value="test"), \
                patch.object(provider, "bounded_json", return_value=wire("openai_compatible", answer="810全自动切菜机额定功率为 1500W [出处：810切菜机规格表]。")) as http:
            dingtalk.step(lambda: dingtalk_settings.effective(self.base_config), sender)
            dingtalk.step(lambda: dingtalk_settings.effective(self.base_config), sender)
        # Critical Red-Team assertion: L3 colleague NEVER calls catalog or ANY business DB tool!
        catalog_mock.assert_not_called()
        exec_mock.assert_not_called()
        # Verify RAG context was injected into the LLM prompt
        user_prompt = http.call_args.args[1]["messages"][-1]["content"]
        self.assertIn("<product_knowledge>", user_prompt)
        self.assertIn("1500W", user_prompt)
        row = m.AiDingTalkReceipt.objects.get(pk=receipt_id)
        self.assertEqual(row.status, "sent")
        self.assertIn("1500W", sender.call_args_list[-1].args[1])

    def test_stage_b_multimodal_ingress_audio_picture_file_richtext(self):
        cfg = dingtalk_settings.effective(self.base_config)
        # Audio
        r_audio = dingtalk.accept(
            cfg,
            self._msg(msgId="m-audio", msgtype="audio", text=None, content={"recognition": "查一下今天待办"}),
        )
        self.assertEqual(m.AiDingTalkReceipt.objects.get(pk=r_audio).prompt, "查一下今天待办")

        # Picture
        r_pic = dingtalk.accept(
            cfg,
            self._msg(msgId="m-pic", msgtype="picture", text=None, content={"downloadCode": "dl-pic-123"}),
        )
        atts_pic = json.loads(m.AiDingTalkReceipt.objects.get(pk=r_pic).attachments_json)
        self.assertEqual(atts_pic[0]["kind"], "picture")
        self.assertEqual(atts_pic[0]["downloadCode"], "dl-pic-123")

        # File
        r_file = dingtalk.accept(
            cfg,
            self._msg(msgId="m-file", msgtype="file", text=None, content={"downloadCode": "dl-file-456", "fileName": "周报.csv"}),
        )
        atts_file = json.loads(m.AiDingTalkReceipt.objects.get(pk=r_file).attachments_json)
        self.assertEqual(atts_file[0]["fileName"], "周报.csv")

        # RichText
        r_rich = dingtalk.accept(
            cfg,
            self._msg(
                msgId="m-rich",
                msgtype="richText",
                text=None,
                content={"richText": [{"text": "帮我看看这张图"}, {"downloadCode": "dl-rt-789"}]},
            ),
        )
        row_rich = m.AiDingTalkReceipt.objects.get(pk=r_rich)
        self.assertIn("帮我看看这张图", row_rich.prompt)
        self.assertEqual(json.loads(row_rich.attachments_json)[0]["downloadCode"], "dl-rt-789")

    def test_stage_b_in_dingtalk_confirm_code_loop_expiry_hijack_and_idempotency(self):
        cfg = dingtalk_settings.effective(self.base_config)
        created = action_drafts.create_draft(
            {
                "actionKind": "dingtalk_todo_draft",
                "title": "复盘12月销售",
                "sourceChannel": "dingtalk",
                "payload": {"title": "复盘12月销售"},
            },
            self.l1_admin,
        )["item"]
        code = created["confirmCode"]
        self.assertEqual(len(code), 4)

        # Red-Team: L2 colleague cannot hijack L1 admin's confirm code!
        dingtalk.accept(cfg, self._msg(senderStaffId="staff", conversationId="dm-staff", msgId="hijack-1", text={"content": f"确认 {code}"}))
        sender = Mock()
        with patch.object(dws_bridge, "execute_confirmed_write") as exec_write:
            dingtalk.step(lambda: cfg, sender)
            dingtalk.step(lambda: cfg, sender)
        exec_write.assert_not_called()
        self.assertIn("仅 L1 超级管理员", sender.call_args_list[-1].args[1])

        # Legitimate L1 admin replies `确认 XXXX` in DingTalk
        dingtalk.accept(cfg, self._msg(senderStaffId="boss", msgId="confirm-1", text={"content": f"确认 {code}"}))
        with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True, "taskId": "t-1"}) as exec_write:
            dingtalk.step(lambda: cfg, sender)
            dingtalk.step(lambda: cfg, sender)
        exec_write.assert_called_once()
        self.assertIn("已确认并执行", sender.call_args_list[-1].args[1])

        # Replay idempotency: confirming again does NOT re-execute write!
        with patch.object(dws_bridge, "execute_confirmed_write") as exec_write_2:
            res_replay = action_drafts.confirm_by_code(code, self.l1_admin)
        exec_write_2.assert_not_called()
        self.assertTrue(res_replay["replayed"])

        # Expired draft (> 15 min) must be rejected 410
        exp_draft = action_drafts.create_draft(
            {"actionKind": "dingtalk_todo_draft", "title": "过期草稿", "payload": {"title": "过期草稿"}},
            self.l1_admin,
        )["item"]
        AiConfirmedActionDraft.objects.filter(id=exp_draft["id"]).update(expires_at=timezone.now() - timedelta(minutes=1))
        with self.assertRaises(AiError) as exp_err:
            action_drafts.confirm_by_code(exp_draft["confirmCode"], self.l1_admin)
        self.assertEqual(exp_err.exception.status, 410)

    # --- Stage C: Multi-format File Generation & Round-Trip Verification ---
    def test_stage_c_generate_all_formats_and_round_trip_parse(self):
        sheets = [{"name": "销售汇总", "headers": ["店铺", "净销售额"], "rows": [["志高旗舰店", 12800.5], ["登荣专卖店", 6400]]}]
        sections = [{"heading": "核心结论", "paragraphs": ["本月商用饮水机同比增长 18%。"], "bullets": ["重点推 810 切菜机"], "table": {"headers": ["指标", "数值"], "rows": [["GMV", "19200.5"]]}}]

        # XLSX round-trip
        xlsx = file_generator.generate_business_file(fmt="xlsx", title="12月经营报表", sheets=sheets)
        xlsx_raw = base64.b64decode(xlsx["contentBase64"])
        self.assertTrue(xlsx_raw.startswith(b"PK\x03\x04"))
        parsed_xlsx = self._parse_doc(xlsx["fileName"], xlsx_raw)
        self.assertIn("志高旗舰店", parsed_xlsx["text"])
        self.assertIn("12800.5", parsed_xlsx["text"])

        # DOCX round-trip
        docx = file_generator.generate_business_file(fmt="docx", title="12月复盘报告", sections=sections)
        docx_raw = base64.b64decode(docx["contentBase64"])
        self.assertTrue(docx_raw.startswith(b"PK\x03\x04"))
        parsed_docx = self._parse_doc(docx["fileName"], docx_raw)
        self.assertIn("商用饮水机同比增长 18%", parsed_docx["text"])

        # PDF
        pdf = file_generator.generate_business_file(fmt="pdf", title="12月复盘PDF", sections=sections)
        pdf_raw = base64.b64decode(pdf["contentBase64"])
        self.assertTrue(pdf_raw.startswith(b"%PDF-"))

        # HTML, CSV, MD
        html_out = file_generator.generate_business_file(fmt="html", title="网页报告", sections=sections)
        self.assertTrue(base64.b64decode(html_out["contentBase64"]).lstrip().lower().startswith(b"<!doctype html"))
        csv_out = file_generator.generate_business_file(fmt="csv", title="明细导出", sheets=sheets)
        self.assertIn("志高旗舰店", base64.b64decode(csv_out["contentBase64"]).decode("utf-8-sig"))
        md_out = file_generator.generate_business_file(fmt="md", title="Markdown报告", sections=sections)
        self.assertIn("核心结论", base64.b64decode(md_out["contentBase64"]).decode("utf-8"))

        # Action handler stores lightweight metadata (no base64 bloat) and auto-archives when requested
        with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True, "folderName": "AI生成归档-2026-12"}) as arch:
            res = action_drafts.generate_file_action(
                {"action": "generate_file", "format": "xlsx", "title": "归档测试", "sheets": sheets, "autoArchive": True},
                self.l1_admin,
            )
        self.assertNotIn("contentBase64", res["file"])
        self.assertTrue(res["file"]["fileId"].startswith("ai-file-"))
        self.assertEqual(res["archive"]["folderName"], "AI生成归档-2026-12")
        arch.assert_called_once()

        # Owner can load file; L2 colleague cannot
        meta, raw = action_drafts.load_generated_file(res["file"]["fileId"], self.l1_admin)
        self.assertTrue(raw.startswith(b"PK\x03\x04"))
        with self.assertRaises(AiError) as forbid:
            action_drafts.load_generated_file(res["file"]["fileId"], self.l2_operator)
        self.assertEqual(forbid.exception.status, 403)

    # --- Stage D & E: System Actions & Proactive Bot Notification ---
    def test_stage_d_and_e_bot_notify_oa_mail_and_system_config(self):
        # 1. Proactive bot notify strictly uses dingtalk_transport.send_proactive_bot_message (never personal DM)
        d_bot = action_drafts.create_draft(
            {
                "actionKind": "dingtalk_bot_notify_draft",
                "title": "通知运营同事核对库存",
                "payload": {"targetKind": "staff", "targetId": "staff-001", "content": "请今天 17:00 前核对广东仓库存。"},
            },
            self.l1_admin,
        )["item"]
        with patch.object(dingtalk_transport, "send_proactive_bot_message", return_value={"state": "accepted", "botName": "志高助手"}) as bot_send:
            res_bot = action_drafts.confirm_by_code(
                d_bot["confirmCode"],
                self.l1_admin,
                config_reader=lambda: dingtalk_settings.effective(self.base_config),
            )
        bot_send.assert_called_once()
        self.assertEqual(res_bot["item"]["status"], "executed")

        # 2. OA approve & Mail send route to DWS bridge with confirmation digest
        for kind, expected_cmd, payload in (
            ("dingtalk_oa_approve_draft", "oa.approve", {"instanceId": "inst-1", "taskId": "task-1", "remark": "同意"}),
            ("dingtalk_mail_draft", "mail.send", {"to": "colleague@example.com", "subject": "周报", "content": "请查收"}),
        ):
            with patch.object(dws_bridge, "call_readonly", return_value={"ok": True, "result": {"title": "审批单"}}):
                d = action_drafts.create_draft({"actionKind": kind, "title": kind, "payload": payload}, self.l1_admin)["item"]
            with patch.object(dws_bridge, "execute_confirmed_write", return_value={"ok": True}) as dws_exec:
                done = action_drafts.confirm_by_code(d["confirmCode"], self.l1_admin)
            self.assertEqual(done["item"]["status"], "executed")
            self.assertEqual(dws_exec.call_args.args[0], expected_cmd)

        # 3. System config update (dingtalk_colleagues toggle)
        d_cfg = action_drafts.create_draft(
            {
                "actionKind": "system_config_update_draft",
                "title": "开启全员同事产品知识库问答",
                "payload": {"target": "dingtalk_colleagues", "allowAllColleagues": True},
            },
            self.l1_admin,
        )["item"]
        done_cfg = action_drafts.confirm_by_code(d_cfg["confirmCode"], self.l1_admin)
        self.assertEqual(done_cfg["item"]["status"], "executed")
        self.assertTrue(dingtalk_settings.read(self.l1_admin)["config"]["allowAllColleagues"])

        # 4. System autoimport trigger calls workflow_writer requeue with logicalRunId
        run_uuid = "11111111-2222-3333-4444-555555555555"
        d_imp = action_drafts.create_draft(
            {
                "actionKind": "system_autoimport_trigger_draft",
                "title": "重新排队京东抓数任务",
                "payload": {"logicalRunId": run_uuid},
            },
            self.l1_admin,
        )["item"]
        with patch.object(system_actions, "trigger_autoimport", return_value={"ok": True, "logicalRunId": run_uuid}) as trig:
            done_imp = action_drafts.confirm_by_code(d_imp["confirmCode"], self.l1_admin)
        self.assertEqual(done_imp["item"]["status"], "executed")
        trig.assert_called_once()
