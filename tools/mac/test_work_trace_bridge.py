"""Comprehensive offline unit tests for WT-1:
- 5792 DWS bridge 9 fixes + trace.dingtalk_daily
- 5794 work_trace_local_bridge (HMAC, secret file, files, Chrome WAL, git, archive-markdown)
- install_work_trace_bridge (resident-parent posix_spawn launcher, fingerprint idempotency, plist)
- Mac stack / supervisor / publish / audit / bundle-scan wiring

Strictly offline: never touches real ~/Applications, real ~/Library/LaunchAgents,
real Chrome profiles, or running production services.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import importlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

MAC_DIR = Path(__file__).resolve().parent
STACK_DIR = MAC_DIR / "stack"
REPO_ROOT = MAC_DIR.parents[1]
BACKEND_DIR = REPO_ROOT / "backend"

for p in (str(MAC_DIR), str(STACK_DIR), str(BACKEND_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import dws_local_bridge as dws_bridge  # noqa: E402
import install_work_trace_bridge as wt_installer  # noqa: E402
import listen_audit  # noqa: E402
import scan_staff_bundle  # noqa: E402
import work_trace_local_bridge as wt_bridge  # noqa: E402

SHANGHAI_TZ = timezone(timedelta(hours=8))


def _sign(secret: str, ts: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + b"\n" + body, hashlib.sha256).hexdigest()


class DwsBridgeFixesTests(unittest.TestCase):
    def test_chat_messages_search_and_at_me_group_aliases(self):
        args_msg, _ = dws_bridge.build_command_invocation("chat.messages", {"cid": "cid_123", "limit": 20})
        self.assertIn("--group", args_msg)
        self.assertIn("cid_123", args_msg)

        args_msg2, _ = dws_bridge.build_command_invocation("chat.messages", {"groupName": "志高项目组"})
        self.assertEqual(args_msg2[args_msg2.index("--group") + 1], "志高项目组")

        args_search, _ = dws_bridge.build_command_invocation("chat.search", {"query": "报价", "groupName": "志高项目组"})
        self.assertIn("--group", args_search)
        self.assertEqual(args_search[args_search.index("--group") + 1], "志高项目组")
        self.assertNotIn("--chat-query", args_search)

        args_at, _ = dws_bridge.build_command_invocation("chat.at_me", {"cid": "cid_9", "days": 99})
        self.assertIn("--group", args_at)
        self.assertEqual(args_at[args_at.index("--group") + 1], "cid_9")
        self.assertEqual(args_at[args_at.index("--days") + 1], "30")

    def test_oa_list_box_alias_time_normalization_and_finish_time(self):
        # pending with ISO-8601 -> Shanghai epoch ms
        args_p, _ = dws_bridge.build_command_invocation(
            "oa.list",
            {"box": "pending", "start": "2026-12-28T00:00:00+08:00", "end": "2026-12-29"},
        )
        self.assertEqual(args_p[:2], ["oa", "+list-pending"])
        s_ms = args_p[args_p.index("--start") + 1]
        e_ms = args_p[args_p.index("--end") + 1]
        self.assertTrue(s_ms.isdigit() and len(s_ms) == 13)
        self.assertTrue(e_ms.isdigit() and len(e_ms) == 13)
        expected_s = str(int(datetime(2026, 12, 28, 0, 0, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000))
        expected_e = str(int(datetime(2026, 12, 29, 23, 59, 59, tzinfo=SHANGHAI_TZ).timestamp() * 1000))
        self.assertEqual(s_ms, expected_s)
        self.assertEqual(e_ms, expected_e)

        # submitted with ISO -> yyyy-MM-dd, --page 1, and --limit clamped to 20
        args_s, _ = dws_bridge.build_command_invocation(
            "oa.list",
            {"box": "submitted", "limit": 50, "start": "2026-12-28T10:00:00+08:00", "end": "2026-12-29T18:00:00+08:00"},
        )
        self.assertEqual(args_s[:2], ["oa", "+list-submitted"])
        self.assertEqual(args_s[args_s.index("--page") + 1], "1")
        self.assertEqual(args_s[args_s.index("--limit") + 1], "20")
        self.assertEqual(args_s[args_s.index("--create-time-from") + 1], "2026-12-28")
        self.assertEqual(args_s[args_s.index("--create-time-to") + 1], "2026-12-29")

        # executed with finishTime / dateField=finish -> --finish-time-from/to
        for extra in ({"finishTime": True}, {"dateField": "finish"}):
            args_e, _ = dws_bridge.build_command_invocation(
                "oa.list",
                {"box": "executed", "start": "2026-12-28T00:00:00+08:00", "end": "2026-12-28", **extra},
            )
            self.assertEqual(args_e[:2], ["oa", "+list-executed"])
            self.assertEqual(args_e[args_e.index("--finish-time-from") + 1], "2026-12-28")
            self.assertEqual(args_e[args_e.index("--finish-time-to") + 1], "2026-12-28")
            self.assertNotIn("--create-time-from", args_e)

    def test_report_list_clamps_size_and_19_day_window(self):
        args, _ = dws_bridge.build_command_invocation(
            "report.list",
            {"box": "outbox", "limit": 50, "start": "2026-11-01", "end": "2026-12-29"},
        )
        self.assertEqual(args[:2], ["report", "+outbox-list"])
        self.assertEqual(args[args.index("--size") + 1], "20")
        s_dt = datetime.fromisoformat(args[args.index("--start") + 1])
        e_dt = datetime.fromisoformat(args[args.index("--end") + 1])
        self.assertLessEqual(e_dt - s_dt, timedelta(days=19))

        # Default span is ~14 days (<= 19)
        args_def, _ = dws_bridge.build_command_invocation("report.list", {})
        s_def = datetime.fromisoformat(args_def[args_def.index("--start") + 1])
        e_def = datetime.fromisoformat(args_def[args_def.index("--end") + 1])
        self.assertLessEqual((e_def - s_def).days, 15)

    def test_drive_list_folder_aliases_and_validation(self):
        for key in ("folderId", "folder", "nodeId"):
            args, _ = dws_bridge.build_command_invocation("drive.list", {key: "node_ABC123"})
            self.assertEqual(args[args.index("--folder") + 1], "node_ABC123")
        args_root, _ = dws_bridge.build_command_invocation("drive.list", {})
        self.assertNotIn("--folder", args_root)
        with self.assertRaises(ValueError):
            dws_bridge.build_command_invocation("drive.list", {"folderId": "../etc/passwd"})

    def test_doc_read_extracts_alidocs_url_and_preserves_build_invocation(self):
        self.assertEqual(
            dws_bridge._extract_alidocs_node_id("https://alidocs.dingtalk.com/i/nodes/AbC123_x-9?utm=1#sec"),
            "AbC123_x-9",
        )
        # H8: build_command_invocation("doc.read", ...) stays compatible with Phase 4 tests & uses --query (not --title)
        self.assertEqual(
            dws_bridge.build_command_invocation("doc.read", {"nodeId": "node-abc", "scope": "outline"}),
            (["doc", "+fetch", "--node", "node-abc", "--scope", "outline", "--format", "json"], None),
        )
        self.assertEqual(
            dws_bridge.build_command_invocation(
                "doc.read", {"nodeId": "https://alidocs.dingtalk.com/i/nodes/N_98765?from=chat"}
            ),
            (["doc", "+fetch", "--node", "N_98765", "--scope", "full", "--format", "json"], None),
        )
        args_q, _ = dws_bridge.build_command_invocation("doc.read", {"query": "周报模板"})
        self.assertIn("--query", args_q)
        self.assertNotIn("--title", args_q)

        calls = []

        def fake_run(cli_args, **_kwargs):
            calls.append(cli_args)
            if cli_args[:2] == ["drive", "+inspect"]:
                return 0, {"data": {"file": {"extension": "adoc", "type": "FILE", "name": "demo"}}}, ""
            if cli_args[:2] == ["doc", "+fetch"]:
                return 0, {"text": "hello"}, ""
            return 1, None, "unexpected"

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run):
            status, body = dws_bridge._handle_smart_doc_read({
                "nodeId": "https://alidocs.dingtalk.com/i/nodes/N_98765?from=chat",
            })
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(any("--node" in c and "N_98765" in c for c in calls))

        status_bad, _ = dws_bridge._handle_smart_doc_read({"nodeId": "https://evil.example/i/nodes/abc"})
        self.assertEqual(status_bad, 422)

    def test_mail_list_dept_members_and_calendar_free_slots(self):
        args_m, _ = dws_bridge.build_command_invocation("mail.list", {"box": "unread", "limit": 10})
        self.assertEqual(args_m[:2], ["mail", "+unread-mail"])

        args_dept_num, _ = dws_bridge.build_command_invocation("contact.dept_members", {"deptId": "1"})
        self.assertEqual(args_dept_num, ["contact", "+list-dept-members", "--depts", "1", "--format", "json"])

        # M4: non-ASCII fullwidth digits and "0" must NOT be treated as numeric dept IDs
        for non_id in ("运营部", "１", "0"):
            args_dept_name, _ = dws_bridge.build_command_invocation("contact.dept_members", {"dept": non_id})
            self.assertEqual(args_dept_name, ["contact", "+dept-members", "--dept", non_id, "--format", "json"])

        # M4: report.list start == end clamps start < end
        args_eq, _ = dws_bridge.build_command_invocation(
            "report.list", {"start": "2026-12-29T10:00:00+08:00", "end": "2026-12-29T10:00:00+08:00"}
        )
        self.assertLess(
            datetime.fromisoformat(args_eq[args_eq.index("--start") + 1]),
            datetime.fromisoformat(args_eq[args_eq.index("--end") + 1]),
        )

        target = (datetime.now(SHANGHAI_TZ).date() + timedelta(days=3)).strftime("%Y-%m-%d")
        args_cal, _ = dws_bridge.build_command_invocation("calendar.free_slots", {"date": target})
        self.assertEqual(args_cal[args_cal.index("--in-days") + 1], "3")

        past = (datetime.now(SHANGHAI_TZ).date() - timedelta(days=5)).strftime("%Y-%m-%d")
        args_past, _ = dws_bridge.build_command_invocation("calendar.free_slots", {"date": past})
        self.assertEqual(args_past[args_past.index("--in-days") + 1], "0")

    def test_trace_dingtalk_daily_aggregates_filters_and_redacts_pii(self):
        self.assertIn("trace.dingtalk_daily", dws_bridge.ALLOWLISTED_COMMANDS)
        # Verify backend dws_bridge READONLY_COMMANDS also includes it
        backend_dws_path = BACKEND_DIR / "ai_assistant/dws_bridge.py"
        self.assertIn('"trace.dingtalk_daily"', backend_dws_path.read_text(encoding="utf-8"))

        target_ts_ms = int(datetime(2026, 12, 29, 10, 30, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000)
        old_ts_ms = int(datetime(2026, 12, 20, 10, 0, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000)
        long_text = "工作进展" * 100

        def fake_run(cli_args, **_kwargs):
            cmd2 = tuple(cli_args[:2])
            if cli_args[:3] == ["contact", "user", "get-self"]:
                return 0, {
                    "data": {
                        "userId": "secret-uid-001",
                        "mobile": "13800138000",
                        "email": "boss@example.invalid",
                        "name": "张三",
                    }
                }, ""
            if cmd2 == ("chat", "+search-msg") and "--senders" in cli_args:
                return 0, {
                    "messages": [
                        {"groupName": "志高项目组", "senderName": "张三", "text": long_text, "createAt": target_ts_ms},
                        {"groupName": "志高项目报数群", "senderName": "张三", "text": "应被过滤", "createAt": target_ts_ms},
                        {"groupName": "志高项目组", "senderName": "志高助手", "text": "机器人播报", "createAt": target_ts_ms},
                    ]
                }, ""
            if cmd2 == ("chat", "+search-msg") and "--message-type" in cli_args:
                return 0, {
                    "messages": [
                        {"groupName": "志高项目组", "senderName": "李四", "fileName": "/tmp/报价单.xlsx", "createAt": target_ts_ms},
                        {"groupName": "志高项目报数群", "senderName": "李四", "fileName": "忽略.xlsx", "createAt": target_ts_ms},
                    ]
                }, ""
            if cmd2 == ("chat", "+recent-conversations"):
                # Even if recent-conversations only has noisy excluded group, projectGroups are still queried directly!
                return 0, {
                    "conversations": [
                        {"title": "志高项目报数群", "type": "group", "lastMessageTime": target_ts_ms},
                    ]
                }, ""
            if cmd2 == ("chat", "+chat-messages"):
                return 0, {
                    "messages": [
                        {"senderName": "王五", "text": long_text, "createAt": target_ts_ms},
                        {"senderName": "普通名", "isRobot": True, "text": "元数据机器人过滤", "createAt": target_ts_ms},
                        {"senderName": "王五", "text": "旧窗口消息应剔除", "createAt": old_ts_ms},
                        {"senderName": "志高助手机器人", "text": "过滤我", "createAt": target_ts_ms},
                    ]
                }, ""
            if cmd2 == ("drive", "+recent"):
                op = cli_args[cli_args.index("--operate-type") + 1]
                if op == "1":
                    return 0, {"items": [
                        {"nodeId": "n1", "name": "当日编辑.xlsx", "modifyTime": target_ts_ms},
                        {"nodeId": "n_old", "name": "旧文件.xlsx", "modifyTime": old_ts_ms},
                    ]}, ""
                return 0, {"items": [{"nodeId": "n2", "name": "当日查阅.docx", "accessTime": target_ts_ms}]}, ""
            if cmd2 == ("oa", "+list-submitted"):
                return 0, {"items": [{
                    "instanceId": "oa-1",
                    "title": "采购审批 联系13912345678",
                    "originatorName": "张三",
                    "unionId": "leak-union-999",
                    "formValues": {"bankCard": "6222000011112222"},
                }]}, ""
            if cmd2 == ("oa", "+list-executed"):
                self.assertIn("--finish-time-from", cli_args)
                return 0, {"items": [{"instanceId": "oa-2", "title": "报销审批", "email": "leak@corp.test"}]}, ""
            if cmd2 == ("calendar", "+agenda"):
                raise subprocess.TimeoutExpired(cli_args, 5)
            if cmd2 == ("todo", "+get-my-tasks"):
                return 0, {"tasks": [{"taskId": "t-1", "subject": "复核定价", "creatorEmail": "todo@corp.test"}]}, ""
            if cmd2 == ("report", "+outbox-list"):
                self.assertEqual(cli_args[cli_args.index("--size") + 1], "10")
                return 0, {"reports": [{"reportId": "r-1", "templateName": "日报", "summary": "前日日志"}]}, ""
            return 1, None, "unknown"

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run):
            status, body = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 10, "projectGroups": ["志高项目组"]},
            )
        self.assertEqual(status, 200)
        res = body["result"]
        serialized = json.dumps(body, ensure_ascii=False)
        # Never leak raw contact PII, mobile, email, unionId, or raw OA form values
        self.assertTrue(res["selfResolved"])
        self.assertNotIn("secret-uid-001", serialized)
        self.assertNotIn("13800138000", serialized)
        self.assertNotIn("13912345678", serialized)
        self.assertNotIn("boss@example.invalid", serialized)
        self.assertNotIn("leak-union-999", serialized)
        self.assertNotIn("6222000011112222", serialized)
        self.assertNotIn("leak@corp.test", serialized)
        self.assertNotIn("todo@corp.test", serialized)
        # Exclude group & bot/isRobot/window filtering + 240-char truncation
        self.assertEqual(len(res["sentMessages"]), 1)
        self.assertLessEqual(len(res["sentMessages"][0]["text"]), 240)
        self.assertEqual(len(res["chatFiles"]), 1)
        self.assertEqual(res["chatFiles"][0]["fileName"], "报价单.xlsx")
        self.assertEqual(len(res["conversations"]), 0)
        # Direct project group query succeeded even though conversations was empty
        self.assertEqual(len(res["projectGroupMessages"]), 1)
        self.assertEqual(len(res["projectGroupMessages"][0]["messages"]), 1)
        self.assertLessEqual(len(res["projectGroupMessages"][0]["messages"][0]["text"]), 240)
        # Drive window filter
        self.assertEqual([x["name"] for x in res["driveRecent"]["edited"]], ["当日编辑.xlsx"])
        self.assertEqual([x["name"] for x in res["driveRecent"]["viewed"]], ["当日查阅.docx"])
        # Independent concurrent sections: calendar timeout did NOT affect oaExecuted/todos/recentReports
        self.assertEqual(res["sectionStatus"]["calendar"], "timeout")
        self.assertEqual(res["sectionStatus"]["oaSubmitted"], "ok")
        self.assertEqual(res["sectionStatus"]["oaExecuted"], "ok")
        self.assertEqual(res["sectionStatus"]["todos"], "ok")
        self.assertEqual(res["sectionStatus"]["recentReports"], "ok")
        self.assertTrue(any("calendar" in w for w in res["warnings"]))
        self.assertEqual(len(res["oa"]["executed"]), 1)
        self.assertEqual(len(res["recentReports"]), 1)

        # Span > 7 days rejected
        bad_st, _ = dws_bridge.execute_command(
            "trace.dingtalk_daily",
            {"startDate": "2026-12-01", "endDate": "2026-12-10"},
        )
        self.assertEqual(bad_st, 422)

    def test_trace_dingtalk_daily_real_dws_shapes_retry_and_cid_enrichment(self):
        drive_attempts = {"op1": 0}

        def fake_run(cli_args, **_kwargs):
            cmd2 = tuple(cli_args[:2])
            if cli_args[:3] == ["contact", "user", "get-self"]:
                return 0, {
                    "result": [
                        {
                            "isAdmin": True,
                            "orgEmployeeModel": {
                                "userId": "17067581360097279",
                                "orgUserName": "测试管理员",
                            },
                        }
                    ],
                    "success": True,
                }, ""
            if cmd2 == ("chat", "+search-msg") and "--senders" in cli_args:
                self.assertEqual(cli_args[cli_args.index("--senders") + 1], "17067581360097279")
                return 0, {
                    "messages": [
                        {"conversationId": "cid-work", "sender": "测试管理员", "text": "推进定价", "createTime": "2026-12-29 18:00:00"},
                        {"conversationId": "cid-noisy", "sender": "测试管理员", "text": "报数群应剔除", "createTime": "2026-12-29 18:05:00"},
                    ]
                }, ""
            if cmd2 == ("chat", "+search-msg") and "--message-type" in cli_args:
                return 0, {
                    "messages": [
                        {"conversationId": "cid-work", "sender": "同事甲", "fileName": "复盘.xlsx", "createTime": "2026-12-29 16:00:00"},
                    ]
                }, ""
            if cmd2 == ("chat", "+recent-conversations"):
                return 0, {
                    "data": {
                        "conversations": [
                            {"conversationId": "cid-work", "name": "亿用管理层沟通群", "type": "group", "latestMessageTime": "2026-12-29T22:29:49+08:00"},
                            {"conversationId": "cid-noisy", "name": "志高项目报数群", "type": "group", "latestMessageTime": "2026-12-29T21:00:00+08:00"},
                        ]
                    }
                }, ""
            if cmd2 == ("chat", "+chat-messages"):
                return 0, {"messages": []}, ""
            if cmd2 == ("drive", "+recent"):
                op = cli_args[cli_args.index("--operate-type") + 1]
                if op == "1":
                    drive_attempts["op1"] += 1
                    if drive_attempts["op1"] == 1:
                        return 1, None, '{"ok":false,"error":{"subtype":"drive_pagination_page_read_failed","retryable":true,"message":"Internal server error"}}'
                    return 0, {
                        "data": {
                            "items": [
                                {"nodeId": "n-edit", "name": "2026年活动&日常价格表", "accessTime": "2026-12-29T16:29:48+08:00"},
                            ]
                        }
                    }, ""
                return 0, {"data": {"items": [{"nodeId": "n-view", "name": "8系列销售表", "accessTime": "2026-12-29T17:36:41+08:00"}]}}, ""
            if cmd2 == ("oa", "+list-submitted"):
                self.assertEqual(cli_args[cli_args.index("--page") + 1], "1")
                self.assertEqual(cli_args[cli_args.index("--limit") + 1], "20")
                return 0, {"data": {"instances": [{"processInstanceId": "sub-1", "title": "采购备货申请"}]}}, ""
            if cmd2 == ("oa", "+list-executed"):
                self.assertEqual(cli_args[cli_args.index("--page") + 1], "1")
                self.assertEqual(cli_args[cli_args.index("--limit") + 1], "20")
                return 0, {"data": {"instances": [{"processInstanceId": "exe-1", "title": "报销审批"}]}}, ""
            if cmd2 == ("calendar", "+agenda"):
                return 0, {"events": []}, ""
            if cmd2 == ("todo", "+get-my-tasks"):
                return 0, {"tasks": []}, ""
            if cmd2 == ("report", "+outbox-list"):
                return 0, {"reports": []}, ""
            return 1, None, "unknown"

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run):
            status, body = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 15, "projectGroups": ["志高项目组"]},
            )
        self.assertEqual(status, 200)
        res = body["result"]
        self.assertTrue(res["selfResolved"])
        self.assertEqual(drive_attempts["op1"], 2)
        self.assertEqual(res["sectionStatus"]["driveRecent"], "ok")
        self.assertEqual(res["sectionStatus"]["oaSubmitted"], "ok")
        self.assertEqual(res["sectionStatus"]["oaExecuted"], "ok")
        self.assertEqual([x["name"] for x in res["driveRecent"]["edited"]], ["2026年活动&日常价格表"])
        self.assertEqual([x["name"] for x in res["driveRecent"]["viewed"]], ["8系列销售表"])
        self.assertEqual(len(res["sentMessages"]), 1)
        self.assertEqual(res["sentMessages"][0]["groupName"], "亿用管理层沟通群")
        self.assertNotIn("_cid", res["sentMessages"][0])
        self.assertEqual(res["chatFiles"][0]["groupName"], "亿用管理层沟通群")
        self.assertNotIn("_cid", res["chatFiles"][0])
        self.assertEqual(res["conversations"][0]["lastActiveAt"], "2026-12-29T22:29:49+08:00")

    def test_trace_dingtalk_daily_ra1_open_id_11_groups_stock_plan_direct_and_drive_pacing(self):
        # Verify exact 11 default project groups
        self.assertEqual(
            dws_bridge._DEFAULT_TRACE_PROJECT_GROUPS,
            (
                "运营部",
                "志高项目组",
                "志高项目价格问题处理群",
                "天猫志高品牌组",
                "【天猫渠道】-店长客服日常沟通群",
                "京东志高品牌组",
                "【京东-抖音渠道】-店长客服日常售前售后沟通群",
                "京东仓入仓/差异对接群",
                "拼多多志高品牌组",
                "【拼多多渠道】-店长客服沟通群",
                "京东/拼多多安德安装对接",
            ),
        )

        target_ts_ms = int(datetime(2026, 12, 29, 14, 0, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000)
        old_ts_ms = int(datetime(2026, 12, 28, 23, 59, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000)
        self_uid = "17067581360097279"
        self_oid = "De8oLC5LEiPtGiPIiPL2Damt0EEfPRd0kC5L"
        other_oid = "OtherPersonOpenId999999999999"
        queried_groups: list[str] = []
        sent_senders_arg: list[str] = []
        sleep_calls: list[float] = []

        def fake_run(cli_args, **_kwargs):
            cmd2 = tuple(cli_args[:2])
            if cli_args[:3] == ["contact", "user", "get-self"]:
                return 0, {
                    "result": [{
                        "isAdmin": True,
                        "orgEmployeeModel": {
                            "userId": self_uid,
                            "openDingTalkId": self_oid,
                            "orgUserName": "邓伟章",
                            "mobile": "13800138888",
                            "email": "dwz@example.invalid",
                        },
                    }]
                }, ""
            if cmd2 == ("chat", "+search-msg") and "--senders" in cli_args:
                sent_senders_arg.append(cli_args[cli_args.index("--senders") + 1])
                return 0, {
                    "messages": [
                        {"conversationId": "cid-g1", "groupName": "运营部", "senderId": self_oid, "senderName": "邓伟章", "text": "本人真实发言", "createTime": target_ts_ms},
                        {"conversationId": "cid-g1", "groupName": "运营部", "senderId": other_oid, "senderName": "他人甲", "text": "混入的他人发言必须剔除", "createTime": target_ts_ms},
                        {"conversationId": "cid-g1", "groupName": "运营部", "senderName": "邓伟章", "text": "无senderId兼容放行", "createTime": target_ts_ms},
                        {"conversationId": "cid-dm-self", "senderId": self_oid, "senderName": "邓伟章", "msgType": "text", "text": "自传私密备忘绝对不能从sentMessages泄露", "createTime": target_ts_ms + 2000},
                    ]
                }, ""
            if cmd2 == ("chat", "+search-msg") and "--message-type" in cli_args:
                return 0, {"messages": []}, ""
            if cmd2 == ("chat", "+recent-conversations"):
                return 0, {
                    "conversations": [
                        {"conversationId": "cid-dm-peer1", "title": "李经理", "type": "direct", "latestMessageTime": target_ts_ms},
                        {"conversationId": "cid-dm-peer2", "title": "王运营", "type": "direct", "latestMessageTime": target_ts_ms},
                        {"conversationId": "cid-dm-self", "title": "邓伟章", "type": "direct", "latestMessageTime": target_ts_ms},
                        {"conversationId": "cid-dm-bot1", "title": "志高助手", "type": "direct", "latestMessageTime": target_ts_ms},
                        {"conversationId": "cid-dm-bot2", "title": "钉钉管理助手", "type": "direct", "latestMessageTime": target_ts_ms},
                        {"conversationId": "cid-dm-bot3", "title": "审批通知小秘书", "type": "direct", "latestMessageTime": target_ts_ms},
                        {"conversationId": "cid-dm-bot4", "title": "告警机器人", "type": "direct", "latestMessageTime": target_ts_ms},
                    ]
                }, ""
            if cmd2 == ("chat", "+chat-messages"):
                grp = cli_args[cli_args.index("--group") + 1]
                queried_groups.append(grp)
                if grp == "志高/特睿思备货计划群":
                    return 0, {
                        "messages": [
                            {
                                "senderName": "志高助手",
                                "isRobot": True,
                                "text": "【备货计划】SKU-001 净水器 数量500台 供应商A 跟进人李四 联系13900001111 " + "详" * 380,
                                "createTime": target_ts_ms,
                            },
                            {
                                "senderName": "特能干",
                                "isBot": True,
                                "text": "【补货提醒】SKU-002 即热饮水机 200台",
                                "createTime": target_ts_ms,
                            },
                            {
                                "senderName": "志高助手",
                                "text": "前一天过期备货单",
                                "createTime": old_ts_ms,
                            },
                        ]
                    }, ""
                if grp == "cid-dm-peer1":
                    return 0, {
                        "messages": [
                            {"senderId": other_oid, "senderName": "李经理", "text": "请确认明天活动价 13811112222", "createTime": target_ts_ms},
                            {"senderId": other_oid, "senderName": "李经理", "text": "请确认明天活动价 13811112222", "createTime": target_ts_ms},
                            {"senderId": self_oid, "senderName": "邓伟章", "text": "已核对，按199元执行", "createTime": target_ts_ms + 1000},
                        ]
                    }, ""
                if grp == "cid-dm-peer2":
                    return 0, {
                        "messages": [
                            {"senderId": other_oid, "senderName": "王运营", "text": "京东主图已更新请看", "createTime": target_ts_ms},
                        ]
                    }, ""
                if grp == "cid-dm-self":
                    return 0, {
                        "messages": [
                            {"senderId": self_oid, "senderName": "邓伟章", "msgType": "file", "fileName": "临时报表.xlsx", "createTime": target_ts_ms},
                            {"senderId": self_oid, "senderName": "邓伟章", "msgType": "text", "text": "超长自传备忘正文" * 30, "createTime": target_ts_ms + 1000},
                        ]
                    }, ""
                if grp == "运营部":
                    return 0, {
                        "messages": [
                            {"senderName": "张主管", "text": "@邓伟章 请确认下周促销方案", "createTime": target_ts_ms},
                            {"senderName": "李同事", "text": "普通群消息未点名", "createTime": target_ts_ms + 1000},
                        ]
                    }, ""
                return 0, {"messages": []}, ""
            if cmd2 == ("drive", "+recent"):
                return 0, {"items": []}, ""
            if cmd2 in (("oa", "+list-submitted"), ("oa", "+list-executed")):
                return 0, {"items": []}, ""
            if cmd2 == ("calendar", "+agenda"):
                return 0, {"events": []}, ""
            if cmd2 == ("todo", "+get-my-tasks"):
                return 0, {"tasks": []}, ""
            if cmd2 == ("report", "+outbox-list"):
                return 0, {"reports": []}, ""
            return 1, None, "unknown"

        # 1) Scheduled mode (budgetSeconds=30 > 22): pulls all 11 default project groups + stock plan + direct chats
        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run), \
                patch.object(dws_bridge.time, "sleep", side_effect=lambda s: sleep_calls.append(s)):
            status, body = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 30},
            )
        self.assertEqual(status, 200)
        res = body["result"]
        serialized = json.dumps(body, ensure_ascii=False)

        # Prefer openDingTalkId in --senders and filter out other senderId; M5 redacts self-transfer text in sentMessages
        self.assertEqual(sent_senders_arg, [self_oid])
        self.assertEqual([m["text"] for m in res["sentMessages"]], ["本人真实发言", "无senderId兼容放行", "[本人自传消息]"])
        self.assertNotIn("自传私密备忘绝对不能从sentMessages泄露", serialized)

        # All 11 default project groups queried in scheduled mode; mentionsMe marked accurately
        self.assertEqual(len(res["projectGroupMessages"]), 11)
        self.assertEqual([g["groupName"] for g in res["projectGroupMessages"]], list(dws_bridge._DEFAULT_TRACE_PROJECT_GROUPS))
        ops_msgs = res["projectGroupMessages"][0]["messages"]
        self.assertEqual(len(ops_msgs), 2)
        self.assertTrue(ops_msgs[0]["mentionsMe"])
        self.assertFalse(ops_msgs[1]["mentionsMe"])

        # Stock plan group retains bot messages (志高助手 & 特能干), respects time window, allows up to 400 chars, scrubs PII
        self.assertEqual(res["sectionStatus"]["stockPlanMessages"], "ok")
        self.assertEqual(len(res["stockPlanMessages"]), 2)
        self.assertEqual([m["senderName"] for m in res["stockPlanMessages"]], ["志高助手", "特能干"])
        self.assertGreater(len(res["stockPlanMessages"][0]["text"]), 240)
        self.assertLessEqual(len(res["stockPlanMessages"][0]["text"]), 400)
        self.assertNotIn("13900001111", serialized)

        # Direct messages: bot chats excluded, peers bidirectional + repliedByMe + dedup, self-transfer compact
        self.assertEqual(res["sectionStatus"]["directMessages"], "ok")
        dm_by_peer = {d["peerName"]: d for d in res["directMessages"]}
        self.assertEqual(set(dm_by_peer.keys()), {"李经理", "王运营", "邓伟章"})
        self.assertNotIn("cid-dm-bot1", queried_groups)
        self.assertNotIn("cid-dm-bot2", queried_groups)
        self.assertNotIn("cid-dm-bot3", queried_groups)
        self.assertNotIn("cid-dm-bot4", queried_groups)

        dm_li = dm_by_peer["李经理"]
        self.assertFalse(dm_li["isSelfTransfer"])
        self.assertTrue(dm_li["repliedByMe"])
        self.assertEqual(dm_li["receivedCount"], 1)  # duplicate message deduplicated
        self.assertEqual(dm_li["sentCount"], 1)
        self.assertEqual([m["direction"] for m in dm_li["messages"]], ["received", "sent"])
        self.assertNotIn("13811112222", serialized)

        dm_wang = dm_by_peer["王运营"]
        self.assertFalse(dm_wang["isSelfTransfer"])
        self.assertFalse(dm_wang["repliedByMe"])
        self.assertEqual(dm_wang["receivedCount"], 1)
        self.assertEqual(dm_wang["sentCount"], 0)

        dm_self = dm_by_peer["邓伟章"]
        self.assertTrue(dm_self["isSelfTransfer"])
        self.assertEqual(dm_self["messages"][0]["text"], "临时报表.xlsx")
        self.assertEqual(dm_self["messages"][1]["text"], "[本人自传消息]")
        self.assertNotIn("超长自传备忘正文", serialized)

        # Drive 1-QPS spacing applied (0.6s sleep between op=1 and op=0)
        self.assertIn(0.6, sleep_calls)

        # Strictly never leak openDingTalkId, userId, cid, mobile, or email
        for secret_val in (self_oid, self_uid, other_oid, "cid-dm-peer1", "cid-dm-self", "cid-g1", "13800138888", "dwz@example.invalid"):
            self.assertNotIn(secret_val, serialized)

        # 2) Interactive mode (budgetSeconds=18 >= 16): scans all 11 default project groups with status ok
        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run), \
                patch.object(dws_bridge.time, "sleep"):
            st_inter, body_inter = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 18},
            )
        self.assertEqual(st_inter, 200)
        self.assertEqual(body_inter["result"]["sectionStatus"]["projectGroupMessages"], "ok")
        self.assertEqual(
            [g["groupName"] for g in body_inter["result"]["projectGroupMessages"]],
            list(dws_bridge._DEFAULT_TRACE_PROJECT_GROUPS),
        )

        # 3) Tight budget (budgetSeconds=12 < 16): truncates to 4 groups AND marks degraded + warning (never silent ok)
        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run), \
                patch.object(dws_bridge.time, "sleep"):
            st_tight, body_tight = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 12},
            )
        self.assertEqual(st_tight, 200)
        self.assertEqual(
            [g["groupName"] for g in body_tight["result"]["projectGroupMessages"]],
            list(dws_bridge._DEFAULT_TRACE_PROJECT_GROUPS[:4]),
        )
        self.assertEqual(body_tight["result"]["sectionStatus"]["projectGroupMessages"], "degraded")
        self.assertTrue(any("truncated_groups(4/11)" in w for w in body_tight["result"]["warnings"]))

        # 4) L1: when get-self only provides userId (no openId), other senderId is still filtered out
        def fake_run_uid_only(cli_args, **_kwargs):
            if cli_args[:3] == ["contact", "user", "get-self"]:
                return 0, {"result": [{"orgEmployeeModel": {"userId": self_uid, "orgUserName": "邓伟章"}}]}, ""
            if cli_args[:2] == ["chat", "+search-msg"] and "--senders" in cli_args:
                return 0, {
                    "messages": [
                        {"groupName": "运营部", "senderId": self_uid, "senderName": "邓伟章", "text": "自己发", "createTime": target_ts_ms},
                        {"groupName": "运营部", "senderId": "someone-else", "senderName": "别人", "text": "别人发应剔除", "createTime": target_ts_ms},
                    ]
                }, ""
            return fake_run(cli_args)

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run_uid_only), \
                patch.object(dws_bridge.time, "sleep"):
            st_uid, body_uid = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 18, "projectGroups": ["运营部"]},
            )
        self.assertEqual(st_uid, 200)
        self.assertEqual([m["text"] for m in body_uid["result"]["sentMessages"]], ["自己发"])

        # 5) Carbon Medium-3: directMessages truncated by max_peers (> 8 when budget <= 22) marks degraded + warning
        def fake_run_many_peers(cli_args, **_kwargs):
            if cli_args[:2] == ["chat", "+recent-conversations"]:
                return 0, {
                    "conversations": [
                        {"conversationId": f"cid-p-{i}", "title": f"同事{i}", "type": "direct", "latestMessageTime": target_ts_ms}
                        for i in range(10)
                    ]
                }, ""
            if cli_args[:2] == ["chat", "+chat-messages"]:
                return 0, {"messages": []}, ""
            return fake_run(cli_args)

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run_many_peers), \
                patch.object(dws_bridge.time, "sleep"):
            st_mp, body_mp = dws_bridge.execute_command(
                "trace.dingtalk_daily",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 18, "projectGroups": ["运营部"]},
            )
        self.assertEqual(st_mp, 200)
        self.assertEqual(len(body_mp["result"]["directMessages"]), 8)
        self.assertEqual(body_mp["result"]["sectionStatus"]["directMessages"], "degraded")
        self.assertTrue(any("truncated_peers(8/10)" in w for w in body_mp["result"]["warnings"]))

    def test_trace_dingtalk_mentions_filtering_fail_closed_and_redaction(self):
        self.assertIn("trace.dingtalk_mentions", dws_bridge.ALLOWLISTED_COMMANDS)
        self.assertNotIn("trace.dingtalk_mentions", dws_bridge.WRITE_COMMANDS)

        in_win_ms = int(datetime(2026, 12, 29, 15, 0, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000)
        out_win_ms = int(datetime(2026, 12, 28, 20, 0, 0, tzinfo=SHANGHAI_TZ).timestamp() * 1000)
        captured_args: list[list[str]] = []

        # 1) Normal case: keeps group mentions (singleChat=False), drops singleChat=True & out-of-window, scrubs PII, enriches groupName
        def fake_run_ok(cli_args, **_kwargs):
            captured_args.append(list(cli_args))
            if cli_args[:3] == ["chat", "message", "list-mentions"]:
                return 0, {
                    "result": {
                        "hasMore": False,
                        "conversationMessagesList": [
                            {
                                "openConversationId": "cid-single-1",
                                "conversationTitle": "私聊李四",
                                "singleChat": True,
                                "messages": [
                                    {"openMessageId": "m-single", "senderName": "李四", "createTime": in_win_ms, "text": "@邓伟章 单聊应丢弃"},
                                ],
                            },
                            {
                                "openConversationId": "cid-grp-named",
                                "conversationTitle": "志高项目组",
                                "singleChat": False,
                                "messages": [
                                    {
                                        "openMessageId": "m-grp-1",
                                        "senderId": "leak-sender-id-1",
                                        "userId": "leak-user-id-1",
                                        "senderName": "张三",
                                        "createTime": in_win_ms,
                                        "content": '{"content":"@邓伟章 请核对价格 联系13812345678 test@corp.invalid token=SecretToken99999"}',
                                    },
                                    {
                                        "openMessageId": "m-grp-old",
                                        "senderName": "张三",
                                        "createTime": out_win_ms,
                                        "text": "@邓伟章 窗口外应剔除",
                                    },
                                ],
                            },
                            {
                                "openConversationId": "cid-grp-unnamed",
                                "singleChat": False,
                                "messages": [
                                    {
                                        "openMessageId": "m-grp-2",
                                        "senderName": "王五",
                                        "createTime": in_win_ms + 5000,
                                        "text": "@邓伟章 " + "长文本" * 200,
                                    },
                                ],
                            },
                        ],
                    }
                }, ""
            if cli_args[:2] == ["chat", "+recent-conversations"]:
                return 0, {
                    "conversations": [
                        {"conversationId": "cid-grp-unnamed", "title": "京东志高品牌组", "type": "group"},
                    ]
                }, ""
            return 1, None, "unexpected"

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run_ok):
            st, body = dws_bridge.execute_command(
                "trace.dingtalk_mentions",
                {"startDate": "2026-12-29", "endDate": "2026-12-29", "budgetSeconds": 35},
            )
        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["command"], "trace.dingtalk_mentions")
        res = body["result"]
        self.assertTrue(res["complete"])
        self.assertEqual(res["skippedSingleChat"], 1)
        self.assertEqual(res["skippedOutOfWindow"], 1)
        self.assertEqual(len(res["mentions"]), 2)
        self.assertEqual(res["mentions"][0]["openMessageId"], "m-grp-1")
        self.assertEqual(res["mentions"][0]["groupName"], "志高项目组")
        self.assertEqual(res["mentions"][1]["openMessageId"], "m-grp-2")
        self.assertEqual(res["mentions"][1]["groupName"], "京东志高品牌组")
        self.assertLessEqual(len(res["mentions"][1]["text"]), 500)
        # Verify CLI invocation includes --page-all --page-limit 20 --page-delay 150
        self.assertIn("--page-all", captured_args[0])
        self.assertEqual(captured_args[0][captured_args[0].index("--page-limit") + 1], "20")
        self.assertEqual(captured_args[0][captured_args[0].index("--page-delay") + 1], "150")
        # Verify PII and internal IDs are scrubbed / omitted
        serialized = json.dumps(body, ensure_ascii=False)
        for leak in ("13812345678", "test@corp.invalid", "SecretToken99999", "leak-sender-id-1", "leak-user-id-1", "cid-grp-named", "cid-grp-unnamed"):
            self.assertNotIn(leak, serialized)

        # 2) Missing openMessageId MUST fail-closed (complete=False, explicit error, mentions=[])
        def fake_run_missing_id(cli_args, **_kwargs):
            return 0, {
                "result": {
                    "conversationMessagesList": [
                        {
                            "conversationTitle": "运营部",
                            "singleChat": False,
                            "messages": [
                                {"openMessageId": "m-ok", "senderName": "张三", "createTime": in_win_ms, "text": "@邓伟章 ok"},
                                {"senderName": "李四", "createTime": in_win_ms, "text": "@邓伟章 缺少openMessageId"},
                            ],
                        }
                    ]
                }
            }, ""

        with patch.object(dws_bridge, "_run_dws", side_effect=fake_run_missing_id):
            st_fail, body_fail = dws_bridge.execute_command(
                "trace.dingtalk_mentions",
                {"startDate": "2026-12-29", "endDate": "2026-12-29"},
            )
        self.assertEqual(st_fail, 200)
        res_fail = body_fail["result"]
        self.assertFalse(res_fail["complete"])
        self.assertTrue(res_fail.get("error"))
        self.assertIn("openMessageId", res_fail["error"])
        self.assertEqual(res_fail["mentions"], [])
        self.assertIn("missing_open_message_id", res_fail["warnings"])

        # 3) L2: payload success=False and top-level paging truncation / hasMore / sourceExhausted=False fail closed
        for bad_payload in (
            {"success": False, "result": {"conversationMessagesList": []}},
            {"success": True, "paging": {"truncated": True}, "result": {"conversationMessagesList": []}},
            {"success": True, "paging": {"hasMore": True}, "result": {"conversationMessagesList": []}},
            {"success": True, "paging": {"sourceExhausted": False}, "result": {"conversationMessagesList": []}},
        ):
            with patch.object(dws_bridge, "_run_dws", return_value=(0, bad_payload, "")):
                st_inc, body_inc = dws_bridge.execute_command(
                    "trace.dingtalk_mentions",
                    {"startDate": "2026-12-29", "endDate": "2026-12-29"},
                )
            self.assertEqual(st_inc, 200)
            self.assertFalse(body_inc["result"]["complete"], f"failed for payload={bad_payload}")
            self.assertIn("mentions_pagination_incomplete", body_inc["result"]["warnings"])

        # 4) Date span > 7 days rejected with 422
        st_bad, _ = dws_bridge.execute_command(
            "trace.dingtalk_mentions",
            {"startDate": "2026-12-01", "endDate": "2026-12-10"},
        )
        self.assertEqual(st_bad, 422)


class WorkTraceLocalBridgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        for d in ("Documents", "Downloads", "Desktop", "运营管理系统业务数据"):
            (self.home / d).mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def test_secret_file_security_checks(self):
        sec_file = self.root / "wt.secret"
        sec_file.write_text("a" * 32 + "\n", encoding="utf-8")
        os.chmod(sec_file, 0o600)
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(sec_file), "TERUISI_WORK_TRACE_BRIDGE_SECRET": ""}, clear=False):
            self.assertEqual(wt_bridge._load_secret(), "a" * 32)

        # Loose permissions (0644) must be rejected
        os.chmod(sec_file, 0o644)
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(sec_file), "TERUISI_WORK_TRACE_BRIDGE_SECRET": ""}, clear=False):
            self.assertEqual(wt_bridge._load_secret(), "")

        # Symlink must be rejected
        os.chmod(sec_file, 0o600)
        link = self.root / "wt.link"
        link.symlink_to(sec_file)
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(link), "TERUISI_WORK_TRACE_BRIDGE_SECRET": ""}, clear=False):
            self.assertEqual(wt_bridge._load_secret(), "")

        # Fallback to env var works
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(link), "TERUISI_WORK_TRACE_BRIDGE_SECRET": "b" * 24}, clear=False):
            self.assertEqual(wt_bridge._load_secret(), "b" * 24)

    def test_local_files_exclusions_symlinks_html_and_redaction(self):
        target_ts = datetime(2026, 12, 29, 14, 0, 0, tzinfo=SHANGHAI_TZ).timestamp()
        old_ts = datetime(2026, 12, 1, 10, 0, 0, tzinfo=SHANGHAI_TZ).timestamp()

        # Allowed files
        html_f = self.home / "Documents/2026复盘.html"
        html_f.write_text(
            "<html><head><title>运营复盘</title><style>body{color:red}</style>"
            "<script>const x='secret';</script></head>"
            "<body><h1>核心结论</h1><p>今日完成定价核对，Authorization: Bearer abcdefghijklmnop1234 "
            "api_key=sk-1234567890abcdef123456</p></body></html>",
            encoding="utf-8",
        )
        md_f = self.home / "Downloads/备货建议.md"
        md_f.write_text("# 备货建议\n\n库存周转 28 天，password=MySecretPassword999", encoding="utf-8")
        viewed_f = self.home / "Desktop/历史参考.txt"
        viewed_f.write_text("只读参考资料", encoding="utf-8")
        os.utime(html_f, (target_ts, target_ts))
        os.utime(md_f, (target_ts, target_ts))
        os.utime(viewed_f, (old_ts, old_ts))

        # Excluded files & dirs
        excluded_files = [
            self.home / "Documents/.git/config",
            self.home / "Documents/node_modules/pkg/index.js",
            self.home / "Documents/本机文件/运营系统迁移/app.py",
            self.home / "Documents/01-工作/每日工作痕迹台账/2026-12/2026-12-29_每日工作痕迹与日志草稿.md",
            self.home / "运营管理系统业务数据/daily-20261229T030000Z-abcdef012345/teruisi.dump",
            self.home / "运营管理系统业务数据/daily-20261229T030000Z-abcdef012345/backup-manifest.json",
            self.home / "运营管理系统业务数据/daily-manual-snapshot/notes.txt",
            self.home / "运营管理系统业务数据/.daily-temp.incomplete/x.txt",
            self.home / "Downloads/~$锁文件.xlsx",
            self.home / "Downloads/unfinished.crdownload",
            self.home / "Desktop/private.pem",
            self.home / "Desktop/id_rsa",
            self.home / "Desktop/id_ed25519.pub",
            self.home / "Desktop/passwords.kdbx",
            self.home / "Desktop/.env.local",
            self.home / "Desktop/work_trace.secret",
            self.home / "Desktop/local.sqlite",
            self.home / "Desktop/debug.log",
        ]
        for ef in excluded_files:
            ef.parent.mkdir(parents=True, exist_ok=True)
            ef.write_text("excluded", encoding="utf-8")
            os.utime(ef, (target_ts, target_ts))

        # H3: directory named with ".tmp" suffix is NOT mis-excluded by file globs
        dir_with_dot = self.home / "Documents/archive.tmp/keep_me.md"
        dir_with_dot.parent.mkdir(parents=True)
        dir_with_dot.write_text("保留目录内文件", encoding="utf-8")
        os.utime(dir_with_dot, (target_ts, target_ts))

        # Symlink escape outside whitelist
        outside = self.root / "outside_secret.txt"
        outside.write_text("escape!", encoding="utf-8")
        os.utime(outside, (target_ts, target_ts))
        (self.home / "Documents/escape_link.txt").symlink_to(outside)

        # H3: mdfind returns 600 excluded paths BEFORE the valid viewed_f -> filter-before-cap must keep viewed_f!
        noisy_excluded = [str(self.home / f"Desktop/.git/obj_{i}") for i in range(600)]

        def fake_mdfind(root_path, query, timeout):
            if "kMDItemLastUsedDate" in query and root_path.name == "Desktop":
                return noisy_excluded + [str(viewed_f)]
            return []

        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_HOME": str(self.home)}, clear=False), \
                patch.object(wt_bridge, "_check_spotlight_status", return_value=(True, None)), \
                patch.object(wt_bridge, "_run_mdfind", side_effect=fake_mdfind):
            status, res = wt_bridge.handle_collect({
                "startDate": "2026-12-29",
                "endDate": "2026-12-29",
                "includeDocSnippets": True,
                "budgetSeconds": 12,
            })

        self.assertEqual(status, 200)
        mod_names = {item["name"] for item in res["files"]["modifiedOrCreated"]}
        self.assertEqual(mod_names, {"2026复盘.html", "备货建议.md", "keep_me.md"})
        self.assertEqual([item["name"] for item in res["files"]["viewedOnly"]], ["历史参考.txt"])
        html_item = next(i for i in res["files"]["modifiedOrCreated"] if i["name"] == "2026复盘.html")
        self.assertIn("运营复盘", html_item["snippet"])
        self.assertIn("核心结论", html_item["snippet"])
        self.assertNotIn("const x='secret'", html_item["snippet"])
        self.assertNotIn("abcdefghijklmnop1234", html_item["snippet"])
        self.assertNotIn("sk-1234567890abcdef123456", html_item["snippet"])
        self.assertIn("[REDACTED", html_item["snippet"])

        md_item = next(i for i in res["files"]["modifiedOrCreated"] if i["name"] == "备货建议.md")
        self.assertIn("库存周转", md_item["snippet"])
        self.assertNotIn("MySecretPassword999", md_item["snippet"])

        # H4: hanging snippet parser subprocess is killed cleanly and marks snippetsTruncated=True
        with patch.object(wt_bridge, "_extract_snippet_isolated", return_value=(None, True)), \
                patch.dict(os.environ, {"TERUISI_WORK_TRACE_HOME": str(self.home), "TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT": "1"}, clear=False):
            st_to, res_to = wt_bridge.handle_collect({
                "startDate": "2026-12-29", "endDate": "2026-12-29", "includeDocSnippets": True, "budgetSeconds": 6,
            })
        self.assertEqual(st_to, 200)
        self.assertTrue(res_to["files"]["snippetsTruncated"])
        self.assertTrue(any("snippet_timeout" in w for w in res_to["warnings"]))
        # Chrome track still ran independently without being starved
        self.assertIn("status", res_to["chrome"])

    def test_chrome_wal_snapshot_filtering_sanitization_and_tcc_error(self):
        chrome_dir = self.home / "Library/Application Support/Google/Chrome"
        default_dir = chrome_dir / "Default"
        prof1_dir = chrome_dir / "Profile 1"
        default_dir.mkdir(parents=True)
        prof1_dir.mkdir(parents=True)

        (chrome_dir / "Local State").write_text(
            json.dumps({"profile": {"info_cache": {"Default": {"name": "工作主号"}, "Profile 1": {"name": "运营副号"}}}}),
            encoding="utf-8",
        )

        # Target window: 2026-12-25 (well in the past)
        start_dt = datetime(2026, 12, 25, 11, 0, 0, tzinfo=SHANGHAI_TZ)
        webkit_t1 = int((start_dt.timestamp() + wt_bridge.WEBKIT_EPOCH_OFFSET_SECONDS) * 1_000_000)
        webkit_t2 = webkit_t1 + 60_000_000

        def init_history_db(db_path: Path, wal_only_url: str, dl_file: str):
            conn = sqlite3.connect(str(db_path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.executescript(
                """
                CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT);
                CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER);
                CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, start_time INTEGER, end_time INTEGER, received_bytes INTEGER, total_bytes INTEGER, state INTEGER);
                CREATE TABLE downloads_url_chains (id INTEGER, chain_index INTEGER, url TEXT);
                """
            )
            conn.commit()
            # Keep a read lock open on a second connection so the following WAL writes stay in History-wal!
            reader = sqlite3.connect(str(db_path))
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM urls").fetchall()

            conn.execute("INSERT INTO urls VALUES (1, ?, ?)", (wal_only_url, "商品分析页"))
            conn.execute("INSERT INTO urls VALUES (2, ?, ?)", ("https://login.jd.com/auth?token=abc", "登录页"))
            conn.execute("INSERT INTO urls VALUES (3, ?, ?)", ("https://pay.alipay.com/order?id=1", "支付页"))
            conn.execute("INSERT INTO urls VALUES (4, ?, ?)", ("http://127.0.0.1:3000/sales?tab=1", "本机系统"))
            conn.execute("INSERT INTO urls VALUES (5, ?, ?)", ("https://item.jd.com/1001.html?skuId=1001&token=SECRET999#frag", "商品详情"))
            # Valid visit (transition=0 LINK)
            conn.execute("INSERT INTO visits VALUES (1, 1, ?, 15000000, 0)", (webkit_t1,))
            # Subframe (transition=3) must be filtered
            conn.execute("INSERT INTO visits VALUES (2, 1, ?, 5000000, 3)", (webkit_t2,))
            # Login & payment must be filtered
            conn.execute("INSERT INTO visits VALUES (3, 2, ?, 5000000, 0)", (webkit_t1,))
            conn.execute("INSERT INTO visits VALUES (4, 3, ?, 5000000, 0)", (webkit_t1,))
            # Localhost must be counted into localOpsSystemVisits
            conn.execute("INSERT INTO visits VALUES (5, 4, ?, 10000000, 0)", (webkit_t1,))
            # Two visits to same URL with token + fragment -> aggregated and sanitized
            conn.execute("INSERT INTO visits VALUES (6, 5, ?, 20000000, 0)", (webkit_t1,))
            conn.execute("INSERT INTO visits VALUES (7, 5, ?, 10000000, 1)", (webkit_t2,))
            # Downloads (completed + cancelled + interrupted)
            conn.execute(
                "INSERT INTO downloads VALUES (1, ?, ?, ?, ?, 1024, 1024, 1)",
                (str(self.home / "Downloads" / dl_file), "", webkit_t1, webkit_t2),
            )
            conn.execute(
                "INSERT INTO downloads VALUES (2, ?, ?, ?, ?, 512, 2048, 2)",
                (str(self.home / "Downloads/cancelled.csv"), "", webkit_t1, webkit_t2),
            )
            conn.execute(
                "INSERT INTO downloads VALUES (3, ?, ?, ?, ?, 256, 2048, 3)",
                (str(self.home / "Downloads/interrupted.pdf"), "", webkit_t1, webkit_t2),
            )
            conn.execute(
                "INSERT INTO downloads_url_chains VALUES (1, 0, 'https://jdsz.jd.com/export?secret=XYZ&file=1')",
            )
            conn.commit()
            return conn, reader

        c1, r1 = init_history_db(default_dir / "History", "https://jdsz.jd.com/board?q=净水器&access_token=HIDE", "报表1.xlsx")
        c2, r2 = init_history_db(prof1_dir / "History", "https://shop.jd.com/list?page=2&ticket=HIDE2", "报表2.xlsx")
        self.addCleanup(lambda: (r1.close(), c1.close(), r2.close(), c2.close()))

        # Confirm -wal exists so we truly test WAL reading
        self.assertTrue((default_dir / "History-wal").is_file())

        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_HOME": str(self.home), "TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT": "1"}, clear=False):
            status, res = wt_bridge.handle_collect({"startDate": "2026-12-25", "endDate": "2026-12-25"})

        self.assertEqual(status, 200)
        chrome = res["chrome"]
        self.assertEqual(chrome["status"], "ok")
        self.assertEqual(chrome["localOpsSystemVisits"], 2)
        self.assertEqual({p["name"] for p in chrome["profilesScanned"]}, {"工作主号", "运营副号"})

        urls = {v["url"]: v for v in chrome["visits"]}
        self.assertIn("https://item.jd.com/1001.html?skuId=1001", urls)
        # No fragment, no token, no login/alipay
        serialized = json.dumps(chrome, ensure_ascii=False)
        self.assertNotIn("SECRET999", serialized)
        self.assertNotIn("#frag", serialized)
        self.assertNotIn("login.jd.com", serialized)
        self.assertNotIn("alipay.com", serialized)
        self.assertNotIn("HIDE", serialized)
        # Downloads mapped properly
        self.assertEqual(len(chrome["downloads"]), 6)
        dl_states = {d["state"] for d in chrome["downloads"]}
        self.assertEqual(dl_states, {"completed", "cancelled", "interrupted"})
        dl_completed = next(d for d in chrome["downloads"] if d["state"] == "completed")
        self.assertEqual(dl_completed["sourceDomain"], "jdsz.jd.com")
        self.assertTrue(dl_completed["path"].startswith("~/Downloads/"))

        # Corrupted Local State falls back gracefully to directory names
        (chrome_dir / "Local State").write_text("{broken json", encoding="utf-8")
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_HOME": str(self.home), "TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT": "1"}, clear=False):
            st_fb, res_fb = wt_bridge.handle_collect({"startDate": "2026-12-25", "endDate": "2026-12-25"})
        self.assertEqual(st_fb, 200)
        self.assertEqual({p["name"] for p in res_fb["chrome"]["profilesScanned"]}, {"Default", "Profile 1"})
        self.assertTrue(any("local_state_parse_fallback" in w for w in res_fb["warnings"]))

        # PermissionError must return explicit tcc_permission_denied (never disguise as empty!)
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_HOME": str(self.home)}, clear=False), \
                patch.object(wt_bridge.os, "listdir", side_effect=PermissionError("Operation not permitted")):
            chrome_denied = wt_bridge._collect_chrome_traces(
                self.home, start_dt.timestamp() - 3600, start_dt.timestamp() + 3600,
                max_items=60, deadline=time.monotonic() + 5, add_warning=lambda _w: None,
            )
        self.assertEqual(chrome_denied["status"], "tcc_permission_denied")

        # H5: malformed URL port never raises ValueError; M2: JWT, encoded query, sensitive paths & downloads filtered
        self.assertEqual(wt_bridge._sanitize_browser_url("http://example.com:99999/page"), (None, "", False))
        self.assertEqual(wt_bridge._sanitize_browser_url("http://example.com:badport/page"), (None, "", False))
        self.assertEqual(wt_bridge._sanitize_browser_url("https://passport-cn.jd.com/foo"), (None, "passport-cn.jd.com", False))
        self.assertEqual(wt_bridge._sanitize_browser_url("https://shop.jd.com/oauth2/authorize?id=1"), (None, "shop.jd.com", False))
        self.assertEqual(wt_bridge._sanitize_browser_url("https://shop.jd.com/cashier/pay"), (None, "shop.jd.com", False))
        self.assertEqual(wt_bridge._sanitize_browser_url("http://0.0.0.0:3000/dashboard")[2], True)
        self.assertEqual(wt_bridge._sanitize_browser_url("http://dev.localhost:3000/dashboard")[2], True)
        jwt_val = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        san_jwt, _, _ = wt_bridge._sanitize_browser_url(f"https://docs.example.com/view?q={jwt_val}")
        self.assertIsNotNone(san_jwt)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", san_jwt)
        self.assertTrue(wt_bridge._is_sensitive_download_name("cert.pem"))
        self.assertTrue(wt_bridge._is_sensitive_download_name("vault.kdbx"))
        self.assertFalse(wt_bridge._is_sensitive_download_name("月报.xlsx"))

        # M2: Torn -shm recovery on temp snapshot only (never touching original)
        torn_dir = self.root / "torn_snap"
        torn_dir.mkdir()
        shutil.copy2(default_dir / "History", torn_dir / "History")
        shutil.copy2(default_dir / "History-wal", torn_dir / "History-wal")
        (torn_dir / "History-shm").write_bytes(b"\xff" * 64)
        conn_rec = wt_bridge._open_chrome_snapshot_ro(str(torn_dir / "History"), str(torn_dir))
        try:
            cnt = conn_rec.execute("SELECT count(*) FROM urls").fetchone()[0]
            self.assertGreaterEqual(cnt, 5)
        finally:
            conn_rec.close()

    def test_git_commits_and_archive_markdown_and_http_hmac(self):
        # Create temp git repo with a commit on 2026-12-26
        repo = self.root / "dev_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        (repo / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        env_git = {**os.environ, "GIT_AUTHOR_DATE": "2026-12-26T15:00:00+08:00", "GIT_COMMITTER_DATE": "2026-12-26T15:00:00+08:00"}
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat: daily trace test"], env=env_git, check=True)

        # Start real loopback HTTP server on ephemeral port 0
        secret = "s" * 32
        sec_file = self.root / "bridge.secret"
        sec_file.write_text(secret + "\n", encoding="utf-8")
        os.chmod(sec_file, 0o600)

        with patch.dict(
            os.environ,
            {
                "TERUISI_WORK_TRACE_HOME": str(self.home),
                "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(sec_file),
                "TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT": "1",
                "TERUISI_SOURCE_REPO": str(repo),
            },
            clear=False,
        ):
            server = wt_bridge.ThreadingHTTPServer(("127.0.0.1", 0), wt_bridge.WorkTraceBridgeHandler)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            self.addCleanup(lambda: (server.shutdown(), server.server_close()))

            # 1. GET /health unauthenticated
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertEqual(health["codeDigest"], wt_bridge.CODE_DIGEST)
            self.assertIn("tccStatus", health)
            self.assertTrue(health["tccStatus"]["documentsReadable"])

            # 2. Unauthenticated POST rejected (403)
            bad_req = Request(
                f"http://127.0.0.1:{port}/v1/collect",
                data=b'{"startDate":"2026-12-26"}',
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx_err:
                urlopen(bad_req, timeout=5)
            self.assertEqual(ctx_err.exception.code, 403)

            # 3. Signed POST /v1/collect returns git commits
            body = json.dumps({"startDate": "2026-12-26", "endDate": "2026-12-26"}).encode("utf-8")
            ts = str(int(time.time()))
            req = Request(
                f"http://127.0.0.1:{port}/v1/collect",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Teruisi-Timestamp": ts,
                    "X-Teruisi-Signature": _sign(secret, ts, body),
                },
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                collected = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(collected["ok"])
            self.assertEqual(collected["git"]["status"], "ok")
            self.assertEqual(collected["git"]["commits"][0]["subject"], "feat: daily trace test")

            # 4. Signed POST /v1/archive-markdown writes 0600 file atomically
            md_content = "# 2026-12-26 每日工作痕迹\n\n- 完成测试\n"
            arch_body = json.dumps({"businessDate": "2026-12-26", "markdown": md_content}).encode("utf-8")
            ts2 = str(int(time.time()))
            arch_req = Request(
                f"http://127.0.0.1:{port}/v1/archive-markdown",
                data=arch_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Teruisi-Timestamp": ts2,
                    "X-Teruisi-Signature": _sign(secret, ts2, arch_body),
                },
                method="POST",
            )
            with urlopen(arch_req, timeout=5) as resp:
                arch_res = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(arch_res["ok"])
            self.assertEqual(
                arch_res["relativePath"],
                "Documents/01-工作/每日工作痕迹台账/2026-12/2026-12-26_每日工作痕迹与日志草稿.md",
            )
            archived_file = self.home / arch_res["relativePath"]
            self.assertTrue(archived_file.is_file())
            self.assertEqual(stat.S_IMODE(archived_file.lstat().st_mode), 0o600)
            self.assertEqual(archived_file.read_text(encoding="utf-8"), md_content)
            self.assertEqual(arch_res["sha256"], hashlib.sha256(md_content.encode("utf-8")).hexdigest())

            # 5. Reject invalid date, out-of-range year, >512KB markdown, oversized /v1/collect, and dangling symlink
            for bad_payload, exp_code in (
                ({"businessDate": "../2026-12-26", "markdown": "hi"}, 422),
                ({"businessDate": "2026-02-30", "markdown": "hi"}, 422),
                ({"businessDate": "1999-12-26", "markdown": "hi"}, 422),
                ({"businessDate": "2026-12-26", "markdown": "   "}, 422),
                ({"businessDate": "2026-12-26", "markdown": "x" * (513 * 1024)}, 413),
            ):
                b = json.dumps(bad_payload).encode("utf-8")
                t_s = str(int(time.time()))
                r = Request(
                    f"http://127.0.0.1:{port}/v1/archive-markdown",
                    data=b,
                    headers={
                        "Content-Type": "application/json",
                        "X-Teruisi-Timestamp": t_s,
                        "X-Teruisi-Signature": _sign(secret, t_s, b),
                    },
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ce:
                    urlopen(r, timeout=5)
                self.assertEqual(ce.exception.code, exp_code)

            # M3: /v1/collect enforces 64KB cap before reading body
            big_collect = b'{"pad":"' + b"a" * 70000 + b'"}'
            t_big = str(int(time.time()))
            r_big = Request(
                f"http://127.0.0.1:{port}/v1/collect",
                data=big_collect,
                headers={
                    "Content-Type": "application/json",
                    "X-Teruisi-Timestamp": t_big,
                    "X-Teruisi-Signature": _sign(secret, t_big, big_collect),
                },
                method="POST",
            )
            with self.assertRaises(HTTPError) as ce_big:
                urlopen(r_big, timeout=5)
            self.assertEqual(ce_big.exception.code, 413)

            # Symlink parent rejection & dangling target symlink rejection (dir_fd O_NOFOLLOW)
            sym_month = self.home / "Documents/01-工作/每日工作痕迹台账/2026-11"
            sym_target = self.root / "sym_out"
            sym_target.mkdir()
            sym_month.symlink_to(sym_target)
            st_sym, _ = wt_bridge.handle_archive_markdown({"businessDate": "2026-11-15", "markdown": "nope"})
            self.assertEqual(st_sym, 403)

            dangling_dir = self.home / "Documents/01-工作/每日工作痕迹台账/2026-10"
            dangling_dir.mkdir(parents=True)
            (dangling_dir / "2026-10-15_每日工作痕迹与日志草稿.md").symlink_to(self.root / "nonexistent_target")
            st_dang, _ = wt_bridge.handle_archive_markdown({"businessDate": "2026-10-15", "markdown": "nope"})
            self.assertEqual(st_dang, 403)

    def test_ra1_local_exclusions_chrome_private_domains_and_git_published_receipt(self):
        target_ts = datetime(2026, 12, 29, 14, 0, 0, tzinfo=SHANGHAI_TZ).timestamp()

        # Allowed work files (including words containing 'cv' substring like opencv/activity and L6 resume_sync.md)
        keep_files = [
            self.home / "Documents/opencv_notes.md",
            self.home / "Documents/activity_plan.xlsx",
            self.home / "Documents/resume_sync.md",
            self.home / "Documents/resumed_task.md",
        ]
        for kf in keep_files:
            kf.write_text("工作文档", encoding="utf-8")
            os.utime(kf, (target_ts, target_ts))

        # RA-1 excluded files: 工作流账户密码 dir, installer/archive exts, resume/CV names
        excluded_ra1 = [
            self.home / "Documents/工作流账户密码/账号清单.xlsx",
            self.home / "Downloads/ChromeInstaller.dmg",
            self.home / "Downloads/ToolSetup.pkg",
            self.home / "Downloads/素材包.zip",
            self.home / "Downloads/archive.tar",
            self.home / "Downloads/backup.gz",
            self.home / "Downloads/release.tgz",
            self.home / "Downloads/pack.7z",
            self.home / "Downloads/old.rar",
            self.home / "Documents/张三个人简历2026.pdf",
            self.home / "Desktop/求职意向表.docx",
            self.home / "Documents/My-Resume-Final.pdf",
            self.home / "Documents/Curriculum Vitae.docx",
            self.home / "Documents/zhang_cv.pdf",
            self.home / "Documents/2026-CV.docx",
        ]
        for ef in excluded_ra1:
            ef.parent.mkdir(parents=True, exist_ok=True)
            ef.write_text("excluded", encoding="utf-8")
            os.utime(ef, (target_ts, target_ts))

        # Chrome DB with private domains (must exclude), work domains (must keep), and .zip download (must keep path)
        chrome_dir = self.home / "Library/Application Support/Google/Chrome"
        default_dir = chrome_dir / "Default"
        default_dir.mkdir(parents=True)
        start_dt = datetime(2026, 12, 29, 11, 0, 0, tzinfo=SHANGHAI_TZ)
        webkit_t = int((start_dt.timestamp() + wt_bridge.WEBKIT_EPOCH_OFFSET_SECONDS) * 1_000_000)

        conn = sqlite3.connect(str(default_dir / "History"))
        conn.executescript(
            """
            CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT);
            CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER);
            CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, start_time INTEGER, end_time INTEGER, received_bytes INTEGER, total_bytes INTEGER, state INTEGER);
            CREATE TABLE downloads_url_chains (id INTEGER, chain_index INTEGER, url TEXT);
            """
        )
        test_urls = [
            (1, "https://www.zhipin.com/web/geek/job", "BOSS直聘"),
            (2, "https://m.bosszhipin.com/jobs", "BOSS"),
            (3, "https://www.liepin.com/zhaopin/", "猎聘"),
            (4, "https://www.51job.com/", "前程无忧"),
            (5, "https://www.lagou.com/", "拉勾"),
            (6, "https://sou.zhaopin.com/", "智联"),
            (7, "https://mail.qq.com/cgi-bin/frame_html", "QQ邮箱"),
            (8, "https://mail.163.com/js6/main.jsp", "163邮箱"),
            (9, "https://mail.126.com/", "126邮箱"),
            (10, "https://mail.google.com/mail/u/0/", "Gmail"),
            (11, "http://10.0.8.49:3000/dashboard", "局域网运维看板"),
            (12, "https://teruisi.cc.cd/sales?tab=1", "特睿思线上系统"),
            (13, "https://detail.tmall.com/item.htm?id=123", "天猫商品"),
            (14, "https://mms.pinduoduo.com/orders", "拼多多后台"),
            (15, "https://alidocs.dingtalk.com/i/nodes/abc", "钉钉文档"),
            (16, "http://localhost:3000/home", "本地系统"),
        ]
        for uid, u, t in test_urls:
            conn.execute("INSERT INTO urls VALUES (?, ?, ?)", (uid, u, t))
            conn.execute("INSERT INTO visits VALUES (?, ?, ?, 10000000, 0)", (uid, uid, webkit_t + uid * 1000))
        conn.execute(
            "INSERT INTO downloads VALUES (1, ?, '', ?, ?, 4096, 4096, 1)",
            (str(self.home / "Downloads/素材包.zip"), webkit_t, webkit_t + 5000),
        )
        # M4: Chrome downloads matching personal resume name or excluded directory segment MUST be dropped completely
        conn.execute(
            "INSERT INTO downloads VALUES (2, ?, '', ?, ?, 2048, 2048, 1)",
            (str(self.home / "Downloads/张三个人简历2026.pdf"), webkit_t + 1000, webkit_t + 6000),
        )
        conn.execute(
            "INSERT INTO downloads VALUES (3, ?, '', ?, ?, 2048, 2048, 1)",
            (str(self.home / "Documents/工作流账户密码/全部账号密码表.xlsx"), webkit_t + 2000, webkit_t + 7000),
        )
        conn.execute("INSERT INTO downloads_url_chains VALUES (1, 0, 'https://jdsz.jd.com/download/pack.zip')")
        conn.execute("INSERT INTO downloads_url_chains VALUES (2, 0, 'https://docs.example.com/resume.pdf')")
        conn.execute("INSERT INTO downloads_url_chains VALUES (3, 0, 'https://docs.example.com/secret.xlsx')")
        conn.commit()
        conn.close()

        # Create temp git repo with one commit on main and one commit on a feature branch (Low-1 onMain)
        repo = self.root / "ra1_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        (repo / "x.txt").write_text("ra1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        env_git = {**os.environ, "GIT_AUTHOR_DATE": "2026-12-29T16:00:00+08:00", "GIT_COMMITTER_DATE": "2026-12-29T16:00:00+08:00"}
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat: ra1 git commit"], env=env_git, check=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "codex/unmerged-branch"], check=True)
        (repo / "branch.txt").write_text("branch only\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        env_git2 = {**os.environ, "GIT_AUTHOR_DATE": "2026-12-29T17:00:00+08:00", "GIT_COMMITTER_DATE": "2026-12-29T17:00:00+08:00"}
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "wip: branch only commit"], env=env_git2, check=True)

        runtime_dir = self.root / "mac-runtime"
        runtime_dir.mkdir()
        (runtime_dir / "MAC-PUBLISHED.json").write_text(
            json.dumps({
                "status": "deployed_and_ready",
                "commit": "abcdef1234567890",
                "subject": "feat:上线发布",
                "publishedAt": "2026-12-29T17:30:00+08:00",
                "restarted": ["worker", "django"],
                "internalSecretNote": "must_not_be_exposed",
                "syncedFilesCount": 99,
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        secret = "r" * 32
        sec_file = self.root / "ra1.secret"
        sec_file.write_text(secret + "\n", encoding="utf-8")
        os.chmod(sec_file, 0o600)

        with patch.dict(
            os.environ,
            {
                "TERUISI_WORK_TRACE_HOME": str(self.home),
                "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(sec_file),
                "TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT": "1",
                "TERUISI_SOURCE_REPO": str(repo),
                "TERUISI_MAC_RUNTIME": str(runtime_dir),
            },
            clear=False,
        ):
            st, res = wt_bridge.handle_collect({"startDate": "2026-12-29", "endDate": "2026-12-29"})
            self.assertEqual(st, 200)
            mod_names = {item["name"] for item in res["files"]["modifiedOrCreated"]}
            self.assertEqual(mod_names, {"opencv_notes.md", "activity_plan.xlsx", "resume_sync.md", "resumed_task.md"})

            # Chrome private domains excluded, work domains kept, .zip download path still displayed, M4 sensitive downloads dropped
            visit_domains = {v["domain"] for v in res["chrome"]["visits"]}
            self.assertEqual(visit_domains, {"10.0.8.49", "teruisi.cc.cd", "detail.tmall.com", "mms.pinduoduo.com", "alidocs.dingtalk.com"})
            self.assertEqual(res["chrome"]["localOpsSystemVisits"], 1)
            self.assertEqual(len(res["chrome"]["downloads"]), 1)
            self.assertEqual(res["chrome"]["downloads"][0]["fileName"], "素材包.zip")
            self.assertEqual(res["chrome"]["downloads"][0]["path"], "~/Downloads/素材包.zip")
            chrome_json = json.dumps(res["chrome"], ensure_ascii=False)
            self.assertNotIn("张三个人简历2026.pdf", chrome_json)
            self.assertNotIn("全部账号密码表.xlsx", chrome_json)
            self.assertNotIn("工作流账户密码", chrome_json)

            # Git section in /v1/collect carries safe publishedReceipt fields only
            receipt = res["git"]["publishedReceipt"]
            self.assertEqual(
                receipt,
                {
                    "status": "deployed_and_ready",
                    "commit": "abcdef1234567890",
                    "subject": "feat:上线发布",
                    "publishedAt": "2026-12-29T17:30:00+08:00",
                    "restarted": ["worker", "django"],
                },
            )
            self.assertNotIn("must_not_be_exposed", json.dumps(res, ensure_ascii=False))

            # Signed POST /v1/git returns commits + publishedReceipt
            server = wt_bridge.ThreadingHTTPServer(("127.0.0.1", 0), wt_bridge.WorkTraceBridgeHandler)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            self.addCleanup(lambda: (server.shutdown(), server.server_close()))

            body = json.dumps({"startDate": "2026-12-29", "endDate": "2026-12-29"}).encode("utf-8")
            ts = str(int(time.time()))
            req = Request(
                f"http://127.0.0.1:{port}/v1/git",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Teruisi-Timestamp": ts,
                    "X-Teruisi-Signature": _sign(secret, ts, body),
                },
                method="POST",
            )
            with urlopen(req, timeout=10) as resp:
                git_resp = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(git_resp["ok"])
            self.assertEqual(git_resp["status"], "ok")
            commits_by_subject = {c["subject"]: c for c in git_resp["commits"]}
            self.assertIn("feat: ra1 git commit", commits_by_subject)
            self.assertIn("wip: branch only commit", commits_by_subject)
            self.assertTrue(commits_by_subject["feat: ra1 git commit"]["onMain"])
            self.assertFalse(commits_by_subject["wip: branch only commit"]["onMain"])
            self.assertEqual(git_resp["publishedReceipt"], receipt)

        # Missing MAC-PUBLISHED.json silently returns None
        with patch.dict(os.environ, {"TERUISI_MAC_RUNTIME": str(self.root / "no-such-runtime")}, clear=False):
            self.assertIsNone(wt_bridge._read_published_receipt())

        # Symlink MAC-PUBLISHED.json is rejected safely
        sym_rt = self.root / "sym-runtime"
        sym_rt.mkdir()
        (sym_rt / "MAC-PUBLISHED.json").symlink_to(runtime_dir / "MAC-PUBLISHED.json")
        with patch.dict(os.environ, {"TERUISI_MAC_RUNTIME": str(sym_rt)}, clear=False):
            self.assertIsNone(wt_bridge._read_published_receipt())


class InstallWorkTraceBridgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.addCleanup(self._tmp.cleanup)

    def test_c_source_uses_posix_spawn_sigmask_errno_guard_and_never_execv(self):
        src = wt_installer.render_launcher_c_source(Path("/opt/py"), Path("/opt/bridge.py"))
        self.assertIn("posix_spawn", src)
        self.assertIn("POSIX_SPAWN_SETSIGMASK", src)
        self.assertIn("posix_spawnattr_setsigmask", src)
        self.assertIn("sigprocmask(SIG_BLOCK", src)
        self.assertIn("saved_errno = errno", src)
        self.assertIn("errno = saved_errno", src)
        self.assertIn("waitpid", src)
        self.assertIn("SIGTERM", src)
        self.assertIn("SIGINT", src)
        self.assertNotIn("execv(", src)
        self.assertNotIn("execve(", src)

    def test_install_idempotent_fingerprint_plist_and_resident_parent_execution(self):
        app_dir = self.root / "Applications"
        plist_dir = self.root / "LaunchAgents"
        runtime_dir = self.root / "runtime"
        logs_dir = runtime_dir / "logs"
        secret_file = self.root / "pg/work_trace_bridge.secret"
        source_repo = self.root / "src_repo"
        marker_file = self.root / "child_marker.json"
        dummy_bridge = self.root / "dummy_bridge.py"
        dummy_bridge.write_text(
            "import json, os, pathlib, signal, sys, time\n"
            f"out = pathlib.Path({str(marker_file)!r})\n"
            "got = {'pid': os.getpid(), 'ppid': os.getppid(), 'sig': None}\n"
            "out.write_text(json.dumps(got), encoding='utf-8')\n"
            "def on_sig(signum, _frame):\n"
            "    got['sig'] = signum\n"
            "    out.write_text(json.dumps(got), encoding='utf-8')\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_sig)\n"
            "for _ in range(100):\n"
            "    time.sleep(0.1)\n",
            encoding="utf-8",
        )

        # First install compiles & codesigns
        res1 = wt_installer.install_or_verify_launcher(
            app_dir=app_dir,
            plist_dir=plist_dir,
            python_bin=Path(sys.executable),
            bridge_script=dummy_bridge,
            secret_file=secret_file,
            source_repo=source_repo,
            runtime_dir=runtime_dir,
            logs_dir=logs_dir,
            home=self.root,
            node_bin_dir=self.root / "node/bin",
            do_install=True,
            no_launchctl=True,
        )
        self.assertTrue(res1["compiled"])
        self.assertTrue(res1["codesigned"])
        self.assertTrue(res1["signatureValid"])
        self.assertTrue(res1["plistWritten"])
        # H7: --install must have created the 0600 secret file automatically
        self.assertTrue(secret_file.is_file())
        self.assertEqual(stat.S_IMODE(secret_file.lstat().st_mode), 0o600)
        # H1: Fingerprint must live OUTSIDE .app bundle, and strict codesign verify must pass!
        app_bundle = app_dir / "TeruisiWorkTraceBridge.app"
        self.assertFalse((app_bundle / "Contents/.launcher-fingerprint.sha256").exists())
        self.assertTrue((runtime_dir / "work-trace-launcher.fingerprint.sha256").is_file())
        verify_cs = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--strict", "--deep", str(app_bundle)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(verify_cs.returncode, 0, verify_cs.stderr)
        self.assertEqual(stat.S_IMODE(app_bundle.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((app_bundle / "Contents/Info.plist").stat().st_mode), 0o644)
        exe = Path(res1["executable"])
        self.assertTrue(exe.is_file() and os.access(exe, os.X_OK))
        st1 = exe.stat()

        # Verify Info.plist & LaunchAgent plist
        info = plistlib.loads((app_dir / "TeruisiWorkTraceBridge.app/Contents/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleIdentifier"], "com.teruisi.work-trace-bridge")
        self.assertTrue(info["LSBackgroundOnly"])
        self.assertTrue(info["LSUIElement"])

        agent = plistlib.loads((plist_dir / "com.teruisi.work-trace-bridge.plist").read_bytes())
        self.assertEqual(agent["AssociatedBundleIdentifiers"], ["com.teruisi.work-trace-bridge"])
        self.assertTrue(agent["KeepAlive"])
        self.assertTrue(agent["RunAtLoad"])
        self.assertEqual(agent["LimitLoadToSessionType"], "Aqua")
        self.assertEqual(agent["EnvironmentVariables"]["TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE"], str(secret_file))
        self.assertEqual(agent["EnvironmentVariables"]["TERUISI_SOURCE_REPO"], str(source_repo))
        self.assertNotIn("TERUISI_WORK_TRACE_BRIDGE_SECRET", agent["EnvironmentVariables"])

        # Second install MUST skip compile & codesign (protect cdhash / FDA)
        res2 = wt_installer.install_or_verify_launcher(
            app_dir=app_dir,
            plist_dir=plist_dir,
            python_bin=Path(sys.executable),
            bridge_script=dummy_bridge,
            secret_file=secret_file,
            source_repo=source_repo,
            runtime_dir=runtime_dir,
            logs_dir=logs_dir,
            home=self.root,
            node_bin_dir=self.root / "node/bin",
            do_install=True,
            no_launchctl=True,
        )
        self.assertFalse(res2["compiled"])
        self.assertFalse(res2["codesigned"])
        self.assertFalse(res2["plistWritten"])
        self.assertEqual(exe.stat().st_ino, st1.st_ino)
        self.assertEqual(exe.stat().st_mtime_ns, st1.st_mtime_ns)

        # Execute the real compiled native binary and verify resident parent + SIGTERM forwarding
        proc = subprocess.Popen([str(exe)])
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not marker_file.is_file():
            time.sleep(0.05)
        self.assertTrue(marker_file.is_file(), "child script did not start")
        first_data = json.loads(marker_file.read_text(encoding="utf-8"))
        # Child PID must differ from launcher PID, and child PPID must equal launcher PID (resident parent!)
        self.assertNotEqual(first_data["pid"], proc.pid)
        self.assertEqual(first_data["ppid"], proc.pid)
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=5)
        self.assertEqual(rc, 0)
        final_data = json.loads(marker_file.read_text(encoding="utf-8"))
        self.assertEqual(final_data["sig"], int(signal.SIGTERM))

        # CLI --check succeeds with custom path flags
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_cli = wt_installer.main([
                "--check",
                "--no-launchctl",
                "--app-dir", str(app_dir),
                "--plist-dir", str(plist_dir),
                "--python-bin", str(sys.executable),
                "--bridge-script", str(dummy_bridge),
                "--secret-file", str(secret_file),
                "--source-repo", str(source_repo),
                "--runtime-dir", str(runtime_dir),
            ])
        self.assertEqual(rc_cli, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertTrue(cli_out["binaryExists"])
        self.assertTrue(cli_out["signatureValid"])
        self.assertTrue(cli_out["fingerprintMatches"])
        self.assertTrue(cli_out["plistExists"])

        # M1: plist change when already loaded triggers bootout + bootstrap ("reloaded")
        launchctl_calls = []

        def fake_launchctl(argv, **_kwargs):
            launchctl_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(wt_installer.subprocess, "run", side_effect=fake_launchctl):
            res_reload = wt_installer.install_or_verify_launcher(
                app_dir=app_dir,
                plist_dir=plist_dir,
                python_bin=Path(sys.executable),
                bridge_script=dummy_bridge,
                secret_file=secret_file,
                source_repo=source_repo,
                runtime_dir=runtime_dir,
                logs_dir=logs_dir,
                home=self.root,
                node_bin_dir=self.root / "node/bin",
                app_root=self.root / "custom_app_root",
                port=5795,
                do_install=True,
                no_launchctl=False,
            )
        self.assertEqual(res_reload["launchctlAction"], "reloaded")
        self.assertTrue(any("bootout" in c for c in launchctl_calls))
        self.assertTrue(any("bootstrap" in c for c in launchctl_calls))
        reloaded_plist = plistlib.loads((plist_dir / "com.teruisi.work-trace-bridge.plist").read_bytes())
        self.assertEqual(reloaded_plist["WorkingDirectory"], str(self.root / "custom_app_root"))


class StackWiringTests(unittest.TestCase):
    def test_listen_audit_and_bundle_scan_include_5794_and_secret(self):
        self.assertIn(5794, listen_audit.DEFAULT_LOOPBACK_PORTS)
        rep_bad = listen_audit.audit_lsof_output("p9001\ncTeruisi\nn0.0.0.0:5794\n")
        self.assertFalse(rep_bad.ok)
        self.assertEqual(rep_bad.violations[0].port, 5794)
        rep_ok = listen_audit.audit_lsof_output("p9001\ncTeruisi\nn127.0.0.1:5794\n")
        self.assertTrue(rep_ok.ok)

        self.assertIn("TERUISI_WORK_TRACE_BRIDGE_SECRET", scan_staff_bundle.FORBIDDEN_KEY_NAMES)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "leak.js").write_text('const x = { TERUISI_WORK_TRACE_BRIDGE_SECRET: "1234567890abcdef" };', encoding="utf-8")
            findings = scan_staff_bundle.scan_directory(root)
            self.assertTrue(any(f["rule"] == "secret_assignment:TERUISI_WORK_TRACE_BRIDGE_SECRET" for f in findings))

    def test_publish_scope_and_supervisor_bridges_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            app = root / "outer/本机文件/运营系统迁移/系统源码"
            pg_root = root / "outer/本机文件/运营系统迁移/PostgreSQL"
            home = root / "home"
            support = root / "support"
            for d in (app, pg_root, home, support):
                d.mkdir(parents=True)
            cfg = root / "mac-stack.json"
            cfg.write_text(json.dumps({"appRoot": str(app), "supportDir": str(support)}), encoding="utf-8")

            with patch.dict(os.environ, {"TERUISI_MAC_STACK_CONFIG": str(cfg), "HOME": str(home)}):
                for m in ("mac_publish", "mac_daemon_supervisor", "mac_verify_stack", "mac_dingtalk_service"):
                    sys.modules.pop(m, None)
                pub = importlib.import_module("mac_publish")
                sup = importlib.import_module("mac_daemon_supervisor")
                vs = importlib.import_module("mac_verify_stack")
                dt = importlib.import_module("mac_dingtalk_service")
                self.addCleanup(lambda: [sys.modules.pop(m, None) for m in ("mac_publish", "mac_daemon_supervisor", "mac_verify_stack", "mac_dingtalk_service")])

                # mac_publish classify_scope
                sc = pub.classify_scope(["tools/mac/work_trace_local_bridge.py"])
                self.assertTrue(sc["workTraceBridge"])
                self.assertFalse(sc["helperTools"])
                sc2 = pub.classify_scope(["tools/mac/install_work_trace_bridge.py"])
                self.assertTrue(sc2["workTraceBridge"])
                # Not installed -> non-blocking warning
                ok_wt, detail_wt = pub.refresh_work_trace_bridge_if_installed()
                self.assertFalse(ok_wt)
                self.assertEqual(detail_wt, "not_installed")

                # mac_verify_stack secret creation + build_service_env
                sec1 = vs.ensure_work_trace_bridge_secret()
                self.assertGreaterEqual(len(sec1), 32)
                self.assertEqual(vs.ensure_work_trace_bridge_secret(), sec1)
                self.assertEqual(stat.S_IMODE(vs.WORK_TRACE_BRIDGE_SECRET_PATH.lstat().st_mode), 0o600)

                # mac_dingtalk_service reads the same secret
                self.assertEqual(dt.ensure_work_trace_bridge_secret(), sec1)

                # mac_daemon_supervisor respects is_paused() and self-heals 5792/5793/5794
                sup.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                sup.PAUSE_FILE.write_text("paused\n", encoding="utf-8")
                with patch.object(sup.subprocess, "run") as run_mock:
                    self.assertEqual(sup.ensure_host_bridges(), {})
                    run_mock.assert_not_called()
                sup.PAUSE_FILE.unlink()

                # Create plist to trigger 5794 kickstart; H6: respects DESKTOP_LOCK when held
                sup.WORK_TRACE_PLIST.parent.mkdir(parents=True, exist_ok=True)
                sup.WORK_TRACE_PLIST.write_text("<plist/>", encoding="utf-8")
                import fcntl as _fcntl
                with sup.DESKTOP_LOCK.open("a") as held_lock:
                    _fcntl.flock(held_lock, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                    with patch.object(sup, "_probe_bridge_health", return_value=False), \
                            patch.object(sup.subprocess, "run") as run_locked:
                        sup.ensure_host_bridges()
                    run_locked.assert_not_called()

                # With lock free: heals 5792/5793 via bridges-ensure and 5794 via launchctl kickstart
                sup._last_bridges_heal_fail_at = 0.0
                sup._last_wt_heal_fail_at = 0.0
                with patch.object(sup, "_probe_bridge_health", side_effect=[False, False, False, True, True]), \
                        patch.object(sup, "_wait_bridge_ready", return_value=True), \
                        patch.object(sup.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run_mock:
                    sup.ensure_host_bridges()
                cmds = [call.args[0] for call in run_mock.call_args_list]
                self.assertTrue(any("bridges-ensure" in c for c in cmds))
                self.assertTrue(any("kickstart" in c for c in cmds))

                # M5: mac_publish verifies /health + codeDigest after kickstart (fails closed on mismatch)
                pub.WORK_TRACE_PLIST.parent.mkdir(parents=True, exist_ok=True)
                pub.WORK_TRACE_PLIST.write_text("<plist/>", encoding="utf-8")
                pub.WORK_TRACE_INSTALL_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
                pub.WORK_TRACE_INSTALL_SCRIPT.write_text("# stub\n", encoding="utf-8")
                with patch.object(pub.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                        patch.object(pub, "_probe_work_trace_health", return_value=(True, "verified")):
                    ok_v, det_v = pub.refresh_work_trace_bridge_if_installed()
                self.assertTrue(ok_v)
                self.assertEqual(det_v, "verified")


if __name__ == "__main__":
    unittest.main()
