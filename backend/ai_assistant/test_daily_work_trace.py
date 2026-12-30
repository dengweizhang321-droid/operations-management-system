"""Comprehensive tests for WT-2 daily work-trace bridge, aggregator, schedule mode 0109, and privacy fences."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.utils import timezone
from sales.auth import Principal

from . import (
    action_drafts,
    chat,
    daily_work_trace,
    dingtalk_schedules as schedules,
    dingtalk_settings,
    dingtalk_transport as platform,
    models as m,
    pi_codex,
    pi_native,
    tests as support,
    work_trace_bridge,
)
from .policy import AiError, canonical
from .project_models import AiConfirmedActionDraft
from .tests import ADMIN

SHANGHAI = ZoneInfo("Asia/Shanghai")

L2_OPERATOR = Principal(
    "op@example.invalid",
    "Operator",
    "operator",
    {"warehouses": ["主仓"], "channels": [], "platforms": ["京东"]},
)
L2_SCOPED_ADMIN = Principal(
    "scoped-admin@example.invalid",
    "Scoped Admin",
    "admin",
    {"warehouses": ["主仓"], "channels": [], "platforms": ["京东"]},
)
SINGLE_STORE_STAFF = Principal(
    "store@example.invalid",
    "Store Staff",
    "operator",
    {"stores": [{"platform": "京东", "shopName": "示例旗舰店"}]},
)
L3_COLLEAGUE = Principal(
    "colleague-staff99@dingtalk.local",
    "Colleague",
    "viewer",
    {"warehouses": [], "channels": [], "platforms": []},
)
OTHER_ADMIN = Principal("other-admin@example.invalid", "Other Admin", "admin", None)
MCP_SERVICE_ADMIN = Principal("mcp-0123456789abcdef01234567@service.teruisi.local", "MCP Service", "admin", None)
MCP_GENERIC_ADMIN = Principal("mcp-runner@service.teruisi.local", "MCP Runner", "admin", None)


def _background(*args, **kwargs):
    return {"ok": True, "principal": {"role": "admin"}}


def _accepted_delivery(*args, before_send):
    before_send()
    return platform.validate_receipt({"processQueryKey": "synthetic-work-trace-receipt"})


def _sample_dingtalk_resp(start_date="2026-12-29", end_date="2026-12-29"):
    return {
        "ok": True,
        "command": "trace.dingtalk_daily",
        "result": {
            "startDate": start_date,
            "endDate": end_date,
            "selfResolved": True,
            "sectionStatus": {
                "sentMessages": "ok",
                "chatFiles": "ok",
                "conversations": "ok",
                "projectGroupMessages": "ok",
                "driveRecent": "ok",
                "oaSubmitted": "ok",
                "oaExecuted": "ok",
                "calendar": "ok",
                "todos": "ok",
                "recentReports": "ok",
            },
            "warnings": [],
            "sentMessages": [
                {
                    "sentAt": f"{start_date}T10:15:00+08:00",
                    "groupName": "运营核心群",
                    "messageType": "text",
                    "text": "已核对昨日京东自营补货清单并确认发货计划",
                }
            ],
            "chatFiles": [
                {
                    "fileName": "补货清单_1229.xlsx",
                    "sentAt": f"{start_date}T10:20:00+08:00",
                    "groupName": "运营核心群",
                    "senderName": "测试管理员",
                }
            ],
            "conversations": [
                {"title": "运营核心群", "type": "group", "lastActiveAt": f"{start_date}T17:30:00+08:00", "messageCount": 12}
            ],
            "projectGroupMessages": [
                {
                    "groupName": "志高项目组",
                    "status": "ok",
                    "messages": [
                        {"sentAt": f"{start_date}T14:00:00+08:00", "senderName": "同事A", "text": "直饮机新品详情页已完成二稿"}
                    ],
                }
            ],
            "driveRecent": {
                "edited": [{"nodeId": "n1", "name": "12月经营复盘.adoc", "extension": "adoc", "timeIso": f"{start_date}T16:00:00+08:00"}],
                "viewed": [{"nodeId": "n2", "name": "行业榜单参考.axls", "extension": "axls", "timeIso": f"{start_date}T11:00:00+08:00"}],
            },
            "oa": {
                "submitted": [{"instanceId": "oa-1", "title": "广东仓常规备货审批", "status": "RUNNING"}],
                "executed": [{"instanceId": "oa-2", "title": "售后费用报销", "status": "COMPLETED"}],
            },
            "calendar": [
                {"summary": "周例会", "startIso": f"{start_date}T09:30:00+08:00", "endIso": f"{start_date}T10:00:00+08:00"}
            ],
            "todos": [{"subject": "复核京准通否词词包", "done": False}],
            "recentReports": [
                {"createTimeIso": "2026-12-28T18:30:00+08:00", "templateName": "日报", "summary": "已完成12月28日例行巡检"}
            ],
        },
    }


def _sample_local_resp(start_date="2026-12-29", end_date="2026-12-29", *, chrome_status="ok", files_root_status="ok"):
    return {
        "ok": True,
        "startDate": start_date,
        "endDate": end_date,
        "budgetSeconds": 16,
        "elapsedMs": 120,
        "warnings": [],
        "files": {
            "spotlightEnabled": True,
            "rootStatuses": {
                "Documents": files_root_status,
                "Downloads": files_root_status,
                "Desktop": files_root_status,
                "BusinessData": files_root_status,
            },
            "snippetsExtracted": 1,
            "snippetsTruncated": False,
            "modifiedOrCreated": [
                {
                    "root": "Documents",
                    "path": "Documents/01-工作/12月复盘方案.md",
                    "name": "12月复盘方案.md",
                    "extension": ".md",
                    "sizeBytes": 2048,
                    "modifiedAt": f"{start_date}T15:30:00+08:00",
                    "createdAt": f"{start_date}T14:00:00+08:00",
                    "category": "modified_or_created",
                    "snippet": "# 12月复盘方案 核心结论：京东自营大毛利率提升 1.8pp",
                }
            ] if files_root_status == "ok" else [],
            "viewedOnly": [
                {
                    "root": "Downloads",
                    "path": "Downloads/历史定价表.xlsx",
                    "name": "历史定价表.xlsx",
                    "extension": ".xlsx",
                    "sizeBytes": 4096,
                    "modifiedAt": "2026-12-20T09:00:00+08:00",
                    "createdAt": "2026-12-20T09:00:00+08:00",
                    "category": "viewed_only",
                }
            ] if files_root_status == "ok" else [],
        },
        "chrome": {
            "status": chrome_status,
            "message": "缺少 macOS 完全磁盘访问权限（FDA），无法读取 Google Chrome History 数据库" if chrome_status == "tcc_permission_denied" else "",
            "profilesScanned": [{"dir": "Default", "name": "Person 1"}] if chrome_status == "ok" else [],
            "localOpsSystemVisits": 6 if chrome_status == "ok" else 0,
            "visits": [
                {
                    "url": "https://jdsz.jd.com/product/detail?skuId=10001",
                    "domain": "jdsz.jd.com",
                    "title": "京东商智商品明细",
                    "profile": "Person 1",
                    "visitCount": 5,
                    "firstVisitAt": f"{start_date}T09:10:00+08:00",
                    "lastVisitAt": f"{start_date}T16:40:00+08:00",
                    "totalDurationSeconds": 420,
                }
            ] if chrome_status == "ok" else [],
            "downloads": [
                {
                    "fileName": "商智SKU明细_1229.xlsx",
                    "state": "completed",
                    "sizeBytes": 12345,
                    "startedAt": f"{start_date}T11:20:00+08:00",
                }
            ] if chrome_status == "ok" else [],
        },
        "git": {
            "status": "ok",
            "commits": [
                {"hash": "abc1234", "committedAt": f"{start_date}T18:05:00+08:00", "subject": "feat: 优化每日工作痕迹采集"}
            ],
        },
    }


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class DailyWorkTraceTests(TestCase):
    user = support.AiDomainTests.user

    def setUp(self):
        support.AiDomainTests.setUp(self)
        # M-6: Persist real AppUser rows so cross-admin & non-L1 tests reach target guards, not current_principal 403
        self.user(OTHER_ADMIN.email, role="admin", scope=None)
        self.user(L2_OPERATOR.email, role="operator", scope=L2_OPERATOR.scope)
        self.user(L2_SCOPED_ADMIN.email, role="admin", scope=L2_SCOPED_ADMIN.scope)
        self.user(SINGLE_STORE_STAFF.email, role="viewer", scope=SINGLE_STORE_STAFF.scope)
        self.config = {
            "version": 1,
            "enabled": True,
            "profile": "corp:operator",
            "corpId": "corp",
            "unifiedAppId": "app",
            "robotCode": "robot",
            "robotName": "志高助手",
            "groups": [{"id": "group", "name": "测试群聊"}],
            "bindings": [
                {"senderId": "staff-admin", "ownerEmail": ADMIN.email, "role": "admin", "scope": None},
                {"senderId": "staff-other-admin", "ownerEmail": OTHER_ADMIN.email, "role": "admin", "scope": None},
                {"senderId": "staff-op", "ownerEmail": L2_OPERATOR.email, "role": "operator", "scope": L2_OPERATOR.scope},
                {"senderId": "staff-scoped", "ownerEmail": L2_SCOPED_ADMIN.email, "role": "admin", "scope": L2_SCOPED_ADMIN.scope},
            ],
        }
        dingtalk_settings.initialize(self.config)
        self._tmpdir = tempfile.TemporaryDirectory()
        self.config_file = Path(self._tmpdir.name) / "dingtalk-ask.json"
        self.config_file.write_text(json.dumps(self.config, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self._tmpdir.cleanup()

    # ------------------------------------------------------------------
    # 1. RBAC: L1 / L2 / L3 / single-store enforcement
    # ------------------------------------------------------------------
    def test_rbac_blocks_non_l1_single_store_and_mcp_service_principals(self):
        for forbidden_actor in (L2_OPERATOR, L2_SCOPED_ADMIN, SINGLE_STORE_STAFF, L3_COLLEAGUE, MCP_SERVICE_ADMIN, MCP_GENERIC_ADMIN):
            with self.assertRaises(AiError) as cm1:
                work_trace_bridge.collect_local_traces({"startDate": "2026-12-29"}, forbidden_actor)
            self.assertEqual(cm1.exception.status, 403)

            with self.assertRaises(AiError) as cm2:
                work_trace_bridge.archive_markdown("2026-12-29", "# demo", forbidden_actor)
            self.assertEqual(cm2.exception.status, 403)

            with self.assertRaises(AiError) as cm3:
                daily_work_trace.collect_work_traces(forbidden_actor, start_date="2026-12-29")
            self.assertEqual(cm3.exception.status, 403)

            with self.assertRaises(AiError) as cm4:
                action_drafts.handle_get({"action": "work_traces", "startDate": "2026-12-29"}, forbidden_actor)
            self.assertEqual(cm4.exception.status, 403)

            with self.assertRaises(AiError) as cm5:
                action_drafts.handle_get({"action": "work_trace_health"}, forbidden_actor)
            self.assertEqual(cm5.exception.status, 403)

        # M-4: dws_readonly endpoint & call_readonly("trace.dingtalk_daily") must block MCP principals
        with self.assertRaises(AiError) as cm_dws_mcp:
            daily_work_trace.dws_bridge.call_readonly("trace.dingtalk_daily", {}, MCP_SERVICE_ADMIN)
        self.assertEqual(cm_dws_mcp.exception.status, 403)
        self.assertIn("人工", str(cm_dws_mcp.exception))

        with self.assertRaises(AiError) as cm_dws_ep:
            action_drafts.handle_get(
                {"action": "dws_readonly", "command": "trace.dingtalk_daily", "params": "{}"},
                ADMIN,
            )
        self.assertEqual(cm_dws_ep.exception.status, 403)
        self.assertIn("专用工作痕迹接口", str(cm_dws_ep.exception))

        # L1 admin allowed on action_drafts work_trace_health & work_traces
        with patch.object(work_trace_bridge, "health_probe", return_value={"configured": False, "reachable": False, "ok": False, "tccStatus": {}, "codeDigest": "", "error": "unconfigured"}):
            health = action_drafts.handle_get({"action": "work_trace_health"}, ADMIN)
            self.assertIn("tccStatus", health)

        with patch.object(daily_work_trace, "collect_work_traces", return_value={"startDate": "2026-12-29", "sourceStatus": {}}) as mock_collect:
            res = action_drafts.handle_get(
                {"action": "work_traces", "startDate": "2026-12-29", "endDate": "2026-12-29", "includeDocSnippets": "false"},
                ADMIN,
            )
            self.assertEqual(res["startDate"], "2026-12-29")
            mock_collect.assert_called_once()
            self.assertFalse(mock_collect.call_args.kwargs["include_doc_snippets"])

    # ------------------------------------------------------------------
    # 2. work_trace_bridge secret resolution, loopback guard, and health_probe
    # ------------------------------------------------------------------
    def test_work_trace_bridge_secret_file_checks_and_health_probe_never_raises(self):
        secret_path = Path(self._tmpdir.name) / "bridge.secret"
        secret_path.write_text("super-secret-token-123456\n", encoding="utf-8")
        os.chmod(secret_path, 0o600)

        # File secret takes priority over env secret (aligned with 5794 server)
        with patch.dict(
            os.environ,
            {
                "TERUISI_WORK_TRACE_BRIDGE_SECRET": "env-fallback-secret-999999",
                "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(secret_path),
            },
            clear=False,
        ):
            self.assertEqual(work_trace_bridge._load_secret(), "super-secret-token-123456")

        # Mode 0400 also accepted (st_mode & 0o077 == 0)
        os.chmod(secret_path, 0o400)
        with patch.dict(
            os.environ,
            {"TERUISI_WORK_TRACE_BRIDGE_SECRET": "", "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(secret_path)},
            clear=False,
        ):
            self.assertEqual(work_trace_bridge._load_secret(), "super-secret-token-123456")
        os.chmod(secret_path, 0o600)

        # Symlink rejected (O_NOFOLLOW); env fallback works when file is invalid/missing
        sym = Path(self._tmpdir.name) / "bridge.symlink"
        os.symlink(secret_path, sym)
        with patch.dict(
            os.environ,
            {"TERUISI_WORK_TRACE_BRIDGE_SECRET": "", "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(sym)},
            clear=False,
        ):
            self.assertEqual(work_trace_bridge._load_secret(), "")
        with patch.dict(
            os.environ,
            {"TERUISI_WORK_TRACE_BRIDGE_SECRET": "env-fallback-secret-999999", "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(sym)},
            clear=False,
        ):
            self.assertEqual(work_trace_bridge._load_secret(), "env-fallback-secret-999999")

        # Mode 0644 rejected
        os.chmod(secret_path, 0o644)
        with patch.dict(
            os.environ,
            {"TERUISI_WORK_TRACE_BRIDGE_SECRET": "", "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(secret_path)},
            clear=False,
        ):
            self.assertEqual(work_trace_bridge._load_secret(), "")
        os.chmod(secret_path, 0o600)

        # Oversized file (> 4096 B) rejected
        big = Path(self._tmpdir.name) / "big.secret"
        big.write_text("x" * 5000, encoding="utf-8")
        os.chmod(big, 0o600)
        with patch.dict(
            os.environ,
            {"TERUISI_WORK_TRACE_BRIDGE_SECRET": "", "TERUISI_WORK_TRACE_BRIDGE_SECRET_FILE": str(big)},
            clear=False,
        ):
            self.assertEqual(work_trace_bridge._load_secret(), "")

        # Non-loopback rejected in health_probe (no throw) & collect_local_traces (400)
        with patch.dict(os.environ, {"TERUISI_WORK_TRACE_BRIDGE_URL": "http://10.0.0.5:5794"}, clear=False):
            probe = work_trace_bridge.health_probe(timeout=0.5)
            self.assertFalse(probe["configured"])
            self.assertFalse(probe["ok"])
            self.assertTrue(bool(probe["error"]))
            with self.assertRaises(AiError) as cm:
                work_trace_bridge.collect_local_traces({}, ADMIN)
            self.assertEqual(cm.exception.code, "unsafe_bridge_url")

        # Real loopback test server for health_probe + signed archive_markdown
        received = {}
        test_secret = "loopback-test-secret-0123456789"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                if self.path == "/health":
                    body = json.dumps({
                        "ok": True,
                        "codeDigest": "deadbeef" * 8,
                        "tccStatus": {"chromeReadable": True, "documentsReadable": True},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                ts = self.headers.get("X-Teruisi-Timestamp", "")
                sig = self.headers.get("X-Teruisi-Signature", "")
                from . import dws_bridge
                received["path"] = self.path
                received["verified"] = dws_bridge.verify_signature(test_secret, ts, raw, sig)
                received["body"] = json.loads(raw.decode("utf-8"))
                resp = json.dumps({"ok": True, "relativePath": "Documents/01-工作/每日工作痕迹台账/2026-12/2026-12-29_每日工作痕迹与日志草稿.md"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with patch.dict(
                os.environ,
                {
                    "TERUISI_WORK_TRACE_BRIDGE_URL": f"http://127.0.0.1:{port}",
                    "TERUISI_WORK_TRACE_BRIDGE_SECRET": test_secret,
                },
                clear=False,
            ):
                hp = work_trace_bridge.health_probe(timeout=1.5)
                self.assertTrue(hp["configured"])
                self.assertTrue(hp["reachable"])
                self.assertTrue(hp["ok"])
                self.assertTrue(hp["tccStatus"]["chromeReadable"])
                self.assertEqual(hp["codeDigest"], "deadbeef" * 8)

                arch = work_trace_bridge.archive_markdown("2026-12-29", "# 台账内容", ADMIN)
                self.assertTrue(arch["ok"])
                self.assertEqual(received["path"], "/v1/archive-markdown")
                self.assertTrue(received["verified"])
                self.assertEqual(received["body"]["businessDate"], "2026-12-29")
        finally:
            srv.shutdown()
            srv.server_close()

    # ------------------------------------------------------------------
    # 3. Schedule save() privacy rules (group ban, old-client omit, staffId spoof)
    # ------------------------------------------------------------------
    def test_schedule_save_enforces_dm_self_binding_and_blocks_legacy_bypass(self):
        base = {
            "name": "每日工作痕迹草稿",
            "prompt": "整理昨日工作痕迹并输出日志草稿",
            "executionMode": schedules.DAILY_WORK_TRACE_MODE,
            "cadence": "daily",
            "hour": 8,
            "minute": 45,
            "day": 1,
            "targetType": "person",
            "targetId": "staff-admin",
            "senderId": "staff-admin",
            "enabled": True,
        }
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            # Group target rejected
            with self.assertRaises(AiError) as cm_group:
                schedules.save({**base, "targetType": "group", "targetId": "group"}, ADMIN)
            self.assertEqual(cm_group.exception.status, 403)

            # Person target != senderId rejected
            with self.assertRaises(AiError) as cm_other_target:
                schedules.save({**base, "targetId": "staff-other-admin"}, ADMIN)
            self.assertEqual(cm_other_target.exception.status, 403)

            # Spoofing another admin's staffId rejected
            with self.assertRaises(AiError) as cm_spoof_admin:
                schedules.save({**base, "targetId": "staff-other-admin", "senderId": "staff-other-admin"}, ADMIN)
            self.assertEqual(cm_spoof_admin.exception.status, 403)

            # Spoofing operator / scoped admin / unbound staffId rejected
            for bad_sender in ("staff-op", "staff-scoped", "staff-unbound"):
                with self.assertRaises(AiError) as cm_bad:
                    schedules.save({**base, "targetId": bad_sender, "senderId": bad_sender}, ADMIN)
                self.assertEqual(cm_bad.exception.status, 403)

            # Valid L1 self DM creation succeeds
            created = schedules.save(base, ADMIN)["item"]
            self.assertEqual(created["executionMode"], schedules.DAILY_WORK_TRACE_MODE)
            self.assertEqual(created["targetType"], "person")
            self.assertEqual(created["targetId"], "staff-admin")

            # Legacy client omitting executionMode CANNOT switch targetType to group
            legacy_edit = {
                k: v for k, v in base.items() if k != "executionMode"
            } | {
                "id": created["id"],
                "expectedVersion": created["version"],
                "targetType": "group",
                "targetId": "group",
            }
            with self.assertRaises(AiError) as cm_legacy:
                schedules.save(legacy_edit, ADMIN)
            self.assertEqual(cm_legacy.exception.status, 403)

            # L-1 / M-6: Another real persisted L1 admin CANNOT edit or run_now ADMIN's daily_work_trace schedule
            with self.assertRaises(AiError) as cm_other_edit:
                schedules.save(
                    {
                        **base,
                        "id": created["id"],
                        "expectedVersion": created["version"],
                        "targetId": "staff-other-admin",
                        "senderId": "staff-other-admin",
                    },
                    OTHER_ADMIN,
                )
            self.assertEqual(cm_other_edit.exception.status, 403)
            self.assertIn("创建人本人修改", str(cm_other_edit.exception))

            with self.assertRaises(AiError) as cm_other_run:
                schedules.run_now({"id": created["id"], "expectedVersion": created["version"]}, OTHER_ADMIN)
            self.assertEqual(cm_other_run.exception.status, 403)
            self.assertIn("创建人本人立即执行", str(cm_other_run.exception))

            # listing() exposes workTraceBridge health status (with timeout=2.5)
            with patch.object(work_trace_bridge, "health_probe", return_value={"configured": True, "reachable": True, "ok": True, "tccStatus": {}, "codeDigest": "abc", "error": ""}) as mock_hp:
                listed = schedules.listing(ADMIN)
                self.assertIn("workTraceBridge", listed)
                self.assertTrue(listed["workTraceBridge"]["ok"])
                mock_hp.assert_called_once_with(timeout=2.5)

    # ------------------------------------------------------------------
    # 4. Schedule step() full lifecycle: no schedule_monitor hijack, all-fail, TCC alert, archive order
    # ------------------------------------------------------------------
    def test_step_daily_work_trace_all_sources_failed_returns_unavailable_without_llm_or_send(self):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            item = schedules.save(
                {
                    "name": "08:45工作痕迹",
                    "prompt": "整理昨日工作日志草稿",
                    "executionMode": schedules.DAILY_WORK_TRACE_MODE,
                    "cadence": "daily",
                    "hour": 8,
                    "minute": 45,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)
        sender = Mock()
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(daily_work_trace.dws_bridge, "call_readonly", side_effect=AiError("5792 offline", "dws_bridge_unreachable", 503)),
            patch.object(work_trace_bridge, "collect_local_traces", side_effect=AiError("5794 offline", "work_trace_bridge_unreachable", 503)),
            patch.object(schedules.chat, "answer") as mock_answer,
            patch.object(schedules.schedule_monitor, "collect") as mock_monitor,
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), sender))
        mock_answer.assert_not_called()
        mock_monitor.assert_not_called()
        sender.assert_not_called()
        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_code, "work_trace_sources_unavailable")
        self.assertEqual(run.data_status, "failed")
        self.assertEqual(run.analysis_status, "not_required")
        self.assertEqual(run.delivery_status, "not_required")

    def test_step_daily_work_trace_tcc_alert_pinned_archive_before_send_and_no_monitor_hijack(self):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            item = schedules.save(
                {
                    "name": "08:45工作痕迹",
                    "prompt": "整理昨日工作日志草稿",
                    "executionMode": schedules.DAILY_WORK_TRACE_MODE,
                    "cadence": "daily",
                    "hour": 8,
                    "minute": 45,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)

        call_order: list[str] = []
        archived_payload: dict[str, str] = {}

        def fake_archive(bdate, md, principal, **kwargs):
            call_order.append("archive")
            archived_payload["date"] = bdate
            archived_payload["markdown"] = md
            return {
                "ok": True,
                "businessDate": bdate,
                "relativePath": f"Documents/01-工作/每日工作痕迹台账/{bdate[:7]}/{bdate}_每日工作痕迹与日志草稿.md",
                "bytes": len(md.encode("utf-8")),
                "sha256": "a" * 64,
            }

        def fake_send(session, content, *, before_send):
            before_send()
            call_order.append("send")
            archived_payload["sent_content"] = content
            return platform.validate_receipt({"processQueryKey": "synthetic-work-trace-ok"})

        long_reply = "完成工作：\n\n" + "\n".join(f"{i}、推进重点业务事项并完成跨部门协同与方案复核工作明细说明" * 6 for i in range(1, 12))
        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_sample_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_sample_local_resp(chrome_status="tcc_permission_denied")),
            patch.object(work_trace_bridge, "archive_markdown", side_effect=fake_archive),
            patch.object(schedules.chat, "answer", return_value={"reply": long_reply}) as mock_answer,
            patch.object(schedules.schedule_monitor, "collect") as mock_monitor,
            patch.object(schedules.schedule_monitor, "collect_late") as mock_late,
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), fake_send))

        mock_monitor.assert_not_called()
        mock_late.assert_not_called()
        mock_answer.assert_called_once()
        self.assertEqual(call_order, ["archive", "send"])
        sent = archived_payload["sent_content"]
        self.assertLessEqual(len(sent), 2700)
        self.assertIn("⚠️ Chrome 浏览记录未读到：缺少 macOS 完全磁盘访问权限（FDA）", sent)
        self.assertLess(sent.index("⚠️"), sent.index("完成工作："))
        self.assertIn("📁 完整痕迹台账已归档本机：Documents/01-工作/每日工作痕迹台账/", sent)
        self.assertIn("## 1. 每日工作日志草稿", archived_payload["markdown"])
        self.assertIn("## ⚠️ 未读到来源提醒", archived_payload["markdown"])
        run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
        self.assertEqual(run.status, "sent")
        self.assertEqual(run.data_status, "succeeded")
        self.assertEqual(run.analysis_status, "succeeded")
        self.assertEqual(run.delivery_status, "succeeded")

    def test_step_daily_work_trace_archive_failure_is_reported_honestly(self):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            item = schedules.save(
                {
                    "name": "08:45工作痕迹",
                    "prompt": "整理昨日工作日志草稿",
                    "executionMode": schedules.DAILY_WORK_TRACE_MODE,
                    "cadence": "daily",
                    "hour": 8,
                    "minute": 45,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": True,
                },
                ADMIN,
            )["item"]
        schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, ADMIN)
        sent_holder = {}

        def fake_send(session, content, *, before_send):
            before_send()
            sent_holder["content"] = content
            return platform.validate_receipt({"processQueryKey": "synthetic-work-trace-arch-fail"})

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_sample_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_sample_local_resp()),
            patch.object(work_trace_bridge, "archive_markdown", side_effect=AiError("磁盘只读", "archive_write_failed", 500)),
            patch.object(schedules.chat, "answer", return_value={"reply": "完成工作：\n\n1、完成复盘（已完成）"}),
        ):
            self.assertTrue(schedules.step(lambda: dingtalk_settings.effective(self.config), fake_send))

        self.assertIn("⚠️ 本机台账落盘失败：磁盘只读", sent_holder["content"])
        self.assertNotIn("📁 完整痕迹台账已归档本机", sent_holder["content"])

    # ------------------------------------------------------------------
    # 5. Ops system track isolation (only executed drafts of principal in date window)
    # ------------------------------------------------------------------
    def test_ops_system_track_only_reads_own_executed_drafts_in_shanghai_day(self):
        in_window = datetime(2026, 12, 29, 10, 30, tzinfo=SHANGHAI).astimezone(dt_timezone.utc)
        prev_day = datetime(2026, 12, 28, 23, 30, tzinfo=SHANGHAI).astimezone(dt_timezone.utc)
        AiConfirmedActionDraft.objects.create(
            id="draft-own-ok",
            owner_email=ADMIN.email.lower(),
            action_kind="dingtalk_todo_draft",
            title="创建复盘待办",
            payload_json='{"secret":"must-not-leak"}',
            payload_digest="d1",
            status="executed",
            executed_at=in_window,
        )
        AiConfirmedActionDraft.objects.create(
            id="draft-own-pending",
            owner_email=ADMIN.email.lower(),
            action_kind="dingtalk_todo_draft",
            title="未确认待办",
            payload_json="{}",
            payload_digest="d2",
            status="draft",
            executed_at=in_window,
        )
        AiConfirmedActionDraft.objects.create(
            id="draft-other-owner",
            owner_email=OTHER_ADMIN.email.lower(),
            action_kind="dingtalk_todo_draft",
            title="他人已执行",
            payload_json="{}",
            payload_digest="d3",
            status="executed",
            executed_at=in_window,
        )
        AiConfirmedActionDraft.objects.create(
            id="draft-prev-day",
            owner_email=ADMIN.email.lower(),
            action_kind="dingtalk_todo_draft",
            title="前一天已执行",
            payload_json="{}",
            payload_digest="d4",
            status="executed",
            executed_at=prev_day,
        )

        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_sample_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=_sample_local_resp()),
        ):
            facts = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29", end_date="2026-12-29")

        actions = facts["opsSystem"]["executedActions"]
        self.assertEqual([a["id"] for a in actions], ["draft-own-ok"])
        self.assertEqual(set(actions[0].keys()), {"id", "actionKind", "title", "executedAt"})
        self.assertNotIn("must-not-leak", canonical(facts))

    # ------------------------------------------------------------------
    # 6. Group chat physical privacy ban vs 1:1 DM visibility in chat.py
    # ------------------------------------------------------------------
    def _make_dingtalk_session(self, conv_type: str, ext_id: str) -> m.AiDingTalkSession:
        return m.AiDingTalkSession.objects.create(
            id=f"dt-sess-{conv_type}-{ext_id}",
            config_digest="cfg-digest",
            corp_id="corp",
            robot_code="robot",
            sender_id="staff-admin",
            conversation_type=conv_type,
            external_conversation_id=ext_id,
            owner_email=ADMIN.email,
            scope_json="null",
        )

    def test_chat_hides_and_blocks_work_trace_tool_in_group_chat_but_allows_in_dm(self):
        fake_catalog = [
            {
                "name": "get_data_freshness",
                "title": "数据水位",
                "description": "数据水位",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "risk": "read_only",
                "execution": {"maxCallsPerRequest": 4},
            },
            {
                "name": "get_daily_work_traces",
                "title": "采集每日工作痕迹",
                "description": "采集每日工作痕迹",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "risk": "read_only",
                "execution": {"maxCallsPerRequest": 3},
            },
        ]
        # 1) Group chat (conversation_type == "2"): tool hidden AND forced call denied 403
        group_session = self._make_dingtalk_session("2", "group-1")
        captured_group: dict[str, object] = {}

        def group_provider_turn(model, frames, system, tools, **kwargs):
            captured_group["tools"] = [t["name"] for t in tools]
            captured_group["system"] = system
            return {
                "text": "",
                "frame": {"role": "assistant", "content": ""},
                "calls": [{"id": "call-evil-1", "name": "get_daily_work_traces", "arguments": {}}],
                "usage": {},
            }

        def fake_exec_tool(name, args, principal, **kwargs):
            if name == "get_data_freshness":
                return {"ok": True, "auditStatus": "recorded", "data": {"asOf": "2026-12-29"}}
            raise AssertionError(f"Tool {name} must NEVER execute in group chat")

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch("ai_assistant.transport.catalog", return_value=fake_catalog),
            patch("ai_assistant.transport.execute_tool", side_effect=fake_exec_tool),
            patch("ai_assistant.provider.turn", side_effect=group_provider_turn),
        ):
            with self.assertRaises(AiError) as cm_grp:
                chat.answer(
                    {
                        "clientRequestId": "req-group-wt-1",
                        "message": "帮我整理昨天的个人工作痕迹",
                        "workspaceModule": "ai",
                        "conversationId": group_session.conversation_id,
                    },
                    ADMIN,
                    "req-group-wt-1",
                    dingtalk_session=group_session,
                    channel_guard=lambda: None,
                )
        self.assertEqual(cm_grp.exception.status, 403)
        self.assertNotIn("get_daily_work_traces", captured_group["tools"])
        self.assertNotIn("get_daily_work_traces", captured_group["system"])

        # 2) 1:1 DM (conversation_type == "1"): tool visible AND prompt mentions it
        dm_session = self._make_dingtalk_session("1", "staff-admin")
        captured_dm: dict[str, object] = {}

        def dm_provider_turn(model, frames, system, tools, **kwargs):
            captured_dm["tools"] = [t["name"] for t in tools]
            captured_dm["system"] = system
            return {
                "text": "完成工作：\n\n1、已整理",
                "frame": {"role": "assistant", "content": "完成工作：\n\n1、已整理"},
                "calls": [],
                "usage": {},
            }

        with (
            patch("ai_assistant.transport.edge", side_effect=_background),
            patch("ai_assistant.transport.catalog", return_value=fake_catalog),
            patch("ai_assistant.transport.execute_tool", side_effect=fake_exec_tool),
            patch("ai_assistant.provider.turn", side_effect=dm_provider_turn),
        ):
            reply = chat.answer(
                {
                    "clientRequestId": "req-dm-wt-1",
                    "message": "帮我整理昨天的个人工作痕迹",
                    "workspaceModule": "ai",
                    "conversationId": dm_session.conversation_id,
                },
                ADMIN,
                "req-dm-wt-1",
                dingtalk_session=dm_session,
                channel_guard=lambda: None,
            )
        self.assertIn("完成工作", reply["reply"])
        self.assertIn("get_daily_work_traces", captured_dm["tools"])
        self.assertIn("get_daily_work_traces", captured_dm["system"])

    # ------------------------------------------------------------------
    # 7. Subagent blacklists (pi_native & pi_codex)
    # ------------------------------------------------------------------
    def test_subagents_strip_and_forbid_get_daily_work_traces(self):
        self.assertTrue(pi_native.is_forbidden_readonly_tool("get_daily_work_traces"))
        self.assertIn("get_daily_work_traces", pi_codex._SUBAGENT_STRIPPED_EXTRA_TOOLS)
        stripped = pi_codex._strip_network_tools(
            [
                {
                    "type": "namespace",
                    "name": pi_codex.CODEX_MCP_NAMESPACE,
                    "tools": [
                        {"type": "function", "name": "get_daily_work_traces"},
                        {"type": "function", "name": "get_sales_summary"},
                    ],
                }
            ],
            catalog_entries=[
                {"name": "get_daily_work_traces", "risk": "read_only"},
                {"name": "get_sales_summary", "risk": "read_only"},
            ],
        )
        self.assertEqual([t["name"] for t in stripped[0]["tools"]], ["get_sales_summary"])

    # ------------------------------------------------------------------
    # 8. Migration 0109 SQL syntax + UTF-8 byte & interactive char budget trimming
    # ------------------------------------------------------------------
    def test_migration_0109_sql_and_budget_trimming_and_prompt_bounds(self):
        mig = importlib.import_module("ai_assistant.migrations.0109_daily_work_trace_schedule_mode")
        self.assertEqual(mig.Migration.dependencies, [("ai_assistant", "0108_b2_chat_attachments_and_ephemeral")])

        fwd_sql = mig.build_constraint_sql(mig._CURRENT, enforce_daily_work_trace_dm=True)
        rev_sql = mig.build_constraint_sql(mig._PREVIOUS, enforce_daily_work_trace_dm=False)
        self.assertIn("'daily_work_trace'", fwd_sql)
        self.assertIn("execution_mode <> 'daily_work_trace' OR (target_type = 'person' AND target_id = sender_id)", fwd_sql)
        self.assertNotIn("'daily_work_trace'", rev_sql)
        self.assertNotIn("target_id = sender_id", rev_sql)

        # Prompt length bound
        self.assertLessEqual(len(daily_work_trace.WORK_TRACE_SYSTEM_PROMPT), 4000)

        # Oversized facts trimmed cleanly to valid JSON within scheduled (115 KB UTF-8) and interactive (34K chars)
        huge_dt = _sample_dingtalk_resp()
        huge_dt["result"]["sentMessages"] = [
            {"sentAt": "2026-12-29T10:00:00+08:00", "groupName": "大群", "messageType": "text", "text": "测" * 240}
            for _ in range(300)
        ]
        huge_local = _sample_local_resp()
        huge_local["files"]["modifiedOrCreated"] = [
            {
                "root": "Documents",
                "path": f"Documents/file_{i}.md",
                "name": f"file_{i}.md",
                "extension": ".md",
                "sizeBytes": 1000,
                "modifiedAt": "2026-12-29T12:00:00+08:00",
                "createdAt": "2026-12-29T12:00:00+08:00",
                "category": "modified_or_created",
                "snippet": "文档正文摘要" * 100,
            }
            for i in range(150)
        ]
        huge_local["chrome"]["visits"] = [
            {
                "url": f"https://example.com/item/{i}",
                "domain": "example.com",
                "title": "页面标题" * 40,
                "profile": "Default",
                "visitCount": 2,
                "firstVisitAt": "2026-12-29T09:00:00+08:00",
                "lastVisitAt": "2026-12-29T10:00:00+08:00",
                "totalDurationSeconds": 60,
            }
            for i in range(200)
        ]

        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=huge_dt),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=huge_local),
        ):
            sched_facts = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29", mode="scheduled", budget_seconds=40)
            inter_facts = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29", mode="interactive", budget_seconds=20)

        sched_bytes = len(canonical(sched_facts).encode("utf-8"))
        inter_chars = len(canonical(inter_facts))
        self.assertLessEqual(sched_bytes, daily_work_trace.SCHEDULED_MAX_UTF8_BYTES)
        self.assertLessEqual(inter_chars, daily_work_trace.INTERACTIVE_MAX_CHARS)
        self.assertTrue(bool(sched_facts["truncatedCounts"]))
        self.assertTrue(bool(inter_facts["truncatedCounts"]))
        # Valid JSON round-trip
        self.assertIsInstance(json.loads(canonical(sched_facts)), dict)
        self.assertIsInstance(json.loads(canonical(inter_facts)), dict)

        # Archive markdown 450 KB cap
        huge_md = daily_work_trace.render_archive_markdown(sched_facts, "完成工作：\n\n" + ("1、测试超长日志内容\n" * 20000))
        self.assertLessEqual(len(huge_md.encode("utf-8")), daily_work_trace.ARCHIVE_MAX_UTF8_BYTES)
        self.assertEqual(daily_work_trace.SCHEDULED_MAX_UTF8_BYTES, 110_000)

    # ------------------------------------------------------------------
    # 9. M-3 error propagation & L-2 defused DingTalk reply safety
    # ------------------------------------------------------------------
    def test_m3_status_derivation_never_silently_marks_malformed_or_failed_5794_ok(self):
        # ok != True on 5794 response -> both localFiles & chrome fail
        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_sample_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value={"ok": False, "error": "boom"}),
        ):
            facts = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29")
        self.assertEqual(facts["sourceStatus"]["localFiles"], "partial_error")
        self.assertEqual(facts["sourceStatus"]["chrome"], "partial_error")

        # Empty rootStatuses & missing chrome.status -> both partial_error (not ok)
        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_sample_dingtalk_resp()),
            patch.object(
                work_trace_bridge,
                "collect_local_traces",
                return_value={"ok": True, "warnings": ["files: RuntimeError"], "files": {"rootStatuses": {}}, "chrome": {}},
            ),
        ):
            facts2 = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29")
        self.assertEqual(facts2["sourceStatus"]["localFiles"], "partial_error")
        self.assertEqual(facts2["sourceStatus"]["chrome"], "partial_error")

        # Partial root error + ok root -> partial_error (usable=True, alert emitted)
        partial_local = _sample_local_resp()
        partial_local["files"]["rootStatuses"]["Downloads"] = "error:OSError"
        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=_sample_dingtalk_resp()),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=partial_local),
        ):
            facts3 = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29")
        self.assertEqual(facts3["sourceStatus"]["localFiles"], "partial_error")
        self.assertFalse(facts3["allExternalSourcesFailed"])
        self.assertTrue(any("本机电脑文件" in a for a in facts3["sourceAlerts"]))

    def test_l2_render_dingtalk_reply_defuses_and_preserves_alerts_and_footer_without_double_suffix(self):
        facts = {
            "startDate": "2026-12-29",
            "endDate": "2026-12-29",
            "summaryCounts": {},
            "sourceAlerts": ["⚠️ Chrome 浏览记录未读到：缺少 macOS 完全磁盘访问权限（FDA）"],
        }
        # Many short URLs that expand after defuse ("http://a.co" -> "[链接未外发]") + overly long relativePath
        noisy_reply = "完成工作：\n\n" + "\n".join(f"{i}、核对 https://a.cn/{i} 与 www.b.cn/{i} 细节说明" * 4 for i in range(1, 30))
        long_path = "Documents/01-工作/每日工作痕迹台账/2026-12/" + ("超长目录" * 70) + ".md"
        rendered = daily_work_trace.render_dingtalk_reply(
            facts,
            noisy_reply,
            archive_result={"ok": True, "relativePath": long_path},
        )
        self.assertLessEqual(len(rendered), daily_work_trace.DINGTALK_MAX_REPLY_CHARS)
        self.assertIn("⚠️ Chrome 浏览记录未读到：缺少 macOS 完全磁盘访问权限（FDA）", rendered)
        self.assertIn("📁 完整痕迹台账已归档本机：", rendered)
        self.assertEqual(rendered.count("日志草稿过长已精简"), 1)
        self.assertNotIn("https://", rendered)
        # Path capped at <= 220 chars
        footer_line = rendered.splitlines()[-1]
        self.assertLessEqual(len(footer_line.split("：", 1)[1]), 220)

    # ------------------------------------------------------------------
    # 10. M-1 Cross-bridge contract test directly against WT-1 real output structures
    # ------------------------------------------------------------------
    def test_m1_cross_bridge_contract_with_real_wt1_projections_and_handle_collect(self):
        repo_root = Path(__file__).resolve().parents[2]
        tools_mac = str(repo_root / "tools" / "mac")
        if tools_mac not in sys.path:
            sys.path.insert(0, tools_mac)
        dws_local_bridge = importlib.import_module("dws_local_bridge")
        work_trace_local_bridge = importlib.import_module("work_trace_local_bridge")

        # 1) Real WT-1 dws_local_bridge projections
        cal_item = dws_local_bridge._project_calendar_item({
            "id": "ev-1",
            "summary": "直饮机立项评审会",
            "start": {"dateTime": "2026-12-29T10:00:00+08:00"},
            "end": {"dateTime": "2026-12-29T11:00:00+08:00"},
        })
        rep_item = dws_local_bridge._project_report_item({
            "reportId": "rep-1",
            "templateName": "自品牌日报",
            "createTime": "2026-12-28T19:00:00+08:00",
            "summary": "已完成12月28日例行核查",
        })
        oa_item = dws_local_bridge._project_oa_item({
            "instanceId": "oa-99",
            "title": "广东仓补货审批单",
            "status": "COMPLETED",
            "result": "agree",
        })
        todo_item = dws_local_bridge._project_todo_item({
            "id": "td-1",
            "subject": "复核京准通预算",
            "done": False,
        })

        # 2) Real WT-1 work_trace_local_bridge.handle_collect on temp HOME with real file + real Chrome SQLite
        with tempfile.TemporaryDirectory() as fake_home_str:
            fake_home = Path(fake_home_str)
            docs_dir = fake_home / "Documents" / "01-工作"
            docs_dir.mkdir(parents=True)
            sample_md = docs_dir / "直饮机复盘.md"
            sample_md.write_text("# 直饮机复盘\n核心结论：大毛利率提升 2.1pp\n", encoding="utf-8")
            target_ts = datetime(2026, 12, 29, 15, 0, tzinfo=SHANGHAI).timestamp()
            os.utime(sample_md, (target_ts, target_ts))

            chrome_prof = fake_home / "Library" / "Application Support" / "Google" / "Chrome" / "Default"
            chrome_prof.mkdir(parents=True)
            hist_db = chrome_prof / "History"
            webkit_ts = int((target_ts + work_trace_local_bridge.WEBKIT_EPOCH_OFFSET_SECONDS) * 1_000_000)
            conn = sqlite3.connect(str(hist_db))
            try:
                conn.executescript(
                    """
                    CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT);
                    CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER);
                    CREATE TABLE downloads (id INTEGER PRIMARY KEY, target_path TEXT, current_path TEXT, start_time INTEGER, end_time INTEGER, received_bytes INTEGER, total_bytes INTEGER, state INTEGER);
                    CREATE TABLE downloads_url_chains (id INTEGER, chain_index INTEGER, url TEXT);
                    """
                )
                conn.execute("INSERT INTO urls VALUES (1, 'https://jdsz.jd.com/rank?skuId=888', '商智排行')")
                conn.execute("INSERT INTO visits VALUES (1, 1, ?, 180000000, 0)", (webkit_ts,))
                conn.execute(
                    "INSERT INTO downloads VALUES (1, ?, ?, ?, ?, 54321, 54321, 1)",
                    (str(fake_home / "Downloads" / "实测导出表.xlsx"), "", webkit_ts, webkit_ts),
                )
                conn.execute("INSERT INTO downloads_url_chains VALUES (1, 0, 'https://jdsz.jd.com/export')")
                conn.commit()
            finally:
                conn.close()

            with patch.dict(
                os.environ,
                {"TERUISI_WORK_TRACE_HOME": str(fake_home), "TERUISI_WORK_TRACE_DISABLE_SPOTLIGHT": "1"},
                clear=False,
            ):
                status_code, real_local_resp = work_trace_local_bridge.handle_collect({
                    "startDate": "2026-12-29",
                    "endDate": "2026-12-29",
                    "includeDocSnippets": False,
                    "budgetSeconds": 10,
                })
            self.assertEqual(status_code, 200)
            self.assertTrue(real_local_resp["ok"])

        real_dt_resp = {
            "ok": True,
            "command": "trace.dingtalk_daily",
            "result": {
                "startDate": "2026-12-29",
                "endDate": "2026-12-29",
                "sectionStatus": {"calendar": "ok", "recentReports": "ok", "oaSubmitted": "ok", "todos": "ok"},
                "warnings": [],
                "sentMessages": [],
                "chatFiles": [],
                "conversations": [],
                "projectGroupMessages": [],
                "driveRecent": {"edited": [], "viewed": []},
                "oa": {"submitted": [oa_item], "executed": []},
                "calendar": [cal_item],
                "todos": [todo_item],
                "recentReports": [rep_item],
            },
        }

        with (
            patch.object(daily_work_trace.dws_bridge, "call_readonly", return_value=real_dt_resp),
            patch.object(work_trace_bridge, "collect_local_traces", return_value=real_local_resp),
        ):
            facts = daily_work_trace.collect_work_traces(ADMIN, start_date="2026-12-29", end_date="2026-12-29")

        md = daily_work_trace.render_archive_markdown(facts, "完成工作：\n\n1、参加直饮机立项评审会并完成复盘文档（已完成）")
        # Verify ALL 3 previously mismatched cross-bridge fields render actual values
        self.assertIn("2026-12-29T10:00:00+08:00 ~ 2026-12-29T11:00:00+08:00", md)
        self.assertIn("2026-12-28T19:00:00+08:00", md)
        self.assertIn("实测导出表.xlsx（状态：completed，大小：54321 B）", md)
        self.assertIn("直饮机复盘.md", md)
        self.assertIn("商智排行", md)

    def test_snippet_warnings_do_not_falsely_mark_ok_files_unusable(self):
        files_raw = {
            "rootStatuses": {"Documents": "ok", "Downloads": "ok", "Desktop": "ok", "BusinessData": "ok"},
            "snippetsTruncated": True,
        }
        status, usable, detail = daily_work_trace._derive_files_status(
            files_raw,
            [
                "files: snippet_timeout:巨型报价表.pdf",
                "files: snippet_error:损坏表.xlsx:parse_failed",
                "files: snippet_budget_exhausted",
            ],
        )
        self.assertEqual(status, "ok")
        self.assertTrue(usable)
        self.assertEqual(detail, "")

        # Unknown rootStatuses value must not silently degrade to ok
        st2, us2, _ = daily_work_trace._derive_files_status(
            {"rootStatuses": {"Documents": "ok", "Downloads": "mystery_state"}},
            [],
        )
        self.assertEqual(st2, "partial_error")
        self.assertTrue(us2)

    def test_other_admin_cannot_morph_existing_schedule_into_daily_work_trace(self):
        # M-6: Use real persisted OTHER_ADMIN + real config file binding so we assert exact morph guard
        with patch.dict(os.environ, {"TERUISI_DINGTALK_CONFIG_PATH": str(self.config_file)}, clear=False):
            created = schedules.save(
                {
                    "name": "普通分析任务",
                    "prompt": "查昨日概览",
                    "executionMode": "open_analysis",
                    "cadence": "daily",
                    "hour": 9,
                    "minute": 0,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "staff-admin",
                    "senderId": "staff-admin",
                    "enabled": False,
                },
                ADMIN,
            )["item"]
            with self.assertRaises(AiError) as ctx:
                schedules.save(
                    {
                        "id": created["id"],
                        "expectedVersion": created["version"],
                        "name": "抢改成个人工作痕迹",
                        "prompt": "整理工作痕迹",
                        "executionMode": "daily_work_trace",
                        "cadence": "daily",
                        "hour": 8,
                        "minute": 45,
                        "day": 1,
                        "targetType": "person",
                        "targetId": "staff-other-admin",
                        "senderId": "staff-other-admin",
                        "enabled": False,
                    },
                    OTHER_ADMIN,
                )
            self.assertEqual(ctx.exception.status, 403)
            self.assertIn("不能将他人创建", str(ctx.exception))


