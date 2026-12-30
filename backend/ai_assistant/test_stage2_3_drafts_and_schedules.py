"""M9 Integration Tests: Stage 2/3 Action Drafts, HMAC Cross-Domain Dispatch & Deterministic Schedules."""
from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
from datetime import date, datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from django.db import IntegrityError
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from customer_service import views as cs_views
from finance import views as finance_views
from inventory import views as inventory_views
from inventory.models import InventoryWriteAuthority
from market import views as market_views
from netshop import views as netshop_views
from netshop.models import JztAutopilotConfig, NetshopExclusion
from workflow import autoimport_views as workflow_autoimport_views
from workflow import jzt_advice_views

from . import (
    action_drafts,
    dingtalk,
    dingtalk_schedules as schedules,
    dingtalk_settings,
    dingtalk_transport as platform,
    jzt_advice_push,
    models as m,
    pi_full_auto,
    pi_service,
    system_actions,
    tests as ai_tests,
)
from .pi_models import PiOperation, PiSession
from .policy import AiError, canonical
from .project_models import AiConfirmedActionDraft

SHANGHAI = ZoneInfo("Asia/Shanghai")
INTERNAL_SECRET = "m9-stage2-3-integration-hmac-secret-at-least-32-bytes"
SCOPED_OPERATOR_SCOPE = {"warehouses": [], "channels": [], "platforms": ["京东"]}


def _accepted_delivery(*args, before_send):
    before_send()
    return platform.validate_receipt({"processQueryKey": "synthetic-accepted-m9"})


class _FakeHttpResponse:
    def __init__(self, status: int, body_bytes: bytes) -> None:
        self.status = status
        self._buf = io.BytesIO(body_bytes)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _invoke_django_view(rf: RequestFactory, req, view_fn):
    from urllib.parse import urlsplit
    import urllib.error

    parsed = urlsplit(req.full_url)
    method = req.get_method().upper()
    headers = {k: v for k, v in req.header_items()}
    if method == "GET":
        target_path = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        django_req = rf.get(target_path, headers=headers)
    else:
        django_req = rf.post(
            parsed.path,
            data=req.data or b"{}",
            content_type="application/json",
            headers=headers,
        )
    resp = view_fn(django_req)
    if resp.status_code >= 400:
        raise urllib.error.HTTPError(
            req.full_url,
            resp.status_code,
            "HTTP Error",
            {},
            io.BytesIO(resp.content),
        )
    return _FakeHttpResponse(resp.status_code, resp.content)


def _route_to_django_view(rf: RequestFactory, view_fn):
    """Forward urllib.request.Request directly to a real Django view with verified HMAC headers."""
    def _opener(req, timeout=30):
        return _invoke_django_view(rf, req, view_fn)

    return _opener


def _route_map(rf: RequestFactory, routes: dict[tuple[str, str], object]):
    """Route `(METHOD, /api/...)` urllib requests to real Django views with full HMAC verification."""
    from urllib.parse import urlsplit

    def _opener(req, timeout=30):
        parsed = urlsplit(req.full_url)
        key = (req.get_method().upper(), parsed.path)
        view_fn = routes.get(key)
        if view_fn is None:
            raise AssertionError(f"Unexpected HMAC route: {key} ({req.full_url})")
        return _invoke_django_view(rf, req, view_fn)

    return _opener


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class Stage23DraftsAndHmacDispatchTests(TestCase):
    user = ai_tests.AiDomainTests.user

    def setUp(self):
        ai_tests.AiDomainTests.setUp(self)
        self.rf = RequestFactory()
        self.l1_admin = self.user("boss-m9@example.invalid", "admin", None)
        self.l2_operator = self.user("op-m9@example.invalid", "operator", None)
        InventoryWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": "11111111-1111-1111-1111-111111111111",
                "cutover_id": "m9-test-cutover",
                "migration_verify_run_id": "inventory-apply-00000000000000000000000000000000",
                "activated_at": timezone.now(),
            },
        )
        self.env_patch = patch.dict(
            "os.environ",
            {
                "TERUISI_DJANGO_INTERNAL_SECRET": INTERNAL_SECRET,
                "TERUISI_DJANGO_FINANCE_WRITER_BASE_URL": "http://127.0.0.1:8012",
                "TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL": "http://127.0.0.1:8052",
                "TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL": "http://127.0.0.1:8022",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_0104_constraint_allows_4_new_kinds_and_rejects_unknown(self):
        for kind in (
            "finance_workbook_import_draft",
            "replenishment_dispatch_draft",
            "netshop_exclusion_draft",
            "jzt_negative_keyword_draft",
        ):
            row = AiConfirmedActionDraft.objects.create(
                id=f"ck-{kind}",
                owner_email=self.l1_admin.email,
                action_kind=kind,
                title=kind,
                payload_json="{}",
                payload_digest="a" * 64,
            )
            self.assertEqual(row.action_kind, kind)
        with self.assertRaises(IntegrityError):
            AiConfirmedActionDraft.objects.create(
                id="ck-bad",
                owner_email=self.l1_admin.email,
                action_kind="unknown_future_draft_kind",
                title="bad",
                payload_json="{}",
                payload_digest="a" * 64,
            )

    def test_finance_workbook_import_draft_hmac_dispatch_via_confirm_code(self):
        raw_hash = "b" * 64
        draft = action_drafts.create_draft(
            {
                "actionKind": "finance_workbook_import_draft",
                "title": "钉盘财报导入确认：2026-10.xlsx",
                "summary": "预检通过",
                "sourceChannel": "dingtalk",
                "payload": {
                    "workbookKind": "monthly_finance",
                    "nodeId": "node-123",
                    "fileName": "2026-10.xlsx",
                    "rawFileHash": raw_hash,
                    "normalizedPayload": {"rawFileHash": raw_hash, "months": []},
                },
            },
            self.l1_admin,
        )["item"]
        self.assertEqual(len(draft["confirmCode"]), 4)
        self.assertTrue(all(ch in action_drafts._CONFIRM_ALPHABET for ch in draft["confirmCode"]))

        # Operator cannot create L1-admin finance draft
        with self.assertRaises(AiError) as deny:
            action_drafts.create_draft(
                {
                    "actionKind": "finance_workbook_import_draft",
                    "title": "越权财报",
                    "payload": {
                        "workbookKind": "monthly_finance",
                        "nodeId": "node-1",
                        "rawFileHash": raw_hash,
                    },
                },
                self.l2_operator,
            )
        self.assertEqual(deny.exception.status, 403)

        # Verify HMAC dispatch reaches real finance_views.drive_ingest_confirm & verify_principal succeeds
        expected_resp = {
            "ok": True,
            "workbookKind": "monthly_finance",
            "status": "imported",
            "rawFileHash": raw_hash,
        }
        with patch("finance.drive_ingest.confirm_drive_import", return_value=expected_resp) as mock_confirm, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_to_django_view(self.rf, finance_views.drive_ingest_confirm)) as mock_open:
            res = action_drafts.confirm_by_code(draft["confirmCode"], self.l1_admin)

        self.assertEqual(res["item"]["status"], "executed")
        self.assertEqual(res["item"]["receipt"]["channel"], "domain_writer_hmac")
        self.assertEqual(res["item"]["receipt"]["result"]["status"], "imported")
        mock_confirm.assert_called_once()
        sent_req = mock_open.call_args.args[0]
        self.assertEqual(sent_req.full_url, "http://127.0.0.1:8012/api/finance/drive-ingest/confirm")
        req_headers = {k.lower(): v for k, v in sent_req.header_items()}
        self.assertEqual(req_headers["x-teruisi-content-sha256"], hashlib.sha256(sent_req.data).hexdigest())
        self.assertTrue(req_headers["x-teruisi-signature"].startswith("v1="))

        # Idempotent replay on second confirm
        replayed = action_drafts.confirm_by_code(draft["confirmCode"], self.l1_admin)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(mock_confirm.call_count, 1)

    def test_replenishment_dispatch_draft_hmac_dispatch_to_inventory_writer(self):
        sha = "c" * 64
        draft = action_drafts.create_draft(
            {
                "actionKind": "replenishment_dispatch_draft",
                "title": "09:15 备货派单确认",
                "payload": {
                    "asOfDate": "2026-12-23",
                    "items": [{"skuCode": "SKU-1", "productCode": "P-1", "plannedQuantity": 10}],
                    "payloadSha256": sha,
                    "expectedSha256": sha,
                    "dryRun": True,
                },
            },
            self.l2_operator,
        )["item"]

        mock_reply = {"ok": True, "dryRun": True, "committedCount": 1, "planIds": ["plan-1"]}
        with patch("inventory.views.commit_confirmed_dispatch_plans", return_value=mock_reply) as mock_commit, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_to_django_view(self.rf, inventory_views.replenishment_dispatch_confirm)) as mock_open:
            res = action_drafts.confirm_by_code(draft["confirmCode"], self.l2_operator)

        self.assertEqual(res["item"]["status"], "executed")
        self.assertEqual(res["item"]["receipt"]["result"]["committedCount"], 1)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8052/api/inventory/replenishment/dispatch-confirm")
        mock_commit.assert_called_once()

    def test_netshop_exclusion_draft_hmac_dispatch_and_aov_spike_rejected(self):
        # AOV spike trigger must be rejected right at draft creation
        with self.assertRaises(AiError) as bad:
            action_drafts.create_draft(
                {
                    "actionKind": "netshop_exclusion_draft",
                    "title": "禁止客单突刺剔除",
                    "payload": {
                        "platform": "京东",
                        "shopName": "志高商用设备旗舰店",
                        "businessDate": "2026-12-22",
                        "codeType": "sku",
                        "code": "1001",
                        "triggerSource": "aov_spike",
                    },
                },
                self.l1_admin,
            )
        self.assertEqual(bad.exception.status, 422)

        draft = action_drafts.create_draft(
            {
                "actionKind": "netshop_exclusion_draft",
                "title": "刷刷仓异常剔除确认",
                "payload": {
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "businessDate": "2026-12-22",
                    "codeType": "sku",
                    "code": "1001",
                    "salesDeductCents": 50000,
                    "qtyDeduct": 2,
                    "triggerSource": "brush_warehouse",
                    "note": "刷刷仓测试",
                },
            },
            self.l1_admin,
        )["item"]

        with patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_to_django_view(self.rf, netshop_views.exclusions_confirm)) as mock_open:
            res = action_drafts.confirm_by_code(draft["confirmCode"], self.l1_admin)

        self.assertEqual(res["item"]["status"], "executed")
        self.assertEqual(res["item"]["receipt"]["result"]["status"], "applied")
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8022/api/netshop/exclusions/confirm")
        excl = NetshopExclusion.objects.get(draft_id=draft["id"])
        self.assertEqual(excl.status, "applied")
        self.assertEqual(excl.sales_deduct_cents, 50000)

    def test_jzt_negative_keyword_draft_hmac_dispatch_and_tamper_rejected(self):
        JztAutopilotConfig.objects.create(
            shop_name="志高商用设备旗舰店",
            account_id="acc-701455",
            dry_run=True,
            enabled=True,
        )
        draft = action_drafts.create_draft(
            {
                "actionKind": "jzt_negative_keyword_draft",
                "title": "京准通否词工单：志高商用设备旗舰店",
                "payload": {
                    "action": "confirm_negative_draft",
                    "shopName": "志高商用设备旗舰店",
                    "items": [
                        {
                            "campaign_id": "cmp-1",
                            "adgroup_id": "ag-1",
                            "words": [{"word": "家用迷你小配件", "match": "exact"}],
                            "reason": "成熟期0单",
                        }
                    ],
                },
            },
            self.l1_admin,
        )["item"]

        # Tampering payload_json in DB must fail SHA-256 verification before dispatch
        AiConfirmedActionDraft.objects.filter(pk=draft["id"]).update(
            payload_json=canonical({"action": "reset_fuse", "shopName": "志高商用设备旗舰店"})
        )
        with self.assertRaises(AiError) as tampered:
            action_drafts.confirm_by_code(draft["confirmCode"], self.l1_admin)
        self.assertEqual(tampered.exception.code, "digest_mismatch")

        # Restore valid payload and confirm via mocked netshop jzt_confirm
        AiConfirmedActionDraft.objects.filter(pk=draft["id"]).update(
            payload_json=canonical(draft["payload"])
        )
        mock_jzt_reply = {"ok": True, "action": "confirm_negative_draft", "status": "open"}
        with patch("netshop.jzt_autopilot.confirm_jzt_action", return_value=mock_jzt_reply) as mock_jzt, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_to_django_view(self.rf, netshop_views.jzt_confirm)) as mock_open:
            res = action_drafts.confirm_by_code(draft["confirmCode"], self.l1_admin)

        self.assertEqual(res["item"]["status"], "executed")
        self.assertEqual(res["item"]["receipt"]["result"]["status"], "open")
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8022/api/netshop/jzt/confirm")
        mock_jzt.assert_called_once()

    def test_scoped_operator_rejected_and_confirm_code_prioritizes_active_draft(self):
        scoped_op = self.user("scoped-op@example.invalid", "operator", SCOPED_OPERATOR_SCOPE)
        excl_payload = {
            "platform": "京东",
            "shopName": "志高商用设备旗舰店",
            "businessDate": "2026-12-22",
            "codeType": "sku",
            "code": "1001",
            "salesDeductCents": 1000,
            "qtyDeduct": 1,
            "triggerSource": "brush_warehouse",
        }
        jzt_payload = {
            "action": "confirm_negative_draft",
            "shopName": "志高商用设备旗舰店",
            "items": [{"campaign_id": "c1", "adgroup_id": "a1", "words": [{"word": "玩具", "match": "exact"}]}],
        }
        disp_payload = {
            "asOfDate": "2026-12-23",
            "items": [{"skuCode": "SKU-1", "productCode": "P-1", "plannedQuantity": 5}],
            "payloadSha256": "d" * 64,
            "expectedSha256": "d" * 64,
            "dryRun": True,
        }

        for kind, title, payload in (
            ("netshop_exclusion_draft", "越权剔除", excl_payload),
            ("jzt_negative_keyword_draft", "越权否词", jzt_payload),
            ("replenishment_dispatch_draft", "越权派单", disp_payload),
        ):
            with self.assertRaises(AiError) as deny_create:
                action_drafts.create_draft(
                    {"actionKind": kind, "title": title, "payload": payload},
                    scoped_op,
                )
            self.assertEqual(deny_create.exception.status, 403)

            with self.assertRaises(AiError) as deny_dispatch:
                system_actions.dispatch_confirmed_domain_action(
                    kind,
                    payload,
                    "a" * 64,
                    scoped_op,
                    draft_id="draft-scoped",
                )
            self.assertEqual(deny_dispatch.exception.status, 403)

        # Direct system_actions entrypoints reject scoped operator before any HTTP call
        with self.assertRaises(AiError) as deny_jzt:
            system_actions.run_jzt_patrol({"asOf": "2026-12-23"}, scoped_op)
        self.assertEqual(deny_jzt.exception.status, 403)

        with self.assertRaises(AiError) as deny_inv:
            system_actions.fetch_replenishment_summary({"asOfDate": "2026-12-23"}, scoped_op)
        self.assertEqual(deny_inv.exception.status, 403)

        with self.assertRaises(AiError) as deny_weekly:
            system_actions.run_netshop_weekly_report({}, scoped_op)
        self.assertEqual(deny_weekly.exception.status, 403)

        # confirm_by_code / reject_by_code must prioritize status="draft" over older non-draft row with same code
        active_draft = action_drafts.create_draft(
            {"actionKind": "netshop_exclusion_draft", "title": "新活跃草稿", "payload": excl_payload},
            self.l1_admin,
        )["item"]
        shared_code = active_draft["confirmCode"]
        now = timezone.now()
        # Insert an executed row with a NEWER created_at sharing the same code to verify status="draft" priority
        AiConfirmedActionDraft.objects.create(
            id="older-executed-same-code",
            owner_email=self.l1_admin.email.lower(),
            action_kind="netshop_exclusion_draft",
            title="已执行旧单",
            payload_json=canonical(excl_payload),
            payload_digest="e" * 64,
            confirm_code=shared_code,
            status="executed",
            created_at=now + timedelta(seconds=5),
            updated_at=now + timedelta(seconds=5),
        )
        rejected = action_drafts.reject_by_code(shared_code, self.l1_admin, reason="优先命中活跃草稿")
        self.assertEqual(rejected["item"]["id"], active_draft["id"])
        self.assertEqual(rejected["item"]["status"], "rejected")

        # Now active draft is gone; looking up the code falls back to the remaining non-draft row cleanly
        replayed = action_drafts.confirm_by_code(shared_code, self.l1_admin)
        self.assertEqual(replayed["item"]["id"], "older-executed-same-code")
        self.assertTrue(replayed["replayed"])

    def test_dingtalk_group_mention_confirm_unscoped_operator_and_reconciliation_attachments(self):
        boss2 = self.user("boss2-m9@example.invalid", "admin", None)
        scoped_op = self.user("scoped-m9@example.invalid", "operator", SCOPED_OPERATOR_SCOPE)
        cfg = {
            "version": 1,
            "enabled": True,
            "profile": "corp:operator",
            "corpId": "corp",
            "unifiedAppId": "app",
            "robotCode": "robot",
            "robotName": "志高助手",
            "groups": [{"id": "grp-test", "name": "测试群聊"}],
            "bindings": [
                {"senderId": "boss1", "ownerEmail": self.l1_admin.email, "role": "admin", "scope": None},
                {"senderId": "boss2", "ownerEmail": boss2.email, "role": "admin", "scope": None},
                {"senderId": "op1", "ownerEmail": self.l2_operator.email, "role": "operator", "scope": None},
                {"senderId": "op-scoped", "ownerEmail": scoped_op.email, "role": "operator", "scope": SCOPED_OPERATOR_SCOPE},
            ],
        }
        dingtalk_settings.initialize(cfg)
        reader = lambda: dingtalk_settings.effective(cfg)
        group_session = Mock(conversation_type="2", external_conversation_id="grp-test")

        # 1) _is_confirm_shortcut strips @志高助手 / full-width ＠ mentions and \u2005
        self.assertTrue(dingtalk._is_confirm_shortcut("@志高助手 确认 ABCD"))
        self.assertTrue(dingtalk._is_confirm_shortcut("＠志高助手\u2005确认 abcd"))
        self.assertTrue(dingtalk._is_confirm_shortcut("@志高助手 取消 ABCD 稍后再发"))

        # 2) Schedule-created replenishment draft owned by boss1 can be confirmed by unscoped operator in group
        sha = "9" * 64
        inv_draft = action_drafts.create_draft(
            {
                "actionKind": "replenishment_dispatch_draft",
                "title": "09:15 群内备货派单",
                "sourceChannel": "dingtalk",
                "payload": {
                    "asOfDate": "2026-12-23",
                    "items": [{"skuCode": "SKU-88", "productCode": "P-88", "plannedQuantity": 12}],
                    "payloadSha256": sha,
                    "expectedSha256": sha,
                    "dryRun": True,
                },
            },
            self.l1_admin,
        )["item"]

        # Bind inv_draft to an approved group scheduled run in grp-test
        inv_sched = m.AiDingTalkSchedule.objects.create(
            id="sched-inv-grp-test",
            owner_email=self.l1_admin.email.lower(),
            name="09:15 群内备货派单",
            prompt="执行备货汇总",
            execution_mode="inventory_replenishment_summary",
            cadence="daily",
            hour=9,
            minute=15,
            day=1,
            target_type="group",
            target_id="grp-test",
            sender_id="boss1",
            enabled=True,
        )
        m.AiDingTalkScheduleRun.objects.create(
            id="run-inv-grp-test",
            schedule=inv_sched,
            schedule_version=1,
            scheduled_at=timezone.now(),
            status="sent",
            facts_json=canonical({"draftId": inv_draft["id"]}),
        )

        # Scoped operator is rejected at shortcut gate
        scoped_reply, scoped_dlv = dingtalk._handle_confirm_shortcut(
            f"@志高助手 确认 {inv_draft['confirmCode']}",
            scoped_op,
            reader,
            session=group_session,
        )
        self.assertIn("无数据范围限制", scoped_reply)
        self.assertEqual(scoped_dlv, [])

        mock_inv_reply = {"ok": True, "dryRun": True, "committedCount": 1, "planIds": ["plan-88"]}
        with patch("inventory.views.commit_confirmed_dispatch_plans", return_value=mock_inv_reply), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_to_django_view(self.rf, inventory_views.replenishment_dispatch_confirm)):
            op_reply, op_dlv = dingtalk._handle_confirm_shortcut(
                f"@志高助手\u2005确认 {inv_draft['confirmCode']}",
                self.l2_operator,
                reader,
                session=group_session,
            )
        self.assertIn("已确认并执行", op_reply)
        self.assertIn(self.l2_operator.email, op_reply)
        self.assertEqual(op_dlv, [])
        saved_inv = AiConfirmedActionDraft.objects.get(pk=inv_draft["id"])
        self.assertEqual(saved_inv.status, "executed")
        self.assertEqual(json.loads(saved_inv.receipt_json)["confirmedBy"], self.l2_operator.email)

        # 3) Finance L1 draft created by boss1: unscoped operator is denied 403, sibling unscoped admin boss2 succeeds
        #    and reconciliation Base64 .xlsx workbooks are saved as attachments & stripped from receipt_json!
        raw_hash = "8" * 64
        fin_draft = action_drafts.create_draft(
            {
                "actionKind": "finance_workbook_import_draft",
                "title": "钉盘11月财报导入",
                "sourceChannel": "dingtalk",
                "payload": {
                    "workbookKind": "monthly_finance",
                    "nodeId": "node-fin-11",
                    "fileName": "2026-11.xlsx",
                    "rawFileHash": raw_hash,
                    "normalizedPayload": {"rawFileHash": raw_hash, "months": []},
                },
            },
            self.l1_admin,
        )["item"]

        fin_sched = m.AiDingTalkSchedule.objects.create(
            id="sched-fin-grp-test",
            owner_email=self.l1_admin.email.lower(),
            name="钉盘财报轮询",
            prompt="执行财报轮询",
            execution_mode="finance_drive_poll",
            cadence="daily",
            hour=10,
            minute=0,
            day=1,
            target_type="group",
            target_id="grp-test",
            sender_id="boss1",
            enabled=True,
        )
        m.AiDingTalkScheduleRun.objects.create(
            id="run-fin-grp-test",
            schedule=fin_sched,
            schedule_version=1,
            scheduled_at=timezone.now(),
            status="sent",
            facts_json=canonical({"createdDraftIds": [fin_draft["id"]]}),
        )

        op_fin_reply, _ = dingtalk._handle_confirm_shortcut(
            f"@志高助手 确认 {fin_draft['confirmCode']}",
            self.l2_operator,
            reader,
            session=group_session,
        )
        self.assertIn("执行未完成", op_fin_reply)
        self.assertTrue(op_fin_reply.startswith("⚠️ "))
        self.assertEqual(AiConfirmedActionDraft.objects.get(pk=fin_draft["id"]).status, "draft")

        fake_xlsx_bytes = b"PK\x03\x04fake-reconciliation-workbook-bytes"
        fake_xlsx_b64 = base64.b64encode(fake_xlsx_bytes).decode("ascii")
        fin_resp = {
            "ok": True,
            "workbookKind": "monthly_finance",
            "status": "imported",
            "rawFileHash": raw_hash,
            "reconciliations": [
                {
                    "month": "2026-11",
                    "fileName": "财报核销表-2026-11.xlsx",
                    "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "sha256": hashlib.sha256(fake_xlsx_bytes).hexdigest(),
                    "contentBase64": fake_xlsx_b64,
                }
            ],
        }
        with patch("finance.drive_ingest.confirm_drive_import", return_value=fin_resp), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_to_django_view(self.rf, finance_views.drive_ingest_confirm)):
            boss2_reply, boss2_dlv = dingtalk._handle_confirm_shortcut(
                f"@志高助手 确认 {fin_draft['confirmCode']}",
                boss2,
                reader,
                session=group_session,
            )

        self.assertIn("已确认并执行", boss2_reply)
        self.assertIn("财报核销表-2026-11.xlsx", boss2_reply)
        self.assertEqual(len(boss2_dlv), 1)
        self.assertEqual(boss2_dlv[0]["fileName"], "财报核销表-2026-11.xlsx")
        loaded_meta, loaded_bytes = action_drafts.load_generated_file(boss2_dlv[0]["fileId"], boss2)
        loaded_name = loaded_meta["fileName"]
        self.assertEqual(loaded_bytes, fake_xlsx_bytes)
        self.assertEqual(loaded_name, "财报核销表-2026-11.xlsx")

        saved_fin = AiConfirmedActionDraft.objects.get(pk=fin_draft["id"])
        self.assertEqual(saved_fin.status, "executed")
        self.assertNotIn("contentBase64", saved_fin.receipt_json)
        self.assertNotIn(fake_xlsx_b64, saved_fin.receipt_json)
        fin_receipt = json.loads(saved_fin.receipt_json)
        self.assertEqual(fin_receipt["confirmedBy"], boss2.email)
        self.assertEqual(fin_receipt["result"]["reconciliations"][0]["generatedFileId"], boss2_dlv[0]["fileId"])

    def test_p0_4_pi_full_auto_rejects_domain_dispatch_and_manual_draft_kinds(self):
        sess_res = pi_service.create_session(
            {"clientRequestId": "req-p04-1", "engine": "codex", "executionAuthorization": "full_auto"},
            self.l1_admin,
        )
        session = PiSession.objects.get(pk=sess_res["session"]["id"])
        op_fa = PiOperation.objects.create(
            id="pi-op-p04-fa",
            session=session,
            client_request_id="c-p04-fa",
            request_digest="a" * 64,
            status="succeeded",
            epoch=1,
            generation=1,
            seq=1,
            actor_role="admin",
            scope_json="null",
            payload_json=json.dumps({"engine": "codex", "message": "bypass test", "fullAuto": True}),
        )
        forbidden_kinds = sorted(action_drafts.DOMAIN_DISPATCH_KINDS) + [
            "jd_promotion_adjustment_draft",
            "replenishment_draft",
        ]
        for kind in forbidden_kinds:
            self.assertNotIn(kind, pi_full_auto.FULL_AUTO_ALLOWED_DRAFT_KINDS)
            with patch("ai_assistant.action_drafts.dispatch_action_payload") as mock_dispatch:
                with self.assertRaises(AiError) as denied:
                    pi_full_auto.run_command(
                        pi_full_auto.DINGTALK_DRAFT_TOOL_NAME,
                        {"actionKind": kind, "title": f"禁止直通-{kind}", "payload": {}},
                        op_fa,
                        self.l1_admin,
                        f"req-p04-{kind}",
                    )
                mock_dispatch.assert_not_called()
            self.assertEqual(denied.exception.status, 403)
            self.assertTrue(getattr(denied.exception, "pre_dispatch", False))

    def test_p0_5_atomic_confirm_reject_locks_and_web_and_cross_group_authorization(self):
        boss2 = self.user("boss2-p05@example.invalid", "admin", None)
        cfg = {
            "version": 1,
            "enabled": True,
            "profile": "corp:operator",
            "corpId": "corp",
            "unifiedAppId": "app",
            "robotCode": "robot",
            "robotName": "志高助手",
            "groups": [
                {"id": "grp-a", "name": "测试群聊"},
                {"id": "grp-b", "name": "测试群B"},
            ],
            "bindings": [
                {"senderId": "boss1", "ownerEmail": self.l1_admin.email, "role": "admin", "scope": None},
                {"senderId": "boss2", "ownerEmail": boss2.email, "role": "admin", "scope": None},
                {"senderId": "op1", "ownerEmail": self.l2_operator.email, "role": "operator", "scope": None},
            ],
        }
        dingtalk_settings.initialize(cfg)
        reader = lambda: dingtalk_settings.effective(cfg)

        sha = "7" * 64
        draft = action_drafts.create_draft(
            {
                "actionKind": "replenishment_dispatch_draft",
                "title": "P0-5 非定时群草稿",
                "sourceChannel": "dingtalk",
                "payload": {
                    "asOfDate": "2026-12-23",
                    "items": [{"skuCode": "SKU-5", "productCode": "P-5", "plannedQuantity": 5}],
                    "payloadSha256": sha,
                    "expectedSha256": sha,
                    "dryRun": True,
                },
            },
            self.l1_admin,
        )["item"]

        # 1) Web non-owner call (empty conversation_type/conversation_id) must be blocked via authorize_owner (404)
        with self.assertRaises(AiError) as web_deny:
            action_drafts.confirm_and_execute(
                {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
                self.l2_operator,
            )
        self.assertEqual(web_deny.exception.status, 404)
        with self.assertRaises(AiError) as web_rej_deny:
            action_drafts.reject_draft(
                {"action": "reject", "id": draft["id"], "reason": "越权取消"},
                boss2,
            )
        self.assertEqual(web_rej_deny.exception.status, 404)

        # 2) Non-scheduled dingtalk draft without source_conversation_id cannot be confirmed by another user in group B
        with self.assertRaises(AiError) as non_sched_deny:
            action_drafts.confirm_and_execute(
                {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
                boss2,
                config_reader=reader,
                conversation_type="2",
                conversation_id="grp-b",
            )
        self.assertEqual(non_sched_deny.exception.status, 403)

        # 3) Bind draft to grp-a schedule run -> grp-b confirmation must still be blocked with 403
        sched_a = m.AiDingTalkSchedule.objects.create(
            id="sched-p05-grp-a",
            owner_email=self.l1_admin.email.lower(),
            name="A群备货",
            prompt="执行备货汇总",
            execution_mode="inventory_replenishment_summary",
            cadence="daily",
            hour=9,
            minute=15,
            day=1,
            target_type="group",
            target_id="grp-a",
            sender_id="boss1",
            enabled=True,
        )
        m.AiDingTalkScheduleRun.objects.create(
            id="run-p05-grp-a",
            schedule=sched_a,
            schedule_version=1,
            scheduled_at=timezone.now(),
            status="sent",
            facts_json=canonical({"draftId": draft["id"]}),
        )
        with self.assertRaises(AiError) as cross_grp_deny:
            action_drafts.confirm_and_execute(
                {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
                boss2,
                config_reader=reader,
                conversation_type="2",
                conversation_id="grp-b",
            )
        self.assertEqual(cross_grp_deny.exception.status, 403)

        # 4) Concurrent double-confirm & rejecting an in-flight "confirmed" draft must be blocked with 409
        seen_in_flight_errors: list[int] = []

        def _dispatch_during_in_flight(*args, **kwargs):
            # While first confirm holds status="confirmed", a second one only looks up the result
            # (never runs it again) and says it cannot tell yet.
            with patch("ai_assistant.action_outcomes._query_receipts", return_value={}), \
                    self.assertRaises(AiError) as dup_err:
                action_drafts.confirm_and_execute(
                    {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
                    self.l1_admin,
                )
            seen_in_flight_errors.append(dup_err.exception.status)
            # And reject_draft must NOT overwrite an in-flight confirmed draft
            with self.assertRaises(AiError) as rej_err:
                action_drafts.reject_draft(
                    {"action": "reject", "id": draft["id"], "reason": "并发取消"},
                    self.l1_admin,
                )
            seen_in_flight_errors.append(rej_err.exception.status)
            return ({"channel": "domain_writer_hmac", "actionKind": "replenishment_dispatch_draft", "result": {"ok": True}}, None)

        with patch("ai_assistant.action_drafts.dispatch_action_payload", side_effect=_dispatch_during_in_flight) as mock_disp:
            done = action_drafts.confirm_and_execute(
                {"action": "confirm", "id": draft["id"], "expectedDigest": draft["payloadDigest"]},
                self.l1_admin,
            )
        self.assertEqual(mock_disp.call_count, 1)
        self.assertEqual(seen_in_flight_errors, [503, 409])
        self.assertEqual(done["item"]["status"], "executed")

        # 5) Atomic race where row transitions to confirmed between initial check and UPDATE -> 409 conflict
        race_draft = action_drafts.create_draft(
            {
                "actionKind": "replenishment_dispatch_draft",
                "title": "P0-5 并发竞态草稿",
                "payload": {
                    "asOfDate": "2026-12-23",
                    "items": [{"skuCode": "SKU-6", "productCode": "P-6", "plannedQuantity": 6}],
                    "payloadSha256": sha,
                    "expectedSha256": sha,
                    "dryRun": True,
                },
            },
            self.l1_admin,
        )["item"]
        orig_filter = AiConfirmedActionDraft.objects.filter

        def _simulate_lost_race(*args, **kwargs):
            if kwargs.get("status") == "draft" and kwargs.get("id") == race_draft["id"]:
                orig_filter(id=race_draft["id"]).update(status="confirmed")
            return orig_filter(*args, **kwargs)

        with patch.object(AiConfirmedActionDraft.objects, "filter", side_effect=_simulate_lost_race):
            with self.assertRaises(AiError) as race_err:
                action_drafts.confirm_and_execute(
                    {"action": "confirm", "id": race_draft["id"], "expectedDigest": race_draft["payloadDigest"]},
                    self.l1_admin,
                )
        self.assertEqual(race_err.exception.status, 409)
        self.assertEqual(race_err.exception.code, "conflict")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class Stage23DeterministicSchedulesTests(TestCase):
    user = ai_tests.AiDomainTests.user

    def setUp(self):
        ai_tests.AiDomainTests.setUp(self)
        self.rf = RequestFactory()
        self.l1_admin = self.user("sched-admin@example.invalid", "admin", None)
        InventoryWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": "11111111-1111-1111-1111-111111111111",
                "cutover_id": "m9-test-cutover",
                "migration_verify_run_id": "inventory-apply-00000000000000000000000000000000",
                "activated_at": timezone.now(),
            },
        )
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
                {"senderId": "boss", "ownerEmail": self.l1_admin.email, "role": "admin", "scope": None},
            ],
        }
        dingtalk_settings.initialize(self.config)
        self.env_patch = patch.dict(
            "os.environ",
            {
                "TERUISI_DJANGO_INTERNAL_SECRET": INTERNAL_SECRET,
                "TERUISI_DJANGO_WORKFLOW_WRITER_BASE_URL": "http://127.0.0.1:8062",
                "TERUISI_DJANGO_MARKET_READER_BASE_URL": "http://127.0.0.1:8031",
                "TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL": "http://127.0.0.1:8071",
                "TERUISI_DJANGO_FINANCE_WRITER_BASE_URL": "http://127.0.0.1:8012",
                "TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL": "http://127.0.0.1:8052",
                "TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL": "http://127.0.0.1:8022",
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _create_and_queue(self, mode: str, *, hour: int = 9, minute: int = 0):
        item = schedules.save(
            {
                "name": f"任务-{mode}",
                "prompt": f"执行 {mode}",
                "executionMode": mode,
                "cadence": "daily",
                "hour": hour,
                "minute": minute,
                "day": 1,
                "targetType": "group",
                "targetId": "group",
                "senderId": "boss",
                "enabled": True,
            },
            self.l1_admin,
        )["item"]
        queued = schedules.run_now({"id": item["id"], "expectedVersion": item["version"]}, self.l1_admin)
        return item, queued

    def test_save_rejects_invalid_execution_mode_and_accepts_all_9_modes(self):
        with self.assertRaises(AiError):
            schedules.save(
                {
                    "name": "非法模式",
                    "prompt": "x",
                    "executionMode": "unknown_mode",
                    "cadence": "daily",
                    "hour": 9,
                    "minute": 0,
                    "day": 1,
                    "targetType": "group",
                    "targetId": "group",
                    "senderId": "boss",
                    "enabled": True,
                },
                self.l1_admin,
            )
        for idx, mode in enumerate(schedules.DETERMINISTIC_EXECUTION_MODES):
            item = schedules.save(
                {
                    "name": f"模式-{idx}",
                    "prompt": f"提示-{mode}",
                    "executionMode": mode,
                    "cadence": "daily",
                    "hour": 8,
                    "minute": idx,
                    "day": 1,
                    "targetType": "group",
                    "targetId": "group",
                    "senderId": "boss",
                    "enabled": False,
                },
                self.l1_admin,
            )["item"]
            self.assertEqual(item["executionMode"], mode)

    def test_rule_75_deterministic_schedule_group_and_robot_enforcement(self):
        # 1) Reject targetType="person" DM fallback
        with self.assertRaises(AiError) as deny_person:
            schedules.save(
                {
                    "name": "违规单聊巡检",
                    "prompt": "执行对账",
                    "executionMode": "ops_daily_gap_reconcile",
                    "cadence": "daily",
                    "hour": 12,
                    "minute": 30,
                    "day": 1,
                    "targetType": "person",
                    "targetId": "boss",
                    "senderId": "boss",
                    "enabled": True,
                },
                self.l1_admin,
            )
        self.assertEqual(deny_person.exception.status, 403)

        # 2) Reject unapproved group name ("运营群")
        unapproved_cfg = {
            **self.config,
            "groups": [{"id": "group", "name": "测试群聊"}, {"id": "other-grp", "name": "运营群"}],
        }
        dingtalk_settings.initialize(unapproved_cfg)
        with self.assertRaises(AiError) as deny_group:
            schedules.save(
                {
                    "name": "违规未批准群",
                    "prompt": "执行对账",
                    "executionMode": "ops_jackyun_link_check",
                    "cadence": "daily",
                    "hour": 0,
                    "minute": 45,
                    "day": 1,
                    "targetType": "group",
                    "targetId": "other-grp",
                    "senderId": "boss",
                    "enabled": True,
                },
                self.l1_admin,
            )
        self.assertEqual(deny_group.exception.status, 403)

        # 3) Create valid schedule on "测试群聊", then mutate robotName before step() -> live() denies 403
        dingtalk_settings.initialize(self.config)
        _, queued = self._create_and_queue("ops_daily_gap_reconcile", hour=12, minute=30)
        tampered_cfg = {**self.config, "robotName": "错误机器人"}
        sender = Mock(side_effect=_accepted_delivery)
        schedules.step(lambda: tampered_cfg, sender)
        sender.assert_not_called()
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=queued["id"]).status, "denied")

    def test_no_in_process_cross_domain_imports_in_schedules_or_actions(self):
        forbidden_roots = {"workflow", "market", "netshop", "customer_service", "finance", "inventory"}
        base_dir = Path(__file__).resolve().parent
        for fname in ("dingtalk_schedules.py", "system_actions.py"):
            tree = ast.parse((base_dir / fname).read_text(encoding="utf-8"), filename=fname)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotIn(alias.name.split(".")[0], forbidden_roots, f"{fname} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotIn(node.module.split(".")[0], forbidden_roots, f"{fname} imports from {node.module}")

    def test_ops_gap_jackyun_links_and_benchmark_sentinel(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        routes = {
            ("POST", "/api/workflow/ops-checks/gap"): workflow_autoimport_views.ops_checks_gap,
            ("POST", "/api/workflow/ops-checks/jackyun-links"): workflow_autoimport_views.ops_checks_jackyun_links,
            ("GET", "/api/market/benchmark-groups"): market_views.benchmark_groups,
        }

        # 1) ops_daily_gap_reconcile via HMAC HTTP: no gap -> daily check still sent, then gap -> sent
        _, q1 = self._create_and_queue("ops_daily_gap_reconcile", hour=12, minute=30)
        sender = Mock(side_effect=_accepted_delivery)
        with patch("workflow.autoimport_daily_gap.run_daily_gap_reconcile", return_value={"date": "2026-12-23", "status": "ok_no_gap", "shouldNotify": False, "gapDigest": "ok", "counts": {"missing": 0}, "digestText": "", "dailyText": "【每日数据检查】昨天的数据应到 24 项，已到 24 项，没有缺的。"}), \
                patch("workflow.autoimport_daily_gap.ack_daily_gap_digest") as mock_ack_none, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertIn("没有缺的", sender.call_args.args[1])
        self.assertEqual(mock_open.call_count, 1)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8062/api/workflow/ops-checks/gap")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q1["id"]).status, "sent")
        mock_ack_none.assert_not_called()

        _, q2 = self._create_and_queue("ops_daily_gap_reconcile", hour=12, minute=31)
        with patch("workflow.autoimport_daily_gap.run_daily_gap_reconcile", return_value={"date": "2026-12-23", "status": "gaps_found", "shouldNotify": True, "gapDigest": "abc123", "counts": {"missing": 1}, "digestText": "【12:30 自动导入日对账】真缺失 1 项"}), \
                patch("workflow.autoimport_daily_gap.ack_daily_gap_digest", return_value={"ok": True, "gapDigest": "abc123"}) as mock_ack_gap, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_gap_calls:
            schedules.step(reader, sender)
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q2["id"]).status, "sent")
        self.assertIn("真缺失", sender.call_args.args[1])
        # Verify two-phase digest fencing: pre-send commitDigest=False/dryRun=True, post-send ackDigest/commitDigest=True
        self.assertEqual(mock_gap_calls.call_count, 2)
        first_gap_body = json.loads(mock_gap_calls.call_args_list[0].args[0].data.decode("utf-8"))
        second_gap_body = json.loads(mock_gap_calls.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertIs(first_gap_body["commitDigest"], False)
        self.assertIs(first_gap_body["dryRun"], True)
        self.assertIs(second_gap_body["commitDigest"], True)
        self.assertEqual(second_gap_body["ackDigest"], "abc123")
        mock_ack_gap.assert_called_once()

        # Delivery failure must NEVER commit digest!
        _, q_fail = self._create_and_queue("ops_daily_gap_reconcile", hour=12, minute=32)
        failing_sender = Mock(side_effect=RuntimeError("dingtalk webhook timeout"))
        with patch("workflow.autoimport_daily_gap.run_daily_gap_reconcile", return_value={"date": "2026-12-23", "status": "gaps_found", "shouldNotify": True, "gapDigest": "never-commit", "counts": {"missing": 2}, "digestText": "【12:30 自动导入日对账】真缺失 2 项"}), \
                patch("workflow.autoimport_daily_gap.ack_daily_gap_digest") as mock_ack_never, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_fail_calls:
            schedules.step(reader, failing_sender)
        self.assertEqual(mock_fail_calls.call_count, 1)
        mock_ack_never.assert_not_called()

        # 2) ops_jackyun_link_check via HMAC HTTP + post-delivery ackDigest
        _, q3 = self._create_and_queue("ops_jackyun_link_check", hour=0, minute=45)
        sender.reset_mock()
        with patch("workflow.autoimport_daily_gap.run_jackyun_post_import_link_check", return_value={"date": "2026-12-23", "status": "issues_found", "shouldNotify": True, "digestHash": "def456", "counts": {"unmappedErpCodes": 2}, "digestText": "【00:10 吉客云入库后跨表断链核查】未映射 2"}), \
                patch("workflow.autoimport_daily_gap.ack_jackyun_link_digest", return_value={"ok": True, "digestHash": "def456"}) as mock_ack_link, \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args_list[0].args[0].full_url, "http://127.0.0.1:8062/api/workflow/ops-checks/jackyun-links")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q3["id"]).status, "sent")
        self.assertIn("跨表断链", sender.call_args.args[1])
        mock_ack_link.assert_called_once()

        # 3) market_benchmark_sentinel via HMAC GET HTTP
        _, q4 = self._create_and_queue("market_benchmark_sentinel", hour=10, minute=50)
        sender.reset_mock()
        with patch("market.benchmarks.run_benchmark_anomaly_sentinel", return_value={"status": "ok", "asOfDate": "2026-12-23", "groupsScanned": 1, "anomalyCount": 1, "digest": "【市场对标哨兵】价格异动 1 条"}), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8031/api/market/benchmark-groups?action=sentinel")
        self.assertEqual(mock_open.call_args.args[0].get_method(), "GET")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q4["id"]).status, "sent")
        self.assertIn("价格异动", sender.call_args.args[1])

        # 没有变化但有组没比成：照样要说；两样都没有才静默。
        for minute, insufficient in ((51, 1), (52, 0)):
            _, queued = self._create_and_queue("market_benchmark_sentinel", hour=10, minute=minute)
            sender.reset_mock()
            with patch("market.benchmarks.run_benchmark_anomaly_sentinel", return_value={"status": "ok", "asOfDate": "2026-12-23", "groupsScanned": 1, "anomalyCount": 0, "insufficientCount": insufficient, "digest": "【竞品周报】这周没比：京东榜单只到 12 月 19 日。"}), \
                    patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
                schedules.step(reader, sender)
            run = m.AiDingTalkScheduleRun.objects.get(pk=queued["id"])
            self.assertEqual(sender.called, bool(insufficient), run.stage_details_json)
            if insufficient:
                self.assertEqual(run.status, "sent")
            else:
                self.assertEqual(run.error_code, "schedule_no_alerts")

    def test_daily_sales_report_wait_retry_and_png_delivery(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        routes = {("POST", "/api/workflow/reports/daily-sales"): workflow_autoimport_views.reports_daily_sales}
        item, q_wait = self._create_and_queue("daily_sales_report", hour=11, minute=0)
        sender = Mock(side_effect=_accepted_delivery)
        media_sender = Mock(side_effect=_accepted_delivery)

        fixed_now = datetime(2026, 12, 23, 11, 0, tzinfo=SHANGHAI).astimezone(dt_timezone.utc)
        wait_res = {
            "status": "waiting",
            "date": "2026-12-22",
            "completeness": {"jackyun": "ok", "trade_summary": "missing", "jzt": "ok", "alimama_report": "ok"},
            "missingSources": ["trade_summary"],
            "readiness": {"deadline": "12:30", "missingLabels": ["京东商智·交易概况"]},
        }
        with patch.object(schedules.timezone, "now", return_value=fixed_now), \
                patch("workflow.daily_sales_report.run_daily_sales_report", return_value=wait_res), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender, media_sender)

        media_sender.assert_not_called()
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8062/api/workflow/reports/daily-sales")
        run_wait = m.AiDingTalkScheduleRun.objects.get(pk=q_wait["id"])
        self.assertEqual((run_wait.status, run_wait.error_code), ("denied", "waiting_completeness"))
        sched = m.AiDingTalkSchedule.objects.get(pk=item["id"])
        self.assertEqual(sched.next_run_at, fixed_now + timedelta(minutes=15))

        # Now data is ready -> endpoint encodes png -> pngBase64 -> dingtalk_schedules decodes -> media_sender receives bytes
        _, q_ready = self._create_and_queue("daily_sales_report", hour=11, minute=15)
        raw_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        ready_res = {
            "status": "ready",
            "date": "2026-12-22",
            "completeness": {"jackyun": "ok", "trade_summary": "ok", "jzt": "ok", "alimama_report": "ok"},
            "missingSources": [],
            "readiness": {"deadline": "12:30", "missingLabels": []},
            "png": raw_png,
        }
        with patch("workflow.daily_sales_report.run_daily_sales_report", return_value=ready_res), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
            schedules.step(reader, sender, media_sender)

        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_ready["id"]).status, "sent")
        media_sender.assert_called_once()
        self.assertEqual(media_sender.call_args.args[1], raw_png)
        self.assertEqual(media_sender.call_args.args[2], "销售额日报-2026-12-22.png")
        self.assertEqual(media_sender.call_args.args[3], "image")

        # At 12:29:30 (within 60s of 12:30 deadline), force=True is passed automatically so 12:30 never deadlocks!
        item_dl, q_deadline = self._create_and_queue("daily_sales_report", hour=12, minute=29)
        media_sender.reset_mock()
        near_deadline = datetime(2026, 12, 23, 12, 29, 30, tzinfo=SHANGHAI).astimezone(dt_timezone.utc)
        with patch.object(schedules.timezone, "now", return_value=near_deadline), \
                patch("workflow.daily_sales_report.run_daily_sales_report", return_value=ready_res), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_dl_open:
            schedules.step(reader, sender, media_sender)
        sent_dl_body = json.loads(mock_dl_open.call_args.args[0].data.decode("utf-8"))
        self.assertIs(sent_dl_body.get("force"), True)
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_deadline["id"]).status, "sent")

        # Even if upstream ever returned waiting past 12:30:00, retry_at schedules +5s fallback instead of jumping to tomorrow
        _, q_past = self._create_and_queue("daily_sales_report", hour=12, minute=30)
        past_deadline = datetime(2026, 12, 23, 12, 30, 2, tzinfo=SHANGHAI).astimezone(dt_timezone.utc)
        with patch.object(schedules.timezone, "now", return_value=past_deadline), \
                patch("workflow.daily_sales_report.run_daily_sales_report", return_value=wait_res), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
            schedules.step(reader, sender, media_sender)
        sched_dl = m.AiDingTalkSchedule.objects.get(pk=item_dl["id"])
        # Verify q_past's schedule next_run_at was pulled back to past_deadline + 5s (not tomorrow)
        q_past_sched = m.AiDingTalkScheduleRun.objects.get(pk=q_past["id"]).schedule
        self.assertEqual(q_past_sched.next_run_at, past_deadline + timedelta(seconds=5))
        _ = sched_dl

    def test_netshop_weekly_report_and_cs_weekly_insights(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=_accepted_delivery)
        routes = {
            ("POST", "/api/netshop/weekly-report/archive"): netshop_views.weekly_report_archive,
            ("GET", "/api/customer-service/insights"): cs_views.insights,
        }

        _, q1 = self._create_and_queue("netshop_weekly_report", hour=9, minute=30)
        with patch("netshop.weekly_report.archive_monday_weekly_report", return_value={
            "status": "archived",
            "filename": "汇总-网店周会数据报表20261221.xlsx",
            "sizeBytes": 12345,
            "sha256": "d" * 64,
            "meta": {"scopeLabel": "汇总(4家店)", "endDate": "2026-12-21", "weeks": 12},
        }), patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8022/api/netshop/weekly-report/archive")
        self.assertEqual(json.loads(mock_open.call_args.args[0].data.decode("utf-8")), {})
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q1["id"]).status, "sent")
        self.assertIn("网店周会 Excel 归档", sender.call_args.args[1])
        self.assertIn("钉盘归档：钉盘默认归档目录", sender.call_args.args[1])

        # Verify folderId prompt extraction, clean driveArchive path/node display, and strict stripping of signed URLs
        item_dir = schedules.save(
            {
                "name": "网店周会指定目录归档",
                "prompt": "每周一归档网店周报 folderId=fld_weekly_01",
                "executionMode": "netshop_weekly_report",
                "cadence": "daily",
                "hour": 9,
                "minute": 32,
                "day": 1,
                "targetType": "group",
                "targetId": "group",
                "senderId": "boss",
                "enabled": True,
            },
            self.l1_admin,
        )["item"]
        q_dir = schedules.run_now({"id": item_dir["id"], "expectedVersion": item_dir["version"]}, self.l1_admin)
        sender.reset_mock()
        with patch("netshop.weekly_report.archive_monday_weekly_report", return_value={
            "status": "archived",
            "filename": "汇总-网店周会数据报表20261221.xlsx",
            "sizeBytes": 23456,
            "sha256": "e" * 64,
            "meta": {"scopeLabel": "汇总(4家店)", "endDate": "2026-12-21", "weeks": 12},
            "driveArchive": {
                "folderPath": "我的钉盘/网店周报",
                "folderId": "fld_weekly_01",
                "nodeId": "node_456",
                "spaceId": "",
                "displayText": "我的钉盘/网店周报（目录ID: fld_weekly_01 | 节点ID: node_456）",
            },
        }), patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(json.loads(mock_open.call_args.args[0].data.decode("utf-8")), {"folderId": "fld_weekly_01"})
        sent_dir_text = sender.call_args.args[1]
        self.assertIn("钉盘归档：我的钉盘/网店周报（目录ID: fld_weekly_01 | 节点ID: node_456）", sent_dir_text)
        dir_facts = json.loads(m.AiDingTalkScheduleRun.objects.get(pk=q_dir["id"]).facts_json)
        self.assertEqual(dir_facts["driveArchive"]["folderPath"], "我的钉盘/网店周报")
        self.assertEqual(dir_facts["driveArchive"]["nodeId"], "node_456")

        # Dirty receipt (signed URL + token + local host temp path) must be stripped from BOTH message and facts_json
        _, q_dirty = self._create_and_queue("netshop_weekly_report", hour=9, minute=35)
        sender.reset_mock()
        with patch("netshop.weekly_report.archive_monday_weekly_report", return_value={
            "status": "archived",
            "filename": "汇总-网店周会数据报表20261221.xlsx",
            "sizeBytes": 34567,
            "sha256": "f" * 64,
            "meta": {"scopeLabel": "汇总(4家店)", "endDate": "2026-12-21", "weeks": 12},
            "driveUpload": {
                "downloadUrl": "https://alidocs.example.invalid/file.xlsx?Signature=secret&token=abc&OSSAccessKeyId=LTAI",
                "receipt": {
                    "folderPath": "https://alidocs.example.invalid/dir?Signature=secret&token=abc",
                    "parentPath": "/tmp/teruisi-netshop-weekly-999/file.xlsx",
                    "dentry": {"nodeId": "node_clean_77"},
                },
            },
        }), patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
            schedules.step(reader, sender)
        sent_dirty_text = sender.call_args.args[1]
        dirty_facts_raw = m.AiDingTalkScheduleRun.objects.get(pk=q_dirty["id"]).facts_json
        self.assertIn("钉盘归档：钉盘默认归档目录（节点ID: node_clean_77）", sent_dirty_text)
        for leaked in ("http://", "https://", "Signature", "token", "OSSAccessKeyId", "/tmp/", "teruisi-netshop-weekly-"):
            self.assertNotIn(leaked, sent_dirty_text)
            self.assertNotIn(leaked, dirty_facts_raw)

        # Even if upstream driveArchive itself were tampered with signed URL, double sanitization strips it
        _, q_dirty_arch = self._create_and_queue("netshop_weekly_report", hour=9, minute=36)
        sender.reset_mock()
        with patch("netshop.weekly_report.archive_monday_weekly_report", return_value={
            "status": "archived",
            "filename": "汇总-网店周会数据报表20261221.xlsx",
            "sizeBytes": 34567,
            "sha256": "1" * 64,
            "meta": {"scopeLabel": "汇总(4家店)", "endDate": "2026-12-21", "weeks": 12},
            "driveArchive": {
                "folderPath": "https://evil.example.invalid/x?Signature=secret&token=abc",
                "folderId": "fld_ok_2",
                "nodeId": "node_ok_2",
                "displayText": "https://evil.example.invalid/x?Signature=secret&token=abc",
            },
        }), patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
            schedules.step(reader, sender)
        sent_double_text = sender.call_args.args[1]
        double_facts_raw = m.AiDingTalkScheduleRun.objects.get(pk=q_dirty_arch["id"]).facts_json
        self.assertIn("钉盘归档：指定钉盘目录（目录ID: fld_ok_2 | 节点ID: node_ok_2）", sent_double_text)
        for leaked in ("http://", "https://", "Signature", "token"):
            self.assertNotIn(leaked, sent_double_text)
            self.assertNotIn(leaked, double_facts_raw)

        # Prompt folderId extraction trims trailing Chinese/ASCII punctuation while still blocking tainted URLs/params
        self.assertEqual(
            schedules._extract_netshop_weekly_report_payload("生成网店周报（folderId=fld_weekly_01）。"),
            {"folderId": "fld_weekly_01"},
        )
        self.assertEqual(
            schedules._extract_netshop_weekly_report_payload("生成网店周报 folderId：fld_weekly_02"),
            {"folderId": "fld_weekly_02"},
        )
        self.assertEqual(
            schedules._extract_netshop_weekly_report_payload("folderId=https://evil.invalid?token=1"),
            {},
        )
        self.assertEqual(
            schedules._extract_netshop_weekly_report_payload("folderId=abc?Signature=x"),
            {},
        )

        # Real dws bridge nested receipts (receipt.data.data.file & receipt.result.upload.data.file) + int spaceId + P2-1 path guards
        extracted_dws = schedules._extract_safe_weekly_drive_archive(
            {
                "receipt": {
                    "data": {
                        "data": {
                            "file": {
                                "nodeId": "ZGVudHJ5MTIz==",
                                "parentId": "fld_nested_2",
                                "spaceId": 987654,
                            }
                        }
                    }
                }
            }
        )
        self.assertEqual(
            extracted_dws["displayText"],
            "指定钉盘目录（目录ID: fld_nested_2 | 节点ID: ZGVudHJ5MTIz== | 空间ID: 987654）",
        )
        extracted_v1 = schedules._extract_safe_weekly_drive_archive(
            {
                "receipt": {
                    "result": {
                        "folderName": "网店周会归档",
                        "folderId": "fld_v1_8",
                        "upload": {
                            "data": {
                                "file": {
                                    "fileId": "file_b64_ok==",
                                    "spaceId": 987654,
                                }
                            }
                        },
                    }
                }
            }
        )
        self.assertEqual(
            extracted_v1["displayText"],
            "网店周会归档（目录ID: fld_v1_8 | 节点ID: file_b64_ok== | 空间ID: 987654）",
        )
        for bad_path in ("file:///tmp/a.xlsx", "oss://bucket/a.xlsx", "~/weekly", "teruisi-dws-upload-123/a.xlsx"):
            sanitized = schedules._extract_safe_weekly_drive_archive({"receipt": {"folderPath": bad_path}})
            self.assertEqual(sanitized["folderPath"], "", bad_path)
            self.assertEqual(sanitized["displayText"], "钉盘默认归档目录")

        _, q2 = self._create_and_queue("cs_weekly_insights", hour=9, minute=40)
        sender.reset_mock()
        with patch("customer_service.metrics_insights.generate_weekly_cs_insights", return_value={
            "weekStart": "2026-12-15",
            "weekEnd": "2026-12-21",
            "excludedCount": 2,
            "summary": {"sessions": 50},
            "markdown": "### 《24h 慢响应与未转化高频问题榜》\n- 有效会话：50 通",
        }), patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8071/api/customer-service/insights?weeklyDigest=1")
        self.assertEqual(mock_open.call_args.args[0].get_method(), "GET")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q2["id"]).status, "sent")
        self.assertIn("24h 慢响应", sender.call_args.args[1])

    def test_finance_drive_poll_and_inventory_summary_create_confirm_drafts(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=_accepted_delivery)
        routes = {
            ("POST", "/api/finance/drive-ingest/poll"): finance_views.drive_ingest_poll,
            ("POST", "/api/inventory/replenishment/summary"): inventory_views.replenishment_summary_view,
        }

        raw_hash = "e" * 64
        _, q_fin = self._create_and_queue("finance_drive_poll", hour=10, minute=0)
        poll_resp = {
            "ok": True,
            "polledCount": 1,
            "skippedSeenCount": 0,
            "drafts": [
                {
                    "title": "钉盘财报导入确认：11月财报.xlsx",
                    "summary": "预检通过：11月财报",
                    "fileName": "11月财报.xlsx",
                    "payload": {
                        "workbookKind": "monthly_finance",
                        "nodeId": "node-99",
                        "fileName": "11月财报.xlsx",
                        "rawFileHash": raw_hash,
                        "normalizedPayload": {"rawFileHash": raw_hash, "months": []},
                    },
                }
            ],
            "rejectedFiles": [],
        }
        with patch("finance.drive_ingest.poll_drive_folder", return_value=poll_resp), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8012/api/finance/drive-ingest/poll")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_fin["id"]).status, "sent")
        fin_draft = AiConfirmedActionDraft.objects.get(action_kind="finance_workbook_import_draft")
        self.assertIn(f"确认 {fin_draft.confirm_code}", sender.call_args.args[1])

        # Inventory 09:15 summary via HMAC POST creates replenishment_dispatch_draft
        _, q_inv = self._create_and_queue("inventory_replenishment_summary", hour=9, minute=15)
        sender.reset_mock()
        inv_summary = {
            "ok": True,
            "locked": False,
            "canDispatch": True,
            "asOfDate": "2026-12-23",
            "items": [{"skuCode": "SKU-9", "productCode": "P-9", "plannedQuantity": 20}],
            "totals": {"skuCount": 1, "totalPlannedQuantity": 20},
            "summaryText": "09:15 自营全仓备货汇总：拟备货 1 个 SKU、共 20 件。",
            "payloadSha256": "f" * 64,
        }
        with patch("inventory.views.build_0915_replenishment_summary", return_value=inv_summary), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8052/api/inventory/replenishment/summary")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_inv["id"]).status, "sent")
        inv_draft = AiConfirmedActionDraft.objects.get(action_kind="replenishment_dispatch_draft")
        self.assertIn(f"确认 {inv_draft.confirm_code}", sender.call_args.args[1])

    def test_finance_drive_poll_gives_no_code_when_removal_list_would_be_cut(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=_accepted_delivery)
        routes = {("POST", "/api/finance/drive-ingest/poll"): finance_views.drive_ingest_poll}

        def candidate(index):
            raw_hash = str(index) * 64
            name = f"财报{index}.xlsx"
            return {
                "title": f"钉盘财报导入确认：{name}",
                "summary": "注意：比系统已有数据少：" + f"店铺{index}、" * 140,
                "fileName": name,
                "payload": {
                    "workbookKind": "monthly_finance",
                    "nodeId": f"node-{index}",
                    "fileName": name,
                    "rawFileHash": raw_hash,
                    "normalizedPayload": {"rawFileHash": raw_hash, "months": []},
                    "confirmRemovalToken": raw_hash,
                },
            }

        _, queued = self._create_and_queue("finance_drive_poll", hour=10, minute=0)
        poll_resp = {"ok": True, "polledCount": 5, "drafts": [candidate(i) for i in range(1, 6)], "rejectedFiles": []}
        with patch("finance.drive_ingest.poll_drive_folder", return_value=poll_resp), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
            schedules.step(reader, sender)
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=queued["id"]).status, "sent")
        text = sender.call_args.args[1]
        drafts = list(AiConfirmedActionDraft.objects.filter(action_kind="finance_workbook_import_draft"))
        self.assertTrue(0 < len(drafts) < 5)
        # Every draft that has a code shows its whole removal list in the delivered text.
        for draft in drafts:
            self.assertIn(f"确认 {draft.confirm_code}", text)
            self.assertIn(draft.summary, text)
        self.assertIn(f"以下 {5 - len(drafts)} 份比系统已有数据少", text)
        self.assertIn("请到数据导入页上传核对：", text)
        self.assertIn("《财报5.xlsx》", text)

    def test_jzt_daily_patrol_shadow_vs_pending_confirm(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=_accepted_delivery)
        routes = {("POST", "/api/netshop/jzt/patrol"): netshop_views.jzt_patrol}

        # Shadow mode via HMAC POST: must NOT create jzt_negative_keyword_draft
        _, q_shadow = self._create_and_queue("jzt_daily_patrol", hour=10, minute=30)
        shadow_res = {
            "ok": True,
            "patrolDate": "2026-12-23",
            "runCount": 1,
            "runs": [
                {
                    "shopName": "志高商用设备旗舰店",
                    "dryRun": True,
                    "status": "shadow_logged",
                    "matureRoi": {"maturedRoi": 2.45},
                    "fuse": {"fused": False},
                    "blockedProtectedTerms": [{"word": "商用净水器"}],
                    "negativeDraft": {
                        "title": "影子草稿不应转实盘",
                        "summary": "shadow",
                        "payload": {"shopName": "志高商用设备旗舰店", "ticketIds": [1]},
                    },
                }
            ],
        }
        with patch("netshop.jzt_autopilot.run_daily_patrol", return_value=shadow_res), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8022/api/netshop/jzt/patrol")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_shadow["id"]).status, "sent")
        self.assertEqual(AiConfirmedActionDraft.objects.filter(action_kind="jzt_negative_keyword_draft").count(), 0)
        self.assertIn("影子模式", sender.call_args.args[1])

        # Live mode via HMAC POST (dryRun=False, status="pending_confirm"): creates jzt_negative_keyword_draft
        _, q_live = self._create_and_queue("jzt_daily_patrol", hour=10, minute=35)
        sender.reset_mock()
        live_res = {
            "ok": True,
            "patrolDate": "2026-12-23",
            "runCount": 1,
            "runs": [
                {
                    "shopName": "志高商用设备旗舰店",
                    "dryRun": False,
                    "status": "pending_confirm",
                    "matureRoi": {"maturedRoi": 2.80},
                    "fuse": {"fused": False},
                    "blockedProtectedTerms": [],
                    "negativeDraft": {
                        "title": "京准通否词工单草稿 · 志高商用设备旗舰店",
                        "summary": "拟添加 1 个否定词",
                        "payload": {
                            "shopName": "志高商用设备旗舰店",
                            "ticketIds": [42],
                            "items": [{"campaign_id": "c1", "adgroup_id": "a1", "words": [{"word": "玩具", "match": "exact"}]}],
                        },
                    },
                }
            ],
        }
        with patch("netshop.jzt_autopilot.run_daily_patrol", return_value=live_res), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            schedules.step(reader, sender)
        self.assertEqual(mock_open.call_args.args[0].full_url, "http://127.0.0.1:8022/api/netshop/jzt/patrol")
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_live["id"]).status, "sent")
        jzt_draft = AiConfirmedActionDraft.objects.get(action_kind="jzt_negative_keyword_draft")
        self.assertIn(f"确认 {jzt_draft.confirm_code}", sender.call_args.args[1])

    def test_p0_8_scan_netshop_exclusions_payload_alignment_and_error_surfacing(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        routes = {
            ("POST", "/api/workflow/ops-checks/jackyun-links"): workflow_autoimport_views.ops_checks_jackyun_links,
            ("POST", "/api/netshop/exclusions/scan"): netshop_views.exclusions_scan,
        }

        # 1) Direct system_actions.scan_netshop_exclusions normalizes legacy `date` -> startDate/endDate
        #    and defaults createActionDrafts=False so netshop_views.exclusions_scan never rejects with 400.
        with patch("netshop.exclusions._fetch_flagged_sales_lines_orm_dev", return_value=[]), \
                patch("netshop.exclusions._fetch_flagged_sales_lines_via_http", side_effect=OSError("no-live-http")), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_open:
            scan_out = system_actions.scan_netshop_exclusions({"date": "2026-12-22"}, self.l1_admin)
        self.assertTrue(scan_out["ok"])
        self.assertEqual(scan_out["window"], {"startDate": "2026-12-22", "endDate": "2026-12-22"})
        sent_body = json.loads(mock_open.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(sent_body, {"startDate": "2026-12-22", "endDate": "2026-12-22", "createActionDrafts": False})
        self.assertNotIn("date", sent_body)

        # 2) In ops_jackyun_link_check schedule: passes startDate/endDate/createActionDrafts=False and succeeds cleanly
        _, q_ok = self._create_and_queue("ops_jackyun_link_check", hour=0, minute=45)
        sender = Mock(side_effect=_accepted_delivery)
        with patch("workflow.autoimport_daily_gap.run_jackyun_post_import_link_check", return_value={"date": "2026-12-23", "status": "ok", "shouldNotify": False, "digestHash": "ok", "counts": {}, "digestText": ""}), \
                patch("netshop.exclusions._fetch_flagged_sales_lines_orm_dev", return_value=[]), \
                patch("netshop.exclusions._fetch_flagged_sales_lines_via_http", side_effect=OSError("no-live-http")), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)) as mock_ok_calls:
            schedules.step(reader, sender)
        sender.assert_not_called()
        self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=q_ok["id"]).error_code, "schedule_no_alerts")
        scan_call = next(c.args[0] for c in mock_ok_calls.call_args_list if "/api/netshop/exclusions/scan" in c.args[0].full_url)
        scan_sent = json.loads(scan_call.data.decode("utf-8"))
        self.assertIn("startDate", scan_sent)
        self.assertIn("endDate", scan_sent)
        self.assertIs(scan_sent["createActionDrafts"], False)
        self.assertNotIn("date", scan_sent)

        # 3) When scan_netshop_exclusions fails, log warning AND surface warning note in digest + facts_json
        _, q_err = self._create_and_queue("ops_jackyun_link_check", hour=0, minute=46)
        sender.reset_mock()
        with patch("workflow.autoimport_daily_gap.run_jackyun_post_import_link_check", return_value={"date": "2026-12-23", "status": "ok", "shouldNotify": False, "digestHash": "ok", "counts": {}, "digestText": ""}), \
                patch("ai_assistant.system_actions.scan_netshop_exclusions", side_effect=AiError("网店写入服务连接超时", "netshop_exclusion_scan_failed", 503)), \
                patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)), \
                self.assertLogs("ai_assistant.dingtalk_schedules", level="WARNING") as captured_logs:
            schedules.step(reader, sender)
        self.assertTrue(any("网店写入服务连接超时" in line for line in captured_logs.output))
        run_err = m.AiDingTalkScheduleRun.objects.get(pk=q_err["id"])
        self.assertEqual(run_err.status, "sent")
        self.assertIn("网店写入服务连接超时", json.loads(run_err.facts_json).get("exclusionScanWarning", ""))
        self.assertIn("网店异常订单自动扫描告警", sender.call_args.args[1])
        self.assertIn("网店写入服务连接超时", sender.call_args.args[1])

    def test_weekly_promotion_advice_is_appended_only_on_mondays_and_only_when_enabled(self):
        monday, tuesday = date(2026, 12, 28), date(2026, 12, 29)
        config = json.loads(jzt_advice_push.CONFIG_PATH.read_text(encoding="utf-8"))
        # 仓库里的配置默认关闭，文案按“只提醒”备好。
        self.assertEqual((config["pushEnabled"], config["pushMode"]), (False, "notice"))
        self.assertEqual(jzt_advice_push.monday_section(self.l1_admin, monday), "")
        names = [shop["shopName"] for shop in config["shops"]]
        routes = {("GET", "/api/workflow/jzt-advice"): jzt_advice_views.advice}

        def pushing(mode):
            return patch("ai_assistant.jzt_advice_push.load_push", return_value=(mode, names))

        with patch("workflow.jzt_advice.advise", return_value={"text": "【每周推广建议】全文"}) as advise, \
                patch("workflow.jzt_advice_views.revision_value", return_value="1:abcdef123456"), \
                patch("ai_assistant.system_actions.urllib.request.urlopen",
                      side_effect=_route_map(self.rf, routes)) as opened:
            with pushing("notice"):
                notice = jzt_advice_push.monday_section(self.l1_admin, monday)
                self.assertIn(f"{'、'.join(names)}的本周推广建议可以看了。", notice)
                self.assertNotRegex(notice, r"\d|ROI|保本")
                self.assertEqual(jzt_advice_push.monday_section(self.l1_admin, tuesday), "")
            opened.assert_not_called()
            with pushing("full"):
                self.assertEqual(jzt_advice_push.monday_section(self.l1_admin, tuesday), "")
                self.assertEqual(jzt_advice_push.monday_section(self.l1_admin, monday), "【每周推广建议】全文")
                self.assertEqual(advise.call_args.args[1], monday)
                advise.side_effect = TimeoutError("timeout")
                self.assertEqual(jzt_advice_push.monday_section(self.l1_admin, monday), jzt_advice_push.FAILED_LINE)

    def test_the_push_switch_stays_closed_for_anything_but_an_explicit_yes(self):
        config = json.loads(jzt_advice_push.CONFIG_PATH.read_text(encoding="utf-8"))
        # 补记核对完之前，写成 full 也只发提醒。
        for change, mode in (({"pushEnabled": True}, "notice"), ({"pushEnabled": True, "pushMode": "full"}, "notice"),
                             ({"pushEnabled": "true"}, "off"), ({"pushEnabled": True, "pushMode": "off"}, "off"),
                             ({"pushEnabled": True, "pushMode": "all"}, "off"), ({"pushEnabled": True, "shops": []}, "off")):
            with patch("pathlib.Path.read_text", return_value=json.dumps({**config, **change})):
                self.assertEqual(jzt_advice_push.load_push()[0], mode, change)
        with patch("ai_assistant.jzt_advice_push.BACKFILL_CHECKED", True), \
                patch("pathlib.Path.read_text", return_value=json.dumps({**config, "pushEnabled": True, "pushMode": "full"})):
            self.assertEqual(jzt_advice_push.load_push()[0], "full")
        with patch("pathlib.Path.read_text", return_value="{"):
            self.assertEqual(jzt_advice_push.load_push(), ("off", []))

    def test_patrol_message_keeps_its_content_and_takes_the_advice_after_it(self):
        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=_accepted_delivery)
        routes = {("POST", "/api/netshop/jzt/patrol"): netshop_views.jzt_patrol}
        run = {"shopName": "志高商用设备旗舰店", "dryRun": True, "status": "shadow_logged",
               "matureRoi": {"maturedRoi": 2.45}, "fuse": {"fused": False}, "blockedProtectedTerms": []}
        for minute, runs, advice in ((30, [run], ""), (31, [run], "建议段落"), (32, [], "建议段落")):
            _, queued = self._create_and_queue("jzt_daily_patrol", hour=10, minute=minute)
            sender.reset_mock()
            result = {"ok": True, "patrolDate": "2026-12-28", "runCount": len(runs), "runs": runs}
            with patch("netshop.jzt_autopilot.run_daily_patrol", return_value=result), \
                    patch("ai_assistant.jzt_advice_push.monday_section", return_value=advice), \
                    patch("ai_assistant.system_actions.urllib.request.urlopen",
                          side_effect=_route_map(self.rf, routes)):
                schedules.step(reader, sender)
            self.assertEqual(m.AiDingTalkScheduleRun.objects.get(pk=queued["id"]).status, "sent")
            text = sender.call_args.args[1]
            self.assertEqual("京准通每日巡检" in text, bool(runs), text)
            self.assertEqual(text.endswith("\n\n建议段落") if runs else text == "建议段落", bool(advice), text)

    def test_netshop_weekly_report_unknown_upload_result_marks_schedule_run_unknown(self):
        from netshop.errors import NetshopApiError

        reader = lambda: dingtalk_settings.effective(self.config)
        sender = Mock(side_effect=_accepted_delivery)
        routes = {
            ("POST", "/api/netshop/weekly-report/archive"): netshop_views.weekly_report_archive,
        }

        # 1) Direct mark_unknown AiError from run_netshop_weekly_report -> run status=unknown, error_code=execution_result_unknown
        _, q1 = self._create_and_queue("netshop_weekly_report", hour=9, minute=40)
        unknown_err = system_actions.mark_unknown(
            AiError("网店写入服务调用失败（HTTP 504）：DWS 桥上传钉盘中断或超时", "netshop_weekly_report_failed", 502)
        )
        with patch("ai_assistant.system_actions.run_netshop_weekly_report", side_effect=unknown_err):
            schedules.step(reader, sender)
        run1 = m.AiDingTalkScheduleRun.objects.get(pk=q1["id"])
        self.assertEqual(run1.status, "unknown")
        self.assertEqual(run1.error_code, "execution_result_unknown")
        self.assertEqual(run1.data_status, "unknown")
        sender.assert_not_called()

        # 2) End-to-end: archive_monday_weekly_report raising 504 NetshopApiError through HTTP view -> run status=unknown
        _, q2 = self._create_and_queue("netshop_weekly_report", hour=9, minute=41)
        with patch(
            "netshop.weekly_report.archive_monday_weekly_report",
            side_effect=NetshopApiError("DWS 桥上传钉盘中断或超时", code="dws_bridge_result_unknown", status=504),
        ), patch("ai_assistant.system_actions.urllib.request.urlopen", side_effect=_route_map(self.rf, routes)):
            schedules.step(reader, sender)
        run2 = m.AiDingTalkScheduleRun.objects.get(pk=q2["id"])
        self.assertEqual(run2.status, "unknown")
        self.assertEqual(run2.error_code, "execution_result_unknown")
        self.assertEqual(run2.data_status, "unknown")
        sender.assert_not_called()
