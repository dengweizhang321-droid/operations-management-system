"""Comprehensive tests for Step 6 auto-execution guardrails (6-1, 6-2, 6-3 draft, 6-4)."""
from __future__ import annotations

from datetime import timedelta
import json
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from . import (
    action_drafts,
    execution_guardrails,
    models as m,
    pi_full_auto,
    pi_service,
    purchase_sheet_draft,
    report_library,
    task_connectors,
    task_definitions,
    task_dispatch,
    tests,
    views,
)
from .pi_models import PiOperation, PiSession
from .policy import AiError, canonical, digest, uid
from .project_models import AiConfirmedActionDraft
from .task_models import TaskGrant, TaskRun


class Step6AutoGuardrailsTests(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.admin = self.user("guard-admin@example.invalid", "admin", None)
        self.scoped_admin = self.user(
            "guard-scoped@example.invalid",
            "admin",
            {"warehouses": ["广东仓"], "channels": [], "platforms": []},
        )
        self.operator = self.user("guard-op@example.invalid", "operator", None)
        self.viewer = self.user("guard-viewer@example.invalid", "viewer", None)

    def _create_session_and_op(self, *, full_auto: bool = False, tag: str = "1"):
        res = pi_service.create_session(
            {
                "clientRequestId": f"step6-req-{tag}",
                "engine": "codex",
                **({"executionAuthorization": "full_auto"} if full_auto else {}),
            },
            self.admin,
        )
        session = PiSession.objects.get(pk=res["session"]["id"])
        op = PiOperation.objects.create(
            id=f"pi-op-step6-{tag}",
            session=session,
            client_request_id=f"c-step6-{tag}",
            request_digest=f"d-{tag}",
            epoch=1,
            generation=1,
            seq=1,
            actor_role="admin",
            scope_json="null",
            payload_json=json.dumps({"engine": "codex", "message": "测试", "fullAuto": full_auto}),
        )
        return session, op

    def _create_task_run(self, *, status: str = "queued", tag: str = "1") -> TaskRun:
        skill = report_library.DEFAULTS["skills"][0]
        if not m.AiLibraryRevision.objects.filter(version=1).exists():
            m.AiLibraryRevision.objects.create(
                version=1,
                config_json=canonical(report_library.DEFAULTS),
                created_by=self.admin.email,
            )
        spec = {
            "skill": {"kind": "library_guidance", "id": skill["id"], "version": 1, "digest": digest(skill)},
            "prompt": "读取指定店铺数据",
            "shopSelection": {"platform": "京东", "shop": "合成店"},
            "modelId": self.model.id,
            "modelVersion": self.model.version,
            "trigger": {
                "kind": "time",
                "timezone": "Asia/Shanghai",
                "cadence": "daily",
                "hour": 9,
                "minute": 0,
                "day": 1,
                "windowSeconds": 3600,
            },
            "dataDependencies": [],
            "deliveryTargets": [],
            "missedPolicy": "skip",
            "parameters": {},
        }
        item = task_definitions.save(
            {"clientRequestId": f"step6-task-{tag}", "name": f"合成任务-{tag}", "spec": spec},
            self.admin,
        )["item"]
        now = timezone.now()
        grant = TaskGrant.objects.create(
            id=f"step6-grant-{tag}",
            revision_id=item["revisionId"],
            owner_email=item["ownerEmail"],
            authorization_ref="synthetic_fixture_only",
            expires_at=now + timedelta(days=1),
        )
        return TaskRun.objects.create(
            id=f"step6-run-{tag}",
            task_id=item["id"],
            revision_id=item["revisionId"],
            grant=grant,
            trigger_kind="time",
            occurrence_key=f"occ-{tag}",
            scheduled_at=now - timedelta(seconds=10),
            deadline_at=now + timedelta(hours=1),
            status=status,
        )

    def _seed_draft(
        self,
        action_kind: str,
        payload: dict,
        *,
        status: str = "executed",
        receipt: dict | None = None,
        created_at=None,
        owner_email: str | None = None,
    ) -> AiConfirmedActionDraft:
        now = created_at or timezone.now()
        return AiConfirmedActionDraft.objects.create(
            id=uid("ai-act-draft"),
            owner_email=(owner_email or self.admin.email).lower(),
            action_kind=action_kind,
            title="测试动作",
            summary="测试摘要",
            payload_json=canonical(payload),
            payload_digest=digest({"actionKind": action_kind, "title": "测试动作", "payload": payload}),
            confirm_code="",
            source_channel="web",
            expires_at=now + timedelta(minutes=15),
            risk_level="medium",
            status=status,
            receipt_json=canonical(receipt or {}),
            created_at=now,
            updated_at=now,
        )

    def test_defaults_all_off_and_executor_disabled(self):
        cfg = execution_guardrails.current_config()
        self.assertFalse(cfg["emergencyStop"])
        self.assertFalse(cfg["lowRiskAutoApproveEnabled"])
        self.assertEqual(cfg["lowRiskAllowlist"], [])
        self.assertEqual(cfg["maxWritesPerOperation"], 10)
        self.assertEqual(cfg["version"], 0)

        listing = task_connectors.listing(self.admin)
        self.assertFalse(listing["executionEnabled"])
        self.assertFalse(listing["guardrails"]["emergencyStop"])
        self.assertFalse(listing["guardrails"]["lowRiskAutoApproveEnabled"])

    def test_non_admin_and_scoped_admin_forbidden_on_guardrails(self):
        for actor in (self.operator, self.viewer, self.scoped_admin):
            with self.assertRaises(AiError) as err_read:
                execution_guardrails.read_settings(actor)
            self.assertEqual(err_read.exception.status, 403)
            with self.assertRaises(AiError) as err_save:
                execution_guardrails.save_settings(
                    {"action": "emergency_stop", "expectedVersion": 0, "emergencyStopReason": "越权"},
                    actor,
                )
            self.assertEqual(err_save.exception.status, 403)

        # Route-level read check via views.read
        data = views.read(["execution-guardrails"], {}, self.admin)
        self.assertIn("config", data)
        self.assertIn("usage", data)

    def test_emergency_stop_persists_cas_and_blocks_all_auto_paths(self):
        saved = execution_guardrails.save_settings(
            {"action": "emergency_stop", "expectedVersion": 0, "emergencyStopReason": "盘点发现异常波动"},
            self.admin,
        )
        self.assertTrue(saved["config"]["emergencyStop"])
        self.assertEqual(saved["config"]["emergencyStopReason"], "盘点发现异常波动")
        self.assertEqual(saved["config"]["version"], 1)

        # Stale expectedVersion conflicts
        with self.assertRaises(AiError) as conflict:
            execution_guardrails.save_settings(
                {"action": "resume", "expectedVersion": 0},
                self.admin,
            )
        self.assertEqual(conflict.exception.status, 409)

        # Fresh read simulates process restart
        reloaded = execution_guardrails.current_config()
        self.assertTrue(reloaded["emergencyStop"])
        self.assertEqual(reloaded["emergencyStopReason"], "盘点发现异常波动")

        # 1) pi_full_auto hard-blocked (both full_auto and draft trigger)
        _, op_fa = self._create_session_and_op(full_auto=True, tag="es-fa")
        with self.assertRaises(AiError) as e_fa:
            pi_full_auto.run_command(
                "execute_inventory_plan_action",
                {
                    "subAction": "batch_create_plans",
                    "title": "急停拦截测试",
                    "warehouse": "广东仓",
                    "items": [{"productCode": "ZG-1", "plannedQuantity": 5}],
                },
                op_fa,
                self.admin,
                "req-es-fa",
            )
        self.assertEqual(e_fa.exception.code, "blocked_by_emergency_stop")
        self.assertIn("盘点发现异常波动", str(e_fa.exception))
        self.assertTrue(getattr(e_fa.exception, "pre_dispatch", False))

        _, op_exec = self._create_session_and_op(full_auto=False, tag="es-draft")
        with self.assertRaises(AiError) as e_draft:
            pi_full_auto.run_command(
                "prepare_dingtalk_action_draft",
                {
                    "actionKind": "system_autoimport_trigger_draft",
                    "title": "补跑任务",
                    "ruleKey": "jd_daily",
                },
                op_exec,
                self.admin,
                "req-es-draft",
            )
        self.assertEqual(e_draft.exception.code, "blocked_by_emergency_stop")

        # 2) task_connectors.guard_execution persists blocked status on TaskRun
        run1 = self._create_task_run(tag="es-1")
        with self.assertRaises(AiError) as e_tc:
            task_connectors.guard_execution(self.admin, run_id=run1.id, task_id=run1.task_id)
        self.assertEqual(e_tc.exception.code, "blocked_by_emergency_stop")
        run1.refresh_from_db()
        self.assertEqual(run1.status, "canceled")
        self.assertEqual(run1.error_code, "blocked_by_emergency_stop")
        self.assertEqual(json.loads(run1.evidence_json)["reason"], "blocked_by_emergency_stop")

        # 3) task_dispatch.claim also hard-blocks and persists status
        run2 = self._create_task_run(tag="es-2")
        with self.assertRaises(AiError) as e_claim:
            task_dispatch.claim(run2.id, "worker-1")
        self.assertEqual(e_claim.exception.code, "blocked_by_emergency_stop")
        run2.refresh_from_db()
        self.assertEqual(run2.status, "canceled")
        self.assertEqual(run2.error_code, "blocked_by_emergency_stop")

        # 4) Automated purchase sheet draft staging blocked
        with self.assertRaises(AiError) as e_ps:
            purchase_sheet_draft.stage_purchase_sheet_group_draft(
                {"text": "采购清单测试", "summary": {"supplierCount": 1, "itemCount": 1, "totalQuantity": 10}},
                target_group_id="grp-1",
                principal=self.admin,
                automated=True,
            )
        self.assertEqual(e_ps.exception.code, "blocked_by_emergency_stop")

        # 5) Explicit human confirm_by_code recovery remains allowed during emergency stop
        manual = action_drafts.create_draft(
            {
                "actionKind": "jd_promotion_adjustment_draft",
                "title": "人工恢复确认单",
                "payload": {
                    "shop": "测试店",
                    "adjustments": [{"actionType": "pause_sku", "suggestedValue": "暂停", "reason": "急停止损"}],
                },
            },
            self.admin,
        )["item"]
        confirmed = action_drafts.confirm_by_code(manual["confirmCode"], self.admin)
        self.assertEqual(confirmed["item"]["status"], "executed")

        # Audit logs recorded
        self.assertTrue(
            m.AiToolAuditLogs.objects.filter(error_code="blocked_by_emergency_stop").count() >= 4
        )

    def test_daily_quota_counts_real_ledger_and_blocks_excess(self):
        execution_guardrails.save_settings(
            {
                "action": "update",
                "expectedVersion": 0,
                "dailyQuotas": {
                    "inventory_plan": {"dailyCountLimit": 2, "maxQuantityPerRun": 50, "maxDailyQuantity": 80},
                    "task_executor": {"dailyCountLimit": 1, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
                },
            },
            self.admin,
        )

        # Counted: executed (40) + unknown failed (20) = 60 qty, 2? Wait test rejected first!
        self._seed_draft(
            "inventory_plan_action",
            {"subAction": "batch_create_plans", "items": [{"productCode": "A", "plannedQuantity": 40}]},
            status="executed",
        )
        # Rejected and normal known-failed MUST NOT count toward quota
        self._seed_draft(
            "inventory_plan_action",
            {"subAction": "batch_create_plans", "items": [{"productCode": "B", "plannedQuantity": 999}]},
            status="rejected",
        )
        self._seed_draft(
            "inventory_plan_action",
            {"subAction": "batch_create_plans", "items": [{"productCode": "C", "plannedQuantity": 999}]},
            status="failed",
            receipt={},
        )
        # Yesterday MUST NOT count
        self._seed_draft(
            "inventory_plan_action",
            {"subAction": "batch_create_plans", "items": [{"productCode": "Y", "plannedQuantity": 500}]},
            status="executed",
            created_at=timezone.now() - timedelta(days=2),
        )

        usage = execution_guardrails.usage_today()
        self.assertEqual(usage["categories"]["inventory_plan"]["count"], 1)
        self.assertEqual(usage["categories"]["inventory_plan"]["quantity"], 40)

        # Single-run quantity cap (60 > 50)
        with self.assertRaises(AiError) as e_run:
            execution_guardrails.guard_automated_action(
                "inventory_plan_action",
                {"subAction": "batch_create_plans", "items": [{"productCode": "D", "plannedQuantity": 60}]},
                principal=self.admin,
            )
        self.assertEqual(e_run.exception.code, "blocked_by_quota")
        self.assertIn("单次件数", str(e_run.exception))

        # Daily cumulative quantity cap (40 + 45 > 80)
        with self.assertRaises(AiError) as e_day_qty:
            execution_guardrails.guard_automated_action(
                "inventory_plan_action",
                {"subAction": "batch_create_plans", "items": [{"productCode": "E", "plannedQuantity": 45}]},
                principal=self.admin,
            )
        self.assertEqual(e_day_qty.exception.code, "blocked_by_quota")
        self.assertIn("累计件数", str(e_day_qty.exception))

        # Unknown outcome counts conservativesly -> hits dailyCountLimit (2)
        self._seed_draft(
            "inventory_plan_action",
            {"subAction": "batch_create_plans", "items": [{"productCode": "U", "plannedQuantity": 10}]},
            status="failed",
            receipt={"outcome": "unknown"},
        )
        with self.assertRaises(AiError) as e_cnt:
            execution_guardrails.guard_automated_action(
                "inventory_plan_action",
                {"subAction": "batch_create_plans", "items": [{"productCode": "F", "plannedQuantity": 5}]},
                principal=self.admin,
            )
        self.assertEqual(e_cnt.exception.code, "blocked_by_quota")
        self.assertIn("次数已达额度上限", str(e_cnt.exception))

        # Unified task executor quota persisted on TaskRun
        self._create_task_run(status="succeeded", tag="q-done")
        run_next = self._create_task_run(status="queued", tag="q-next")
        with self.assertRaises(AiError) as e_task_q:
            task_connectors.guard_execution(self.admin, run_id=run_next.id, task_id=run_next.task_id)
        self.assertEqual(e_task_q.exception.code, "blocked_by_quota")
        run_next.refresh_from_db()
        self.assertEqual(run_next.status, "canceled")
        self.assertEqual(run_next.error_code, "blocked_by_quota")

    def test_single_turn_operation_write_limit_a10(self):
        execution_guardrails.save_settings(
            {"action": "update", "expectedVersion": 0, "maxWritesPerOperation": 2},
            self.admin,
        )
        _, op = self._create_session_and_op(full_auto=True, tag="a10")
        for idx in range(2):
            self._seed_draft(
                "workflow_operation_action",
                {"subAction": "add_task_comment", "note": f"n-{idx}"},
                status="executed",
                receipt={"operationId": op.id},
            )
        with self.assertRaises(AiError) as blocked:
            pi_full_auto.run_command(
                "execute_workflow_operation_action",
                {"subAction": "add_task_comment", "title": "超限评论", "content": "第3次"},
                op,
                self.admin,
                "req-a10-3",
            )
        self.assertEqual(blocked.exception.code, "blocked_by_quota")
        self.assertIn("本轮写操作次数已达硬上限", str(blocked.exception))

    def test_low_risk_whitelist_and_permanent_blacklist_tamper_resistance(self):
        # 1) save_settings refuses forbidden/high-risk entries
        for bad_key in (
            "replenishment_dispatch_draft",
            "dingtalk_bot_notify_draft",
            "dingtalk_oa_approve_draft",
            "dingtalk_mail_draft",
            "system_config_update_draft",
            "inventory_plan_action",
            "batch_create_plans",
            "purchase_sheet_group_notify",
        ):
            with self.assertRaises(AiError) as err:
                execution_guardrails.save_settings(
                    {
                        "action": "update",
                        "expectedVersion": 0,
                        "lowRiskAutoApproveEnabled": True,
                        "lowRiskAllowlist": [bad_key],
                    },
                    self.admin,
                )
            self.assertEqual(err.exception.status, 403)

        # 2) Even if DB snapshot JSON is directly tampered with, code HARD-REFUSES high-risk actions
        tampered = {
            "version": 1,
            "emergencyStop": False,
            "lowRiskAutoApproveEnabled": True,
            "lowRiskAllowlist": [
                "system_autoimport_trigger_draft",
                "replenishment_dispatch_draft",
                "dingtalk_bot_notify_draft",
                "dingtalk_mail_draft",
                "dingtalk_oa_approve_draft",
                "system_config_update_draft",
                "inventory_plan_action",
                "auxiliary_config_action",
                "purchase_sheet_group_notify",
            ],
            "maxWritesPerOperation": 10,
            "dailyQuotas": execution_guardrails.DEFAULT_DAILY_QUOTAS,
        }
        m.AiExecutionGuidance.objects.create(
            entity_id=f"{execution_guardrails.GUARDRAILS_PREFIX}00000001",
            snapshot_json=canonical(tampered),
        )
        self.assertTrue(execution_guardrails.is_low_risk_auto_approved("system_autoimport_trigger_draft"))
        self.assertFalse(execution_guardrails.is_low_risk_auto_approved("replenishment_dispatch_draft"))
        self.assertFalse(execution_guardrails.is_low_risk_auto_approved("dingtalk_bot_notify_draft"))
        self.assertFalse(
            execution_guardrails.is_low_risk_auto_approved(
                "dingtalk_bot_notify_draft", {"purpose": "purchase_sheet_group_notify"}
            )
        )
        self.assertFalse(execution_guardrails.is_low_risk_auto_approved("dingtalk_mail_draft"))
        self.assertFalse(execution_guardrails.is_low_risk_auto_approved("dingtalk_oa_approve_draft"))
        self.assertFalse(execution_guardrails.is_low_risk_auto_approved("system_config_update_draft"))
        self.assertFalse(
            execution_guardrails.is_low_risk_auto_approved(
                "inventory_plan_action", {"subAction": "batch_create_plans"}
            )
        )
        self.assertFalse(
            execution_guardrails.is_low_risk_auto_approved(
                "inventory_plan_action", {"subAction": "send_purchase_sheet_group"}
            )
        )
        self.assertFalse(execution_guardrails.is_low_risk_auto_approved("auxiliary_config_action"))

        # 3) Enabled allowed low-risk action runs through pi_full_auto with ledger & lowRiskAutoApproved=True
        _, op_lr = self._create_session_and_op(full_auto=False, tag="lr-ok")
        with mock.patch(
            "ai_assistant.action_drafts.dispatch_action_payload",
            return_value=({"channel": "system_autoimport_requeue", "result": {"ok": True, "logicalRunId": "11111111-1111-1111-1111-111111111111"}}, None),
        ):
            res = pi_full_auto.run_command(
                "prepare_dingtalk_action_draft",
                {
                    "actionKind": "system_autoimport_trigger_draft",
                    "title": "自动重跑取数",
                    "ruleKey": "jd_daily",
                },
                op_lr,
                self.admin,
                "req-lr-ok",
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["autoExecuted"])
        self.assertTrue(res["lowRiskAutoApproved"])
        self.assertEqual(res["mode"], "low_risk_auto_approve")
        row = AiConfirmedActionDraft.objects.get(id=res["draftId"])
        self.assertTrue(json.loads(row.receipt_json)["lowRiskAutoApproved"])

        # 4) Emergency stop STILL overrides low-risk auto-approve
        execution_guardrails.save_settings(
            {"action": "emergency_stop", "expectedVersion": 1, "emergencyStopReason": "临时停机"},
            self.admin,
        )
        with self.assertRaises(AiError) as e_override:
            pi_full_auto.run_command(
                "prepare_dingtalk_action_draft",
                {
                    "actionKind": "system_autoimport_trigger_draft",
                    "title": "自动重跑取数2",
                    "ruleKey": "jd_daily_2",
                },
                op_lr,
                self.admin,
                "req-lr-stop",
            )
        self.assertEqual(e_override.exception.code, "blocked_by_emergency_stop")

    def test_purchase_sheet_group_draft_never_auto_executes(self):
        fake_sheet = {
            "generatedDate": "2026-12-26",
            "suppressed": False,
            "summary": {"supplierCount": 1, "itemCount": 2, "totalQuantity": 30},
            "text": "【待确认采购清单】测试内容",
        }
        reader = lambda: {"groups": [{"id": "grp-ok", "name": "采购测试群"}]}

        # Unapproved group rejected
        with self.assertRaises(AiError) as bad_grp:
            purchase_sheet_draft.stage_purchase_sheet_group_draft(
                fake_sheet,
                target_group_id="grp-evil",
                principal=self.admin,
                config_reader=reader,
            )
        self.assertEqual(bad_grp.exception.status, 403)

        # Approved group creates HIGH-risk draft with confirmation code
        staged = purchase_sheet_draft.stage_purchase_sheet_group_draft(
            fake_sheet,
            target_group_id="grp-ok",
            principal=self.admin,
            config_reader=reader,
        )
        self.assertTrue(staged["ok"])
        self.assertFalse(staged["autoExecuted"])
        self.assertEqual(staged["mode"], "draft_confirmation_required")
        self.assertEqual(staged["item"]["riskLevel"], "high")
        self.assertEqual(staged["item"]["payload"]["purpose"], "purchase_sheet_group_notify")
        self.assertTrue(staged["confirmCode"])

        # Even inside a full_auto session, purchase sheet group notify MUST require confirm code!
        _, op_fa = self._create_session_and_op(full_auto=True, tag="ps-fa")
        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload") as mocked_dispatch:
            res = pi_full_auto.run_command(
                "prepare_dingtalk_action_draft",
                {
                    "actionKind": "dingtalk_bot_notify_draft",
                    "title": "尝试直发采购清单",
                    "targetKind": "group",
                    "targetId": "grp-ok",
                    "content": "测试",
                    "payload": {"purpose": "purchase_sheet_group_notify"},
                },
                op_fa,
                self.admin,
                "req-ps-fa",
            )
            mocked_dispatch.assert_not_called()
        self.assertFalse(res["autoExecuted"])
        self.assertEqual(res["mode"], "draft_confirmation_required")

    def test_task_executor_default_closed_when_guardrails_pass(self):
        with self.assertRaises(AiError) as err:
            task_connectors.guard_execution(self.admin, task_id="t-1")
        self.assertEqual(err.exception.code, "task_executor_not_adopted")

    def test_handoff_checks_executor_and_lease_before_guardrails_and_never_self_kills(self):
        # 1) Executor disabled: handoff MUST NOT cancel the queued/leased run
        run_closed = self._create_task_run(status="queued", tag="ho-closed")
        with self.assertRaises(AiError) as err_exec:
            task_dispatch.handoff(run_closed.id, "w-1", 1, "op-missing")
        self.assertEqual(err_exec.exception.code, "task_executor_not_adopted")
        run_closed.refresh_from_db()
        self.assertEqual(run_closed.status, "queued")

        # 2) Invalid lease: handoff MUST NOT cancel the run even during emergency stop
        run_lease = self._create_task_run(status="queued", tag="ho-lease")
        execution_guardrails.save_settings(
            {"action": "emergency_stop", "expectedVersion": 0, "emergencyStopReason": "测试"},
            self.admin,
        )
        with mock.patch("ai_assistant.task_dispatch.require_executor", return_value=None):
            with self.assertRaises(AiError) as err_lease:
                task_dispatch.handoff(run_lease.id, "wrong-worker", 99, "op-missing")
        self.assertEqual(err_lease.exception.code, "version_conflict")
        run_lease.refresh_from_db()
        self.assertEqual(run_lease.status, "queued")

        # 3) dailyCountLimit=1: claim() + handoff() for the SAME run succeeds without self-counting!
        execution_guardrails.save_settings(
            {
                "action": "update",
                "expectedVersion": 1,
                "emergencyStop": False,
                "dailyQuotas": {
                    "task_executor": {"dailyCountLimit": 1, "maxQuantityPerRun": 0, "maxDailyQuantity": 0},
                },
            },
            self.admin,
        )
        run_one = self._create_task_run(status="queued", tag="ho-one")
        with (
            mock.patch("ai_assistant.task_dispatch.require_executor", return_value=None),
            mock.patch("ai_assistant.task_dispatch.authorized", return_value=True),
        ):
            claimed = task_dispatch.claim(run_one.id, "worker-a")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.status, "leased")
        # Create matching PiSession / PiOperation
        session = PiSession.objects.create(
            id="pi-sess-ho-one",
            owner_email=run_one.task.owner_email,
            actor_role=run_one.task.actor_role,
            scope_json=run_one.task.scope_json,
            selection_json=canonical(json.loads(run_one.revision.spec_json)["shopSelection"]),
            client_request_id="task-session-" + run_one.id,
            epoch=1,
            generation=1,
        )
        spec = json.loads(run_one.revision.spec_json)
        op = PiOperation.objects.create(
            id="pi-op-ho-one",
            session=session,
            client_request_id=run_one.id,
            request_digest="d-ho-one",
            epoch=1,
            generation=1,
            seq=1,
            kind="prompt",
            actor_role=run_one.task.actor_role,
            scope_json=run_one.task.scope_json,
            model_id=spec["modelId"],
            model_version=spec["modelVersion"],
            payload_json=canonical({"message": "ok"}),
        )
        with (
            mock.patch("ai_assistant.task_dispatch.require_executor", return_value=None),
            mock.patch("ai_assistant.task_dispatch.authorized", return_value=True),
            mock.patch("ai_assistant.task_dispatch.check_operation_binding", return_value=None),
        ):
            handed = task_dispatch.handoff(run_one.id, "worker-a", claimed.fence, op.id)
        self.assertEqual(handed.status, "delegated")
        self.assertEqual(handed.operation_id, op.id)

        # 4) claim(..., now=...) honors passed timestamp day boundary
        run_future_day = self._create_task_run(status="queued", tag="ho-future")
        future_now = timezone.now() + timedelta(days=2)
        run_future_day.scheduled_at = future_now - timedelta(seconds=10)
        run_future_day.deadline_at = future_now + timedelta(hours=1)
        run_future_day.save(update_fields=["scheduled_at", "deadline_at"])
        with (
            mock.patch("ai_assistant.task_dispatch.require_executor", return_value=None),
            mock.patch("ai_assistant.task_dispatch.authorized", return_value=True),
        ):
            claimed_future = task_dispatch.claim(run_future_day.id, "worker-b", now=future_now)
        self.assertIsNotNone(claimed_future)
        self.assertEqual(claimed_future.status, "leased")

    def test_in_flight_confirmed_draft_records_operation_id_and_counts_toward_a10(self):
        execution_guardrails.save_settings(
            {"action": "update", "expectedVersion": 0, "maxWritesPerOperation": 1},
            self.admin,
        )
        _, op = self._create_session_and_op(full_auto=True, tag="inflight-a10")
        captured_receipt = {}

        def _inspect_mid_dispatch(*args, **kwargs):
            row = AiConfirmedActionDraft.objects.get(id=kwargs["draft_id"])
            captured_receipt.update(json.loads(row.receipt_json))
            self.assertEqual(row.status, "confirmed")
            self.assertEqual(captured_receipt.get("operationId"), op.id)
            self.assertEqual(execution_guardrails.operation_write_count(op.id), 1)
            return ({"channel": "workflow_writer_hmac", "result": {"ok": True}}, None)

        with mock.patch("ai_assistant.action_drafts.dispatch_action_payload", side_effect=_inspect_mid_dispatch):
            res = pi_full_auto.run_command(
                "execute_workflow_operation_action",
                {"subAction": "add_task_comment", "title": "第1次", "content": "c1"},
                op,
                self.admin,
                "req-inflight-1",
            )
        self.assertTrue(res["ok"])
        self.assertEqual(captured_receipt["operationId"], op.id)

        # Second write in same operation is blocked by A10
        with self.assertRaises(AiError) as err:
            pi_full_auto.run_command(
                "execute_workflow_operation_action",
                {"subAction": "add_task_comment", "title": "第2次", "content": "c2"},
                op,
                self.admin,
                "req-inflight-2",
            )
        self.assertEqual(err.exception.code, "blocked_by_quota")

    def test_purchase_sheet_draft_default_config_reader_fails_closed(self):
        fake_sheet = {
            "generatedDate": "2026-12-26",
            "suppressed": False,
            "summary": {"supplierCount": 1, "itemCount": 1, "totalQuantity": 5},
            "text": "【待确认采购清单】",
        }
        with mock.patch(
            "ai_assistant.action_drafts._default_dingtalk_config_reader",
            return_value=lambda: {"groups": [{"id": "grp-allowed", "name": "允许群"}]},
        ):
            with self.assertRaises(AiError) as err:
                purchase_sheet_draft.stage_purchase_sheet_group_draft(
                    fake_sheet,
                    target_group_id="grp-not-allowed",
                    principal=self.admin,
                )
            self.assertEqual(err.exception.status, 403)

    def test_extract_quantity_reads_basis_request_items_and_low_risk_wording(self):
        qty = execution_guardrails.extract_quantity(
            "inventory_plan_action",
            {"basis": {"request": {"items": [{"plannedQuantity": 12}, {"plannedQuantity": 8}]}}},
        )
        self.assertEqual(qty, 20)

        # Low-risk auto-approve wording (success + failure mode)
        execution_guardrails.save_settings(
            {
                "action": "update",
                "expectedVersion": 0,
                "lowRiskAutoApproveEnabled": True,
                "lowRiskAllowlist": ["system_autoimport_trigger_draft"],
            },
            self.admin,
        )
        _, op = self._create_session_and_op(full_auto=False, tag="lr-wording")
        with mock.patch(
            "ai_assistant.action_drafts.dispatch_action_payload",
            return_value=({"channel": "system_autoimport_requeue", "result": {"ok": True}}, None),
        ):
            ok_res = pi_full_auto.run_command(
                "prepare_dingtalk_action_draft",
                {"actionKind": "system_autoimport_trigger_draft", "title": "重跑1", "ruleKey": "r1"},
                op,
                self.admin,
                "req-lr-w1",
            )
        self.assertIn("低风险自动执行", ok_res["message"])
        self.assertNotIn("全程自动授权", ok_res["message"])

        with mock.patch(
            "ai_assistant.action_drafts.dispatch_action_payload",
            side_effect=AiError("模拟失败", "failed", 400),
        ):
            fail_res = pi_full_auto.run_command(
                "prepare_dingtalk_action_draft",
                {"actionKind": "system_autoimport_trigger_draft", "title": "重跑2", "ruleKey": "r2"},
                op,
                self.admin,
                "req-lr-w2",
            )
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["mode"], "low_risk_auto_approve")

    def test_save_settings_rejects_snapshot_over_64kib(self):
        with mock.patch("ai_assistant.execution_guardrails.canonical", return_value="x" * 65537):
            with self.assertRaises(AiError) as err:
                execution_guardrails.save_settings(
                    {"action": "emergency_stop", "expectedVersion": 0, "emergencyStopReason": "超限测试"},
                    self.admin,
                )
            self.assertEqual(err.exception.code, "payload_too_large")
            self.assertEqual(err.exception.status, 413)
