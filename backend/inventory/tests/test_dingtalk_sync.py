from __future__ import annotations

from datetime import date
import json
import subprocess
import uuid
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from inventory import dingtalk_sync
from inventory.dingtalk_sync import (
    DingTalkReplenishmentGateway,
    DwsCli,
    invalidate_metadata_cache,
    load_target,
    sync_replenishment_plan,
)
from inventory.errors import InventoryApiError
from inventory.models import InventoryWriteAuthority, PlanEvent, ReplenishmentPlanItem
from inventory.replenishment_table import ApprovalTable
from inventory.tests.fake_dingtalk import APPROVAL_CONFIG, FakeTable


class FakeDws:
    def __init__(self) -> None:
        self.target = load_target()
        self.created_cells: dict[str, object] | None = None
        self.commands: list[list[str]] = []

    def __call__(self, args: list[str]) -> dict[str, object]:
        self.commands.append(args)
        path = tuple(args[:3])
        if path == ("aitable", "table", "get"):
            return {"data": {"tables": [{
                "tableId": self.target.table_id,
                "tableName": self.target.table_name,
                "fields": [
                    {"fieldId": field["id"], "fieldName": field["name"], "type": field["type"]}
                    for field in self.target.fields.values()
                ],
            }]}}
        if path == ("aitable", "field", "get"):
            names = {
                self.target.fields["brand"]["id"]: ["志高", "特睿思"],
                self.target.fields["warehouse"]["id"]: ["广东仓", "京东自营实物仓"],
                self.target.fields["requiresInspection"]["id"]: ["是", "否"],
            }
            field_id = args[args.index("--field-ids") + 1]
            if field_id not in names or "," in field_id:
                raise AssertionError(f"field get must use one exact field id: {field_id}")
            return {"data": {"fields": [{
                "fieldId": field_id,
                "config": {"options": [{"id": f"opt-{index}", "name": name} for index, name in enumerate(options)]},
            } for field_id, options in [(field_id, names[field_id])]]}}
        if path == ("contact", "user", "search"):
            name = args[args.index("--query") + 1]
            return {"result": [{"name": name, "userId": f"user-{name}"}]}
        if path == ("contact", "dept", "search"):
            name = args[args.index("--query") + 1]
            return {"deptList": [{"deptId": 903638406, "deptName": f"公司-运营部-<red>{name}</red>"}]}
        if path == ("aitable", "record", "create"):
            records = json.loads(args[args.index("--records") + 1])
            self.created_cells = records[0]["cells"]
            return {"success": True, "data": {"recordIds": ["record-1"]}}
        if path == ("aitable", "record", "update"):
            records = json.loads(args[args.index("--records") + 1])
            self.created_cells = records[0]["cells"]
            return {"success": True, "data": {"recordIds": ["record-1"]}}
        if path == ("aitable", "record", "query"):
            if self.created_cells is None:
                return {"data": {"records": []}}
            cells: dict[str, object] = {}
            by_id = {field["id"]: field for field in self.target.fields.values()}
            for field_id, value in self.created_cells.items():
                field_type = by_id[field_id]["type"]
                if field_type == "number":
                    cells[field_id] = str(value)
                elif field_type == "date":
                    cells[field_id] = f"{value}T00:00:00+08:00"
                elif field_type == "singleSelect":
                    cells[field_id] = {"id": f"opt-{value}", "name": value}
                elif field_type == "department":
                    cells[field_id] = [{"departmentId": row["deptId"], "name": "志高项目组"} for row in value]
                else:
                    cells[field_id] = value
            return {"data": {"records": [{"recordId": "record-1", "cells": cells}]}}
        raise AssertionError(f"unexpected DWS command: {args}")


def make_plan(*, status: str = "confirmed") -> ReplenishmentPlanItem:
    return ReplenishmentPlanItem.objects.create(
        id=str(uuid.uuid4()),
        source_batch_id="batch-1",
        product_code="P1",
        product_name="测试货品",
        brand="特睿思",
        category="净水设备",
        supplier="供应商甲",
        warehouse="广东仓",
        buyer="梁家明",
        operator_name="胡博",
        department="志高项目组",
        plan_type="日常备货",
        order_date=date(2026, 9, 3),
        expected_arrival_date=date(2026, 9, 10),
        requires_inspection=True,
        current_stock_quantity=3,
        sales_30d_quantity=1,
        suggested_quantity=3,
        planned_quantity=3,
        coverage_days_tenths=1800,
        notes="测试备注",
        reason="人工创建",
        status=status,
    )


class DingTalkReplenishmentGatewayTests(TestCase):
    def test_incomplete_marker_query_never_creates_or_updates_a_record(self) -> None:
        plan = make_plan()
        invalid_queries = [
            {}, {"data": {}}, {"data": {"records": None}},
            {"data": {"records": [{}]}},
            {"data": {"records": [{"recordId": 12}]}},
            {"data": {"records": [], "hasMore": True}},
            {"data": {"records": [{"recordId": str(i)} for i in range(10)]}},
        ]
        for payload in invalid_queries:
            with self.subTest(payload=payload):
                fake = FakeDws()

                def runner(args):
                    if args[:3] == ["aitable", "record", "query"]:
                        return payload
                    return fake(args)

                gateway = DingTalkReplenishmentGateway(fake.target, DwsCli(fake.target, runner))
                with self.assertRaisesMessage(InventoryApiError, "避免重复创建"):
                    gateway.sync(plan)
                self.assertIsNone(fake.created_cells)
                self.assertFalse(any(args[:3] in (["aitable", "record", "create"], ["aitable", "record", "update"]) for args in fake.commands))

    def test_maps_and_rechecks_every_written_field(self) -> None:
        plan = make_plan()
        fake = FakeDws()
        gateway = DingTalkReplenishmentGateway(fake.target, DwsCli(fake.target, fake))

        record_id, outcome = gateway.sync(plan)

        self.assertEqual(record_id, "record-1")
        self.assertEqual(outcome, "created")
        assert fake.created_cells is not None
        fields = fake.target.fields
        self.assertEqual(fake.created_cells[fields["plannedQuantity"]["id"]], 3)
        self.assertEqual(fake.created_cells[fields["warehouse"]["id"]], "广东仓")
        self.assertEqual(fake.created_cells[fields["buyer"]["id"]][0]["userId"], "user-梁家明")
        self.assertIn("[运营管理系统备货计划ID:", fake.created_cells[fields["notes"]["id"]])
        self.assertNotIn("[TERUISI备货计划ID:", fake.created_cells[fields["notes"]["id"]])
        field_gets = [command for command in fake.commands if command[:3] == ["aitable", "field", "get"]]
        self.assertEqual(len(field_gets), 3)
        self.assertTrue(all("," not in command[command.index("--field-ids") + 1] for command in field_gets))
        marker_queries = [command for command in fake.commands if command[:3] == ["aitable", "record", "query"]]
        self.assertEqual(len(marker_queries), 4)
        filters = [command[command.index("--filters") + 1] for command in marker_queries]
        self.assertTrue(any("运营管理系统备货计划ID" in value for value in filters))
        self.assertTrue(any("TERUISI备货计划ID" in value for value in filters))

    def test_shared_metadata_cache_hits_invalidates_and_isolates_mock_runners(self) -> None:
        invalidate_metadata_cache()
        self.addCleanup(invalidate_metadata_cache)
        dingtalk_sync._DWS_LAST_CALL_MONOTONIC = 0.0
        target = load_target()
        fake = FakeTable()

        def fake_subprocess(command, **_kwargs):
            # Strip ["node", "dws.js"] prefix and trailing ["--profile", ..., "--timeout", ..., "--format", "json"]
            args = command[2:-6]
            return subprocess.CompletedProcess(command, 0, json.dumps(fake(args), ensure_ascii=False), "")

        cli1 = DwsCli(target, sleep=lambda _: None)
        cli2 = DwsCli(target, sleep=lambda _: None)
        gw1 = DingTalkReplenishmentGateway(target, cli1)
        gw2 = DingTalkReplenishmentGateway(target, cli2)
        self.assertTrue(gw1._use_shared_cache())
        self.assertTrue(gw2._use_shared_cache())

        with patch.object(DwsCli, "_command_prefix", return_value=["node", "dws.js"]), patch(
            "inventory.dingtalk_sync.subprocess.run", side_effect=fake_subprocess,
        ):
            gw1.table_schema()
            ApprovalTable(gw1, APPROVAL_CONFIG).verify_schema()
            gw1.select_options()
            gw1._resolve_user("梁家明")
            self.assertEqual(gw1.resolve_user_name("user-梁家明"), "梁家明")
            gw1._resolve_department("志高项目组")
            first_count = len(fake.commands)
            # Second gateway instance hits the shared 5-minute cache for all metadata lookups.
            gw2.table_schema()
            ApprovalTable(gw2, APPROVAL_CONFIG).verify_schema()
            gw2.select_options()
            self.assertEqual(gw2._resolve_user("梁家明")["userId"], "user-梁家明")
            self.assertEqual(gw2.resolve_user_name("user-梁家明"), "梁家明")
            self.assertEqual(gw2._resolve_department("志高项目组")[0]["deptId"], "9001")
            self.assertEqual(len(fake.commands), first_count)

            # Invalidating clears table_fields & select_options so a fresh gateway re-fetches them.
            invalidate_metadata_cache(target.base_id, target.table_id)
            gw3 = DingTalkReplenishmentGateway(target, DwsCli(target, sleep=lambda _: None))
            gw3.table_schema()
            gw3.select_options()
            self.assertEqual(len(fake.commands), first_count + 4)

        # Custom mock runner never touches the shared cache (test isolation).
        isolated_fake = FakeTable()
        gw_mock = DingTalkReplenishmentGateway(target, DwsCli(target, isolated_fake))
        self.assertFalse(gw_mock._use_shared_cache())
        gw_mock.table_schema()
        gw_mock.select_options()
        self.assertEqual(len(isolated_fake.commands), 4)

    def test_resolve_user_name_parses_variants_and_never_cross_pollutes_user_cache(self) -> None:
        target = load_target()
        for shape in (
            {"data": [{"orgEmployeeModel": {"orgUserId": "u-1", "orgUserName": " 邓伟章 "}}]},
            {"data": {"result": [{"orgEmployeeModel": {"orgUserId": "u-1", "orgUserName": "邓伟章"}}]}},
            {"result": [{"orgEmployeeModel": {"orgUserId": "u-1", "orgUserName": "邓伟章"}}]},
        ):
            with self.subTest(shape=list(shape.keys())):
                calls: list[list[str]] = []

                def runner(args):
                    calls.append(args)
                    if args[:3] == ["contact", "user", "get"]:
                        return shape
                    raise AssertionError(f"should not call {args}")

                gw = DingTalkReplenishmentGateway(target, DwsCli(target, runner))
                self.assertEqual(gw.resolve_user_name("u-1"), "邓伟章")
                # Same direction hits instance cache without calling CLI a second time.
                self.assertEqual(gw.resolve_user_name("u-1"), "邓伟章")
                self.assertEqual(len(calls), 1)

        # resolve_user_name(u1) MUST NOT let _resolve_user(same_name) skip contact user search uniqueness check.
        search_calls: list[list[str]] = []

        def duplicate_name_runner(args):
            search_calls.append(args)
            if args[:3] == ["contact", "user", "get"]:
                return {"data": [{"orgEmployeeModel": {"orgUserId": "u-1", "orgUserName": "张伟"}}]}
            if args[:3] == ["contact", "user", "search"]:
                return {"result": [{"name": "张伟", "userId": "u-1"}, {"name": "张伟", "userId": "u-2"}]}
            raise AssertionError(f"unexpected {args}")

        gw_dup = DingTalkReplenishmentGateway(target, DwsCli(target, duplicate_name_runner))
        self.assertEqual(gw_dup.resolve_user_name("u-1"), "张伟")
        with self.assertRaisesMessage(InventoryApiError, "无法唯一匹配"):
            gw_dup._resolve_user("张伟")
        self.assertEqual([c[:3] for c in search_calls], [["contact", "user", "get"], ["contact", "user", "search"]])

        # _resolve_user(nickname) MUST NOT pollute resolve_user_name(u1) with the nickname.
        nick_calls: list[list[str]] = []

        def nickname_runner(args):
            nick_calls.append(args)
            if args[:3] == ["contact", "user", "search"]:
                return {"result": [{"name": "真实姓名", "flowerName": "花名甲", "userId": "u-1"}]}
            if args[:3] == ["contact", "user", "get"]:
                return {"data": [{"orgEmployeeModel": {"orgUserId": "u-1", "orgUserName": "真实姓名"}}]}
            raise AssertionError(f"unexpected {args}")

        gw_nick = DingTalkReplenishmentGateway(target, DwsCli(target, nickname_runner))
        self.assertEqual(gw_nick._resolve_user("花名甲"), {"userId": "u-1", "corpId": target.corp_id})
        self.assertEqual(gw_nick.resolve_user_name("u-1"), "真实姓名")
        self.assertEqual([c[:3] for c in nick_calls], [["contact", "user", "search"], ["contact", "user", "get"]])

        # Miss returns "" without raising.
        gw_miss = DingTalkReplenishmentGateway(target, DwsCli(target, lambda _args: {"data": []}))
        self.assertEqual(gw_miss.resolve_user_name("missing-id"), "")

    def test_known_record_id_uses_targeted_query_and_falls_back_when_missing_or_mismatched(self) -> None:
        plan = make_plan()
        fake = FakeTable()
        gw = fake.gateway()
        record_id, outcome = gw.sync(plan)
        self.assertEqual(outcome, "created")
        plan.dingtalk_record_id = record_id
        plan.planned_quantity = 9
        plan.save(update_fields=["dingtalk_record_id", "planned_quantity"])

        fake.commands.clear()
        updated_id, updated_outcome = gw.sync(plan)
        self.assertEqual((updated_id, updated_outcome), (record_id, "updated"))
        queries = [cmd for cmd in fake.commands if cmd[:3] == ["aitable", "record", "query"]]
        # Only 2 targeted --record-ids queries (pre-check + post-update verify), zero --filters scans!
        self.assertEqual(len(queries), 2)
        self.assertTrue(all("--record-ids" in cmd and "--filters" not in cmd for cmd in queries))

        # When known record_id points to a deleted record, safely falls back to marker query.
        plan.dingtalk_record_id = "rec-deleted"
        fake.commands.clear()
        fallback_id, fallback_outcome = gw.sync(plan)
        self.assertEqual((fallback_id, fallback_outcome), (record_id, "updated"))
        queries = [cmd for cmd in fake.commands if cmd[:3] == ["aitable", "record", "query"]]
        self.assertIn("--record-ids", queries[0])
        self.assertTrue(any("--filters" in cmd for cmd in queries[1:]))

        # When known record_id exists but belongs to another plan (marker mismatch), safely falls back.
        other_plan = make_plan()
        other_id, _ = gw.sync(other_plan)
        plan.dingtalk_record_id = other_id
        fake.commands.clear()
        mismatch_id, mismatch_outcome = gw.sync(plan)
        self.assertEqual((mismatch_id, mismatch_outcome), (record_id, "updated"))
        queries = [cmd for cmd in fake.commands if cmd[:3] == ["aitable", "record", "query"]]
        self.assertIn("--record-ids", queries[0])
        self.assertTrue(any("--filters" in cmd for cmd in queries[1:]))


class ReplenishmentSyncStateTests(TestCase):
    def setUp(self) -> None:
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="inventory-test-cutover",
            migration_verify_run_id="inventory-apply-" + "1" * 32,
            activated_at=timezone.now(),
        )

    def test_confirmed_plan_is_synced_once_and_receipt_is_reused(self) -> None:
        plan = make_plan()

        class Gateway:
            target = load_target()

            def __init__(self) -> None:
                self.calls = 0

            def sync(self, _plan: ReplenishmentPlanItem) -> tuple[str, str]:
                self.calls += 1
                return "record-1", "created"

        gateway = Gateway()
        result = sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
        repeated = sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
        plan.refresh_from_db()

        self.assertEqual(result["outcome"], "created")
        self.assertEqual(repeated["outcome"], "already_synced")
        self.assertEqual(gateway.calls, 1)
        self.assertEqual(plan.dingtalk_sync_status, "synced")
        self.assertEqual(plan.dingtalk_record_id, "record-1")
        self.assertEqual(plan.dingtalk_synced_by, "operator@example.test")
        self.assertIsNotNone(plan.dingtalk_synced_at)
        # 提交钉钉表留一条凭据；已经同步过的不重复记。
        self.assertEqual(
            list(PlanEvent.objects.filter(plan_id=plan.id).values_list("action", "actor")),
            [("dingtalk_synced", "operator@example.test")])

    def test_legacy_payload_digest_is_resynced_to_migrate_the_marker(self) -> None:
        plan = make_plan()
        plan.dingtalk_sync_status = "synced"
        plan.dingtalk_record_id = "record-legacy"
        plan.dingtalk_payload_sha256 = "0" * 64
        plan.save(update_fields=["dingtalk_sync_status", "dingtalk_record_id", "dingtalk_payload_sha256"])

        class Gateway:
            target = load_target()

            def __init__(self) -> None:
                self.calls = 0

            def sync(self, _plan: ReplenishmentPlanItem) -> tuple[str, str]:
                self.calls += 1
                return "record-legacy", "updated"

        gateway = Gateway()
        result = sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
        plan.refresh_from_db()

        self.assertEqual(result["outcome"], "updated")
        self.assertEqual(gateway.calls, 1)
        self.assertNotEqual(plan.dingtalk_payload_sha256, "0" * 64)

    def test_draft_plan_is_rejected_without_external_write(self) -> None:
        plan = make_plan(status="draft")
        with self.assertRaisesMessage(InventoryApiError, "只有已确认"):
            sync_replenishment_plan(plan.id, "operator@example.test")

    def test_external_failure_is_recorded_without_changing_plan_status(self) -> None:
        plan = make_plan()

        class Gateway:
            target = load_target()

            def sync(self, _plan: ReplenishmentPlanItem) -> tuple[str, str]:
                raise InventoryApiError("钉钉测试失败", code="service_unavailable", status=503)

        with self.assertRaisesMessage(InventoryApiError, "钉钉测试失败"):
            sync_replenishment_plan(plan.id, "operator@example.test", gateway=Gateway())
        plan.refresh_from_db()

        self.assertEqual(plan.status, "confirmed")
        self.assertEqual(plan.dingtalk_sync_status, "failed")
        self.assertEqual(plan.dingtalk_sync_error, "钉钉测试失败")
        self.assertEqual(plan.dingtalk_record_id, "")
        self.assertFalse(PlanEvent.objects.filter(plan_id=plan.id).exists())

    def test_auth_failure_is_persisted_and_explicit_retry_can_succeed(self) -> None:
        plan = make_plan()
        fake = FakeDws()
        gateway = DingTalkReplenishmentGateway(fake.target, DwsCli(fake.target, fake))
        message = "钉钉登录授权已失效，请管理员为系统绑定的钉钉账号重新授权后，再重试原备货计划。"
        with patch.object(gateway, "sync", side_effect=InventoryApiError(message, status=503)) as attempt:
            with self.assertRaisesMessage(InventoryApiError, "登录授权已失效"):
                sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
            attempt.assert_called_once()
        plan.refresh_from_db()
        self.assertEqual(plan.status, "confirmed")
        self.assertEqual(plan.dingtalk_sync_error, message)
        self.assertEqual(plan.dingtalk_sync_status, "failed")
        self.assertEqual(plan.dingtalk_sync_owner_token, "")
        sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
        plan.refresh_from_db()
        self.assertEqual(plan.dingtalk_sync_status, "synced")
        self.assertEqual(plan.dingtalk_sync_error, "")

    def test_uncertain_create_is_reconciled_on_retry_without_duplicate_create(self) -> None:
        plan = make_plan()
        fake = FakeDws()

        def runner(args):
            result = fake(args)
            if args[:3] == ["aitable", "record", "create"]:
                raise InventoryApiError("钉钉请求超时", status=503)
            return result

        gateway = DingTalkReplenishmentGateway(fake.target, DwsCli(fake.target, runner))
        with self.assertRaisesMessage(InventoryApiError, "请求超时"):
            sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
        result = sync_replenishment_plan(plan.id, "operator@example.test", gateway=gateway)
        self.assertEqual(result["outcome"], "updated")
        self.assertEqual(sum(args[:3] == ["aitable", "record", "create"] for args in fake.commands), 1)
        self.assertEqual(sum(args[:3] == ["aitable", "record", "update"] for args in fake.commands), 1)

    def test_active_sync_lease_prevents_another_external_attempt(self) -> None:
        plan = make_plan()
        plan.dingtalk_sync_status = "syncing"
        plan.dingtalk_sync_owner_token = "existing-owner"
        plan.dingtalk_sync_started_at = timezone.now()
        plan.save()
        with patch("inventory.dingtalk_sync.DingTalkReplenishmentGateway") as gateway:
            with self.assertRaisesMessage(InventoryApiError, "正在同步"):
                sync_replenishment_plan(plan.id, "operator@example.test")
            gateway.assert_not_called()
        plan.refresh_from_db()
        self.assertEqual(plan.dingtalk_sync_owner_token, "existing-owner")
