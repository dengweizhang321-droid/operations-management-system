"""备货表读写：读回整行、附图、两列标记、审批链接、主行备注。全部用假表。"""
from __future__ import annotations

from pathlib import Path
import tempfile
from unittest.mock import patch
import uuid

from django.test import TestCase
from django.utils import timezone

from inventory import replenishment_table as table_module
from inventory.dingtalk_sync import _plan_digest, sync_replenishment_plan
from inventory.errors import InventoryApiError
from inventory.models import (
    InventoryWriteAuthority,
    ReplenishmentApproval,
    ReplenishmentApprovalItem,
)
from inventory.tests.fake_dingtalk import APPROVAL_CONFIG, FakeTable
from inventory.tests.test_dingtalk_sync import make_plan


class TableCase(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres", authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="inventory-test-cutover", migration_verify_run_id="inventory-apply-" + "1" * 32,
            activated_at=timezone.now(),
        )
        self.fake = FakeTable()
        self.gateway = self.fake.gateway()
        self.table = table_module.ApprovalTable(self.gateway, APPROVAL_CONFIG, put=self.fake.put)

    def synced(self, **values):
        plan = make_plan()
        for name, value in values.items():
            setattr(plan, name, value)
        plan.save()
        sync_replenishment_plan(plan.id, "op@example.invalid", gateway=self.gateway)
        plan.refresh_from_db()
        return plan


class ReadRowsTests(TableCase):
    def test_rows_come_from_the_table_with_their_numbers_in_table_order(self):
        first, second = self.synced(product_code="P1"), self.synced(product_code="P2", planned_quantity=7)
        rows = self.table.read_rows([second, first])
        self.assertEqual([row["no"] for row in rows], ["备货3021", "备货3022"])
        self.assertEqual(rows[1], {
            "planId": second.id, "recordId": "rec3022", "no": "备货3022", "productCode": "P2",
            "productName": "测试货品", "brand": "特睿思", "supplier": "供应商甲", "planType": "日常备货",
            "orderDate": "2026-09-03", "stock": 3, "sales30d": 1, "quantity": 7, "coverageDays": 180,
            "arrivalDate": "2026-09-10", "notes": rows[1]["notes"], "approvalStatus": "", "approvalUrl": "",
        })
        self.assertIn(second.id, rows[1]["notes"])

    def test_a_row_that_no_longer_matches_the_plan_stops_everything(self):
        plan = self.synced()
        self.fake.set_cell(plan.dingtalk_record_id, "plannedQuantity", 99)
        with self.assertRaisesMessage(InventoryApiError, "备货数量"):
            self.table.read_rows([plan])

    def test_a_missing_row_or_number_is_an_error(self):
        plan = self.synced()
        self.fake.records[plan.dingtalk_record_id].pop("fldNo")
        with self.assertRaisesMessage(InventoryApiError, "备货编号"):
            self.table.read_rows([plan])
        del self.fake.records[plan.dingtalk_record_id]
        with self.assertRaisesMessage(InventoryApiError, "读不到"):
            self.table.read_rows([plan])

    def test_the_shipped_config_names_the_real_columns_and_matches_current_switches(self):
        config = table_module.approval_config()
        self.assertEqual(config.workflow_id, "G-FLOW-1039BC3A7DD3212C7D5D000Z")
        self.assertEqual(
            {key: (field["id"], field["type"]) for key, field in config.fields.items()},
            {"recordNo": ("lC9pI5f", "autoNumber"), "approvalStatus": ("djVrd93", "text"),
             "approvalUrl": ("NQQwPJx", "url"), "attachments": ("dhF1JtD", "attachment")})
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "os.environ",
            {"TERUISI_DINGTALK_REPLENISHMENT_SWITCHES_PATH": str(Path(tmp) / "missing.local.json")},
        ):
            self.assertEqual(table_module.switches(), {"enabled": True, "systemLaunch": False})
        self.assertEqual(table_module.switches({}), {"enabled": False, "systemLaunch": False})

    def test_a_number_written_any_other_way_stops(self):
        plan = self.synced()
        for value in ("3021", "BH-3021", 3021, {"number": 3021}):
            with self.subTest(value=value):
                self.fake.records[plan.dingtalk_record_id]["fldNo"] = value
                with self.assertRaisesMessage(InventoryApiError, "备货编号"):
                    self.table.read_rows([plan])

    def test_unconfigured_or_changed_columns_are_refused(self):
        with self.assertRaisesMessage(InventoryApiError, "还没有配置"):
            table_module.approval_config({"version": 1})
        for broken in ({"workflowId": "w"}, {"workflowId": "w", "fields": {"recordNo": {}}}):
            with self.assertRaisesMessage(InventoryApiError, "配置无效"):
                table_module.approval_config({"approval": broken})
        self.table.verify_schema()
        changed = {**APPROVAL_CONFIG, "fields": {
            **APPROVAL_CONFIG["fields"], "approvalUrl": {"id": "gone", "name": "查看审批单", "type": "url"}}}
        with self.assertRaisesMessage(InventoryApiError, "查看审批单"):
            table_module.ApprovalTable(self.gateway, changed).verify_schema()


class MainRowNoteTests(TableCase):
    NOTE = "本单共 2 个货品，合计 10 件，明细见附图。"

    def approval(self, main, other, status="preparing"):
        approval = ReplenishmentApproval.objects.create(
            submission_id="s1", sequence=1, main_plan_id=main.id, mode="click", status=status,
            snapshot={"rows": [{"quantity": 3}, {"quantity": 7}]})
        for position, plan in enumerate((main, other), start=1):
            ReplenishmentApprovalItem.objects.create(approval_id=approval.id, plan_id=plan.id, position=position)
        return approval

    def test_only_the_main_row_gets_the_sentence_and_it_survives_a_resync(self):
        main, other = self.synced(product_code="P1"), self.synced(product_code="P2")
        before = _plan_digest(other)
        approval = self.approval(main, other)
        sync_replenishment_plan(main.id, "op@example.invalid", gateway=self.gateway)
        sync_replenishment_plan(other.id, "op@example.invalid", gateway=self.gateway)
        notes = self.fake.cell(main.dingtalk_record_id, "notes")
        self.assertTrue(notes.startswith(self.NOTE + "\n测试备注\n"), notes)
        self.assertIn(main.id, notes)
        self.assertNotIn("本单共", self.fake.cell(other.dingtalk_record_id, "notes"))
        self.assertEqual(_plan_digest(other), before)  # 其他计划的摘要不变，不会被当成要重传
        self.assertEqual(len(self.fake.records), 2)
        # 再同步一次：句子还在，不多建行。
        self.gateway.sync(main)
        self.assertTrue(self.fake.cell(main.dingtalk_record_id, "notes").startswith(self.NOTE))
        self.assertEqual(len(self.fake.records), 2)
        approval.status = "voided"
        approval.save(update_fields=["status"])
        ReplenishmentApprovalItem.objects.update(active=False)
        sync_replenishment_plan(main.id, "op@example.invalid", gateway=self.gateway)
        self.assertNotIn("本单共", self.fake.cell(main.dingtalk_record_id, "notes"))

    def test_no_sentence_before_the_main_row_is_settled_or_for_a_single_item(self):
        main, other = self.synced(), self.synced()
        approval = self.approval(main, other)
        approval.snapshot = {}
        approval.save(update_fields=["snapshot"])
        self.gateway.sync(main)
        self.assertNotIn("本单共", self.fake.cell(main.dingtalk_record_id, "notes"))
        approval.snapshot = {"rows": [{"quantity": 3}]}
        approval.save(update_fields=["snapshot"])
        self.gateway.sync(main)
        self.assertNotIn("本单共", self.fake.cell(main.dingtalk_record_id, "notes"))


class AttachTests(TableCase):
    FILES = [("备货3021_共16个货品_1of2.png", b"first"), ("备货3021_共16个货品_2of2.png", b"second!")]

    def setUp(self):
        super().setUp()
        self.record = self.synced().dingtalk_record_id
        self.fake.commands.clear()

    def uploads(self):
        return [args for args in self.fake.commands if args[1:3] == ["attachment", "upload"]]

    def test_files_are_uploaded_once_and_read_back(self):
        self.table.attach(self.record, self.FILES)
        self.assertEqual(self.fake.puts, ["file1", "file2"])
        self.assertEqual(len(self.fake.cell(self.record, "attachments")), 2)
        self.table.attach(self.record, self.FILES)
        self.assertEqual(len(self.uploads()), 2)

    def test_someone_elses_attachment_is_never_replaced(self):
        self.fake.set_cell(self.record, "attachments", [{"filename": "手工图.png", "size": 3}])
        with self.assertRaisesMessage(InventoryApiError, "批量附图"):
            self.table.attach(self.record, self.FILES)
        self.assertEqual(self.fake.writes(), [])

    def test_a_failed_upload_writes_nothing_into_the_row(self):
        self.fake.fail("put")
        with self.assertRaises(InventoryApiError):
            self.table.attach(self.record, self.FILES)
        self.assertIsNone(self.fake.cell(self.record, "attachments"))

    def test_a_lost_answer_is_resolved_by_reading_not_uploading_again(self):
        self.fake.fail("aitable record update", "lost")
        with self.assertRaises(InventoryApiError):
            self.table.attach(self.record, self.FILES)
        self.table.attach(self.record, self.FILES)
        self.assertEqual(len(self.uploads()), 2)
        self.assertEqual(len(self.fake.cell(self.record, "attachments")), 2)

    def test_pictures_that_cannot_be_read_back_count_as_not_there(self):
        self.fake.set_cell(self.record, "attachments", ["看不懂的值"])
        with self.assertRaisesMessage(InventoryApiError, "读不出"):
            self.table.attach(self.record, self.FILES)
        self.assertEqual(self.fake.writes(), [])


class MarkTests(TableCase):
    WAIT = "随 备货3021 一起提交，不用点"
    DONE = "已随 备货3021 一起提交"

    def setUp(self):
        super().setUp()
        self.record = self.synced().dingtalk_record_id
        self.fake.commands.clear()

    def test_only_the_two_columns_are_written_and_only_when_empty(self):
        self.table.mark(self.record, self.WAIT)
        (update,) = self.fake.writes()
        self.assertIn('"cells":{"fldState":"随 备货3021 一起提交，不用点"}', update[-1])
        self.table.mark(self.record, self.WAIT)
        self.assertEqual(len(self.fake.writes()), 1)  # 已经是这句就不再写
        self.table.mark(self.record, self.DONE, url="https://example.invalid/a1", previous=(self.WAIT,))
        self.assertEqual(self.fake.cell(self.record, "approvalStatus"), self.DONE)
        self.assertEqual(self.fake.cell(self.record, "approvalUrl")["link"], "https://example.invalid/a1")

    def test_a_row_someone_already_used_is_not_overwritten(self):
        for key, value in (("approvalStatus", "审批中"),
                           ("approvalUrl", {"link": "https://example.invalid/other", "text": "审批单"})):
            with self.subTest(key=key):
                self.fake.records[self.record].pop("fldState", None)
                self.fake.records[self.record].pop("fldLink", None)
                self.fake.set_cell(self.record, key, value)
                with self.assertRaisesMessage(InventoryApiError, "已经有内容"):
                    self.table.mark(self.record, self.WAIT)
                self.assertEqual(self.fake.writes(), [])

    def test_approval_state_is_read_and_unreadable_values_are_not_treated_as_empty(self):
        self.assertEqual(self.table.approval_state(self.record), ("", ""))
        self.fake.set_cell(self.record, "approvalStatus", {"id": "o", "name": "审批通过"})
        self.fake.set_cell(self.record, "approvalUrl", {"link": "https://example.invalid/a2", "text": "审批单"})
        self.assertEqual(self.table.approval_state(self.record), ("审批通过", "https://example.invalid/a2"))
        for value in ({"unexpected": 1}, ["x"], 5):
            with self.subTest(value=value):
                self.fake.set_cell(self.record, "approvalUrl", value)
                with self.assertRaisesMessage(InventoryApiError, "查看审批单"):
                    self.table.approval_state(self.record)

    def test_running_the_flow_is_one_call_for_one_row_and_never_repeats(self):
        self.assertEqual(self.table.run_flow(self.record), "exec-1")
        (run,) = self.fake.writes()
        self.assertEqual(run[:3], ["aitable", "workflow", "run"])
        self.assertEqual(run[run.index("--record-ids") + 1], self.record)
        self.assertEqual(run[run.index("--workflow-id") + 1], "workflow-1")
        self.assertIn("--yes", run)
        self.fake.fail("aitable workflow run", "lost")
        with self.assertRaises(InventoryApiError):
            self.table.run_flow(self.record)
        self.assertEqual(len(self.fake.runs), 2)
