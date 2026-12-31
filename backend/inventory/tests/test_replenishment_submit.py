"""备货自动提交审批：分张、提交前检查、三张表的限制。钉钉全部用假接口。"""
from __future__ import annotations

import json
import subprocess
import unittest
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase

from inventory import dingtalk_sync
from inventory import replenishment_submit as submit
from inventory.dingtalk_sync import DingTalkReplenishmentGateway, DwsCli, invalidate_metadata_cache, load_target
from inventory.errors import InventoryApiError
from inventory.models import (
    PlanEvent,
    ReplenishmentApproval,
    ReplenishmentApprovalItem,
    ReplenishmentSubmission,
)
from inventory.tests.test_dingtalk_sync import FakeDws
from system_datasets.permissions import grant_columns
from teruisi_backend import health


NEW_TABLES = ("replenishment_submissions", "replenishment_approvals", "replenishment_approval_items")


def row(code="P1", **overrides):
    values = {
        "productCode": code, "productName": f"{code} 净水器", "brand": "志高", "supplier": "工厂甲",
        "warehouse": "广东仓", "buyer": "张采购", "operatorName": "李运营", "department": "运营组",
        "planType": "日常补货", "orderDate": "2026-12-26", "requiresInspection": False,
        "currentStockQuantity": 3, "sales30dQuantity": 30, "plannedQuantity": 10, "coverageDays": 13.0,
        "status": "confirmed",
    }
    values.update(overrides)
    return values


class Directory:
    """假的钉钉通讯录和表选项。"""

    def __init__(self, *, unknown=(), brands=("志高", "特睿思"), warehouses=("广东仓",), down=False):
        self.unknown, self.down = set(unknown), down
        self.brands, self.warehouses = set(brands), set(warehouses)
        self.calls: list[tuple[str, str]] = []

    def _find(self, kind, name):
        self.calls.append((kind, name))
        if self.down:
            raise InventoryApiError("钉钉连接超时", code="service_unavailable", status=503)
        if name in self.unknown:
            raise InventoryApiError(f"钉钉里没有唯一的“{name}”", code="invalid_request", status=422)
        return f"id-{name}"

    def user(self, name):
        return self._find("user", name)

    def department(self, name):
        return self._find("department", name)

    def options(self):
        return {"brand": self.brands, "warehouse": self.warehouses, "requiresInspection": {"是", "否"}}


class GroupingTests(SimpleTestCase):
    def test_rows_share_one_approval_when_five_keys_match_and_suppliers_merge(self):
        same = [
            row("P1"),
            row("P2", supplier="工厂乙", brand="特睿思", planType="新品首单", orderDate="2026-12-20"),
            row("P3", supplier="工厂丙"),
        ]
        groups = submit.group_rows(same)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].suppliers, ("工厂甲", "工厂乙", "工厂丙"))
        self.assertEqual(groups[0].supplier, "工厂甲、工厂乙 等 3 家")
        for field, value in (
            ("buyer", "王采购"), ("operatorName", "赵运营"), ("warehouse", "京东自营实物仓"),
            ("requiresInspection", True), ("department", "另一组"),
        ):
            with self.subTest(field=field):
                groups = submit.group_rows([row("P1"), row("P2", **{field: value})])
                self.assertEqual([[item["productCode"] for item in group.rows] for group in groups],
                                 [["P1"], ["P2"]])

    def test_order_follows_the_instruction_and_spaces_do_not_split(self):
        rows = [
            row("P3", warehouse="京东自营实物仓", supplier="工厂乙"),
            row("P1", warehouse="广东仓", supplier="工厂甲"),
            row("P2", warehouse=" 京东自营实物仓 ", buyer="张采购 ", supplier=" 工厂乙 "),
            row("P4", warehouse="广东仓", supplier="工厂丙"),
        ]
        groups = submit.group_rows(rows)
        self.assertEqual(
            [(group.warehouse, group.supplier, [item["productCode"] for item in group.rows]) for group in groups],
            [("京东自营实物仓", "工厂乙", ["P3", "P2"]), ("广东仓", "工厂甲、工厂丙（共 2 家）", ["P1", "P4"])],
        )
        self.assertEqual((groups[0].buyer, groups[0].operator, groups[0].warehouse,
                          groups[0].department, groups[0].requires_inspection),
                         ("张采购", "李运营", "京东自营实物仓", "运营组", False))


class CheckTests(SimpleTestCase):
    def test_complete_rows_pass_and_names_are_looked_up_once(self):
        directory = Directory()
        self.assertEqual(submit.check_rows([row("P1"), row("P2")], directory), [])
        self.assertEqual(sorted(directory.calls),
                         [("department", "运营组"), ("user", "张采购"), ("user", "李运营")])

    def test_zero_stock_and_zero_sales_are_values_not_blanks(self):
        rows = [row(currentStockQuantity=0, sales30dQuantity=0, coverageDays=0.0)]
        self.assertEqual(submit.check_rows(rows, Directory()), [])

    def test_every_field_the_approval_requires_is_named(self):
        labels = {
            "department": "部门", "productCode": "货品编号", "productName": "货品名称",
            "currentStockQuantity": "现有库存", "sales30dQuantity": "近30天销量",
            "plannedQuantity": "备货数量", "coverageDays": "预计消耗天数", "brand": "品牌",
            "planType": "备货类型", "orderDate": "下单日期", "supplier": "供应商", "warehouse": "仓库",
            "buyer": "采购", "operatorName": "运营",
        }
        for field, label in labels.items():
            with self.subTest(field=field):
                problems = submit.check_rows([row(**{field: None})], Directory())
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(label, problems[0])

    def test_all_problems_are_reported_together(self):
        problems = submit.check_rows([
            row("P1", brand="", orderDate=None),
            row("P2", status="draft"),
            row("P3", operatorName="李运营、赵运营"),
            row("P4", buyer="查无此人", warehouse="别的仓", brand="别的牌"),
        ], Directory(unknown={"查无此人"}))
        text = "\n".join(problems)
        self.assertIn("P1：缺品牌、下单日期", text)
        self.assertIn("P2：是草稿", text)
        self.assertIn("P3：运营只能填一个人", text)
        self.assertIn("查无此人", text)
        self.assertIn("P4：审批单里没有仓库“别的仓”", text)
        self.assertIn("P4：审批单里没有品牌“别的牌”", text)

    def test_department_that_cannot_be_matched_is_reported(self):
        problems = submit.check_rows([row()], Directory(unknown={"运营组"}))
        self.assertEqual(len(problems), 1)
        self.assertIn("P1：钉钉里没有唯一的“运营组”", problems[0])

    def test_more_than_three_hundred_rows_or_none_is_refused(self):
        for rows in ([], [row(f"P{index}") for index in range(301)]):
            with self.subTest(count=len(rows)):
                problems = submit.check_rows(rows, Directory())
                self.assertEqual(len(problems), 1)
                self.assertIn("300", problems[0])
        self.assertEqual(submit.check_rows([row(f"P{index}") for index in range(300)], Directory()), [])

    def test_dingtalk_being_down_is_not_reported_as_a_data_problem(self):
        with self.assertRaises(InventoryApiError) as context:
            submit.check_rows([row()], Directory(down=True))
        self.assertEqual(context.exception.status, 503)

    def test_the_real_directory_reads_people_department_and_table_options(self):
        target = load_target()
        fake = FakeDws()
        directory = submit.DingTalkDirectory(DingTalkReplenishmentGateway(target, DwsCli(target, fake)))
        self.assertEqual(submit.check_rows([row(brand="志高", buyer="梁家明", operatorName="胡博")], directory), [])
        self.assertIn("志高", directory.options()["brand"])
        # 只读：没有任何写入命令。
        self.assertFalse([args for args in fake.commands if args[2] in {"create", "update", "delete"}])

    def test_missing_select_option_invalidates_options_cache_so_newly_added_option_works_immediately(self):
        invalidate_metadata_cache()
        self.addCleanup(invalidate_metadata_cache)
        dingtalk_sync._DWS_LAST_CALL_MONOTONIC = 0.0
        target = load_target()
        brands = ["志高"]

        def fake_subprocess(command, **_kwargs):
            args = command[2:-6]
            path = tuple(args[:3])
            if path == ("aitable", "field", "get"):
                field_id = args[args.index("--field-ids") + 1]
                mapping = {
                    target.fields["brand"]["id"]: brands,
                    target.fields["warehouse"]["id"]: ["广东仓"],
                    target.fields["requiresInspection"]["id"]: ["是", "否"],
                }
                payload = {"data": {"fields": [{"fieldId": field_id, "config": {
                    "options": [{"id": f"opt-{name}", "name": name} for name in mapping[field_id]]}}]}}
            elif path == ("contact", "user", "search"):
                name = args[args.index("--query") + 1]
                payload = {"result": [{"name": name, "userId": f"user-{name}"}]}
            elif path == ("contact", "dept", "search"):
                name = args[args.index("--query") + 1]
                payload = {"deptList": [{"deptId": 9001, "deptName": f"公司-{name}"}]}
            else:
                raise AssertionError(f"unexpected {args}")
            return subprocess.CompletedProcess(command, 0, json.dumps(payload, ensure_ascii=False), "")

        with patch.object(DwsCli, "_command_prefix", return_value=["node", "dws.js"]), patch(
            "inventory.dingtalk_sync.subprocess.run", side_effect=fake_subprocess,
        ):
            gw1 = DingTalkReplenishmentGateway(target, DwsCli(target, sleep=lambda _: None))
            dir1 = submit.DingTalkDirectory(gw1)
            # First check fails because "新品牌" is not in DingTalk options yet -> must invalidate shared cache!
            problems = submit.check_rows([row(brand="新品牌", buyer="梁家明", operatorName="胡博")], dir1)
            self.assertTrue(any("审批单里没有品牌“新品牌”" in p for p in problems), problems)
            self.assertIsNone(dir1._options)

            # Admin adds "新品牌" in DingTalk -> next check immediately re-fetches and passes!
            brands.append("新品牌")
            gw2 = DingTalkReplenishmentGateway(target, DwsCli(target, sleep=lambda _: None))
            dir2 = submit.DingTalkDirectory(gw2)
            self.assertEqual(submit.check_rows([row(brand="新品牌", buyer="梁家明", operatorName="胡博")], dir2), [])


class ConstraintTests(TestCase):
    def submission(self, key="draft-1"):
        return ReplenishmentSubmission.objects.create(
            id=f"s-{key}", source_key=key, content_sha256="0" * 64,
            confirmed_by="op@example.invalid", status="running")

    def approval(self, submission, sequence=1, status="preparing"):
        return ReplenishmentApproval.objects.create(
            submission_id=submission.id, sequence=sequence, main_plan_id="plan-1",
            mode="click", status=status)

    def test_a_plan_can_sit_in_only_one_live_approval(self):
        first = self.approval(self.submission())
        second = self.approval(self.submission("draft-2"))
        ReplenishmentApprovalItem.objects.create(approval_id=first.id, plan_id="plan-1", position=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReplenishmentApprovalItem.objects.create(approval_id=second.id, plan_id="plan-1", position=1)
        ReplenishmentApprovalItem.objects.filter(approval_id=first.id).update(active=False)
        ReplenishmentApprovalItem.objects.create(approval_id=second.id, plan_id="plan-1", position=1)

    def test_one_draft_makes_one_submission_and_voided_approvals_can_be_replaced(self):
        submission = self.submission()
        with self.assertRaises(IntegrityError), transaction.atomic():
            ReplenishmentSubmission.objects.create(
                id="other", source_key="draft-1", content_sha256="0" * 64,
                confirmed_by="op@example.invalid", status="running")
        first = self.approval(submission)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.approval(submission)
        first.status = "voided"
        first.save(update_fields=["status"])
        self.approval(submission)

    def test_plan_history_accepts_the_submitted_action(self):
        PlanEvent.objects.create(plan_id="plan-1", action="submitted", actor="op@example.invalid")


class RegistrationTests(SimpleTestCase):
    def test_new_tables_are_listed_for_readiness_and_never_deletable(self):
        for table in NEW_TABLES:
            self.assertIn(table, health.REQUIRED_INVENTORY_COLUMNS)
            self.assertEqual(health.INVENTORY_WRITER_TABLE_PRIVILEGES[table], ("SELECT", "INSERT", "UPDATE"))


@unittest.skipUnless(connection.vendor == "postgresql", "需要 PostgreSQL 和真实角色")
class RoleTests(TestCase):
    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_roles WHERE rolname IN (%s, %s)",
                           ["teruisi_inventory_reader", "teruisi_inventory_writer"])
            if cursor.fetchone()[0] != 2:
                self.skipTest("库存读写角色不存在")

    def privileges(self, cursor, role, table):
        found = set()
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            cursor.execute("SELECT has_table_privilege(%s, %s, %s)", [role, table, privilege])
            if cursor.fetchone()[0]:
                found.add(privilege)
        return found

    def test_migration_grants_match_the_readiness_registration(self):
        with connection.cursor() as cursor:
            for table in NEW_TABLES:
                self.assertEqual(self.privileges(cursor, "teruisi_inventory_reader", table), {"SELECT"}, table)
                self.assertEqual(self.privileges(cursor, "teruisi_inventory_writer", table),
                                 set(health.INVENTORY_WRITER_TABLE_PRIVILEGES[table]), table)

    def test_the_reader_keeps_every_column_after_the_central_grant_script_reruns(self):
        # 中央授权脚本按清单逐列发；漏一列，读接口整表查询就会报没有权限。
        with connection.cursor() as cursor:
            grant_columns(cursor, "inventory")
            cursor.execute("SET ROLE teruisi_inventory_reader")
            try:
                for model in (ReplenishmentSubmission, ReplenishmentApproval, ReplenishmentApprovalItem):
                    list(model.objects.all()[:1])
            finally:
                cursor.execute("RESET ROLE")

    def test_the_writer_can_insert_rows_that_need_a_sequence(self):
        with connection.cursor() as cursor:
            cursor.execute("SET ROLE teruisi_inventory_writer")
            try:
                approval = ReplenishmentApproval.objects.create(
                    submission_id="s", sequence=1, main_plan_id="p", mode="click", status="preparing")
                ReplenishmentApprovalItem.objects.create(approval_id=approval.id, plan_id="p", position=1)
            finally:
                cursor.execute("RESET ROLE")
