"""DingTalk business drafts: the summary must be what gets written, and only its requester decides.

Reads and writes are routed to the real domain functions wherever they need no
outside service, so each action is checked against what the writer actually keeps.
"""
from __future__ import annotations

import io
import json
from unittest.mock import patch
import urllib.error
from urllib.parse import parse_qs
import urllib.request
import uuid

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from inventory import guangdong, plans as inventory_plans, settings_service
from inventory.errors import InventoryApiError
from inventory.models import (
    GuangdongMonitorItem, GuangdongSupplierCycle, InventoryOperatingSettings, InventoryWriteAuthority,
    InventoryImportScopeHead, ReplenishmentPlanItem,
)
from inventory.views import _error as writer_reply, _replenishment_import_row
from sales.models import ErpProductMaster
from workflow import followup, new_products, operations
from workflow.models import (
    NewProductWeeklyReportConfig, WorkflowTask, WorkflowTaskTemplate, WorkflowWriteAuthority,
)

from . import (
    action_drafts, business_actions, dingtalk, dingtalk_display, dingtalk_settings, models as m, system_actions, tests,
)
from .policy import AiError, canonical, digest
from .project_models import AiConfirmedActionDraft

INV, WF, AUX = "inventory_plan_action", "workflow_operation_action", "auxiliary_config_action"
PLAN = {"id": "plan-1", "productCode": "P1", "productName": "直饮机", "warehouse": "广东仓",
        "supplier": "供应商甲", "plannedQuantity": 5, "status": "confirmed"}


REAL_REQUEST = system_actions._signed_request_json


def refused(error: InventoryApiError) -> AiError:
    """The inventory writer's refusal as the real transport hands it on."""
    reply = writer_reply(error, "库存写入失败")
    failure = urllib.error.HTTPError("http://writer.invalid", reply.status_code, "", {}, io.BytesIO(reply.content))
    with patch.object(urllib.request, "urlopen", side_effect=failure), \
            patch.object(system_actions, "_signed_internal_headers", return_value={}):
        try:
            REAL_REQUEST("PATCH", "http://writer.invalid", "/x", None, service_label="库存写入服务")
        except AiError as caught:
            return caught
    raise AssertionError("the transport must raise")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class BusinessDraftCase(TestCase):
    user = tests.AiDomainTests.user

    def setUp(self):
        tests.AiDomainTests.setUp(self)
        self.a = self.user("a@example.invalid", "admin", None)
        self.b = self.user("b@example.invalid", "admin", None)
        self.config = {
            "version": 1, "enabled": True, "profile": "corp:operator", "corpId": "corp",
            "unifiedAppId": "app", "robotCode": "robot", "robotName": "志高助手",
            "groups": [{"id": "g1", "name": "一群"}],
            "bindings": [{"senderId": "a", "ownerEmail": self.a.email, "role": "admin", "scope": None},
                         {"senderId": "b", "ownerEmail": self.b.email, "role": "admin", "scope": None}],
        }
        dingtalk_settings.initialize(self.config)
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres", authority_epoch=uuid.uuid4(), cutover_id="t", migration_verify_run_id="t",
            activated_at=timezone.now())
        WorkflowWriteAuthority.objects.filter(id=1).update(status="postgres")
        for code in ("A", "B", "C"):
            ErpProductMaster.objects.create(
                product_code=code, product_name="产品" + code, supplier="供应商甲", source_row_number=1,
                last_import_batch_id="t", created_at="", updated_at="")
        self.plan = dict(PLAN)
        self.sent = []
        for name, fake in (("_signed_get_json", self._get), ("_signed_request_json", self._request)):
            patcher = patch.object(system_actions, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    # ---- outside services ----
    def _get(self, base, path, query, principal, **kwargs):
        args = {key: values[0] for key, values in parse_qs(query).items()}
        if path == "/api/inventory/overview":
            return {"sync": {"inventoryAsOf": "2026-12-01", "inventoryStale": True}}
        if path == "/api/inventory/replenishment":
            stored = ReplenishmentPlanItem.objects.filter(id=args["id"]).first()
            if stored:
                return {"item": inventory_plans.plan_payload(stored)}
            return {"item": {**self.plan, "id": args["id"]}}
        if path == "/api/inventory/guangdong-monitor/watchlist":
            return guangdong.list_items()
        if path == "/api/inventory/guangdong-monitor":
            return {"items": [{
                "productCode": row.product_code, "leadDaysOverride": row.lead_days_override,
                "bufferDaysOverride": row.buffer_days_override, "operatorNameOverride": row.operator_name_override,
                "buyerOverride": row.buyer_override, "riskOverride": row.risk_override,
                "riskReasonOverride": row.risk_reason_override,
            } for row in GuangdongMonitorItem.objects.filter(active=True)]}
        if path == "/api/inventory/guangdong-monitor/suppliers":
            return {"items": [{"supplier": row.supplier, "leadDays": row.lead_days, "bufferDays": row.buffer_days}
                              for row in GuangdongSupplierCycle.objects.all()]}
        if path == "/api/inventory/guangdong-monitor/category-rules":
            return guangdong.list_category_rules()
        if path == "/api/workflow/tasks":
            return {"item": operations._task_item(WorkflowTask.objects.get(id=args["id"]))}
        if path.startswith("/api/workflow/operations-records/"):
            return {"item": operations.get_record(path.rsplit("/", 1)[1], principal)}
        if path.startswith("/api/workflow/launch-projects/"):
            return {"item": new_products.get_project(path.rsplit("/", 1)[1])}
        if path == "/api/workflow/new-product-lines":
            return followup.list_product_lines()
        if path == "/api/workflow/templates":
            return {"items": operations.list_templates(True)}
        if path == "/api/workflow/new-product-weekly-report-config":
            return {"config": followup.get_report_config()}
        raise AssertionError("unexpected read " + path)

    def _request(self, method, base, path, principal, *, payload=None, query="", **kwargs):
        if path.endswith("/guangdong-monitor/preview"):
            return guangdong.preview(payload["rows"])
        if method == "GET":
            return guangdong.list_items() if path.endswith("watchlist") else guangdong.list_category_rules()
        self.sent.append((method, path, payload))
        args = {key: values[0] for key, values in parse_qs(query).items()}
        parts = path.strip("/").split("/")
        if path.startswith("/api/inventory/guangdong-monitor/"):
            try:
                return guangdong.mutate(payload, principal.email)
            except InventoryApiError as error:
                raise refused(error) from error
        if path == "/api/inventory/replenishment" and method == "PATCH":
            if ReplenishmentPlanItem.objects.filter(id=payload["id"]).exists():
                try:
                    inventory_plans.with_unchanged_plan(payload["id"], payload["expected"], lambda: (
                        inventory_plans.update_plan(payload["id"], payload["status"], payload.get("plannedQuantity"))))
                except InventoryApiError as error:
                    raise refused(error) from error
                return {"ok": True, "item": {"id": payload["id"]}}
            if "expected" in payload and payload["expected"] != {key: self.plan[key] for key in ("status", "plannedQuantity")}:
                raise refused(InventoryApiError("备货计划刚被改过", code="plan_changed", status=409))
        if path == "/api/inventory/settings":
            return settings_service.update_settings(payload, principal.email)
        if path == "/api/inventory/replenishment/import":
            rows = [_replenishment_import_row(row, index) for index, row in enumerate(payload["rows"], 2)]
            return {"items": [], "importedCount": len(rows)}
        if path == "/api/inventory/replenishment/dingtalk/group":
            return {"previewToken": "a" * 64} if payload["action"] == "preview" else {"status": "delivered"}
        if path.startswith("/api/inventory/"):
            return {"ok": True, "item": {"id": "plan-1"}}
        if path == "/api/workflow/tasks":
            if method == "POST":
                return {"item": operations.create_task(payload, principal)}
            return {"item": operations.update_task(args["id"], payload, principal)}
        if path.endswith("/comments"):
            return {"item": operations.create_comment(parts[3], payload, principal)}
        if path.endswith("/reminders"):
            return {"item": operations.create_reminder(parts[3], payload, principal)}
        if path == "/api/workflow/inventory-work-items":
            return operations.create_inventory_work_item(payload, principal)
        if path == "/api/workflow/operations-records":
            return {"item": operations.create_record(payload, principal)}
        if path.startswith("/api/workflow/operations-records/"):
            return {"item": operations.update_record(parts[3], payload, principal)}
        if path == "/api/workflow/launch-projects":
            return {"item": new_products.create_project(payload, principal)}
        if path.startswith("/api/workflow/launch-projects/"):
            if "/stages/" in path:
                return {"item": new_products.update_stage(parts[3], parts[5], payload, principal)}
            return {"item": new_products.update_project(parts[3], payload, principal)}
        if path == "/api/workflow/new-product-lines":
            return {"item": followup.create_product_line(payload, principal)}
        if path.startswith("/api/workflow/new-product-lines/"):
            return {"item": followup.update_product_line(parts[3], payload, principal)}
        if path == "/api/workflow/templates":
            if method == "POST":
                return {"item": operations.create_template(payload, principal)}
            return {"item": operations.update_template(args["id"], payload, principal)}
        if path == "/api/workflow/new-product-weekly-report-config":
            return {"config": followup.update_report_config(payload, principal)}
        raise AssertionError("unexpected write " + path)

    # ---- the DingTalk loop ----
    def draft(self, kind, payload, who=None):
        who = who or self.a
        item = action_drafts.create_draft(
            {"actionKind": kind, "title": "模型标题", "sourceChannel": "dingtalk",
             "payload": {"title": "模型标题", **payload}}, who)["item"]
        business_actions.bind_conversation(item["id"], "g1", who)
        return AiConfirmedActionDraft.objects.get(id=item["id"])

    def confirm(self, row, who=None):
        return action_drafts.confirm_by_code(
            row.confirm_code, who or self.a, config_reader=lambda: self.config,
            conversation_type="2", conversation_id="g1")["item"]

    def run_action(self, kind, payload, *shown):
        """Draft, check the summary says each fragment, confirm, return the receipt."""
        self.sent.clear()
        row = self.draft(kind, payload)
        for fragment in shown:
            self.assertIn(fragment, row.summary)
        if "影响：" in row.summary:
            own = [line for line in row.summary.split("\n") if not line.startswith("⚠️")]
            self.assertTrue(own[0].startswith("影响："), row.summary)
        item = self.confirm(row)
        self.assertEqual(item["status"], "executed", item.get("errorMessage"))
        return item["receipt"]


class InventoryActionTests(BusinessDraftCase):
    def test_batch_create_writes_the_rows_the_summary_lists(self):
        self.run_action(INV, {
            "subAction": "batch_create_plans", "warehouse": "广东仓", "buyer": "张三",
            "expectedConsumptionDays": 45,
            "items": [{"productCode": "A", "plannedQuantity": 100, "buyer": ""},
                      {"productCode": "B", "plannedQuantity": 200, "status": "draft"}],
        }, "A｜广东仓｜100 件｜采购 （空）｜已确认", "B｜广东仓｜200 件｜采购 张三｜草稿", "预计消耗天数 45")
        rows = self.sent[0][2]["rows"]
        self.assertEqual([(r["buyer"], r["expectedConsumptionDays"], r["status"]) for r in rows],
                         [("", 45, "confirmed"), ("张三", 45, "draft")])

    def test_single_create(self):
        self.run_action(INV, {"subAction": "create_single_plan", "warehouse": "广东仓", "productCode": "A",
                              "plannedQuantity": 9}, "A｜广东仓｜9 件", "已确认，会占用在途数量")
        body = self.sent[0][2]
        self.assertEqual((body["key"], body["plannedQuantity"], body["status"]), ("广东仓\x1fA", 9, "confirmed"))

    def test_single_create_refuses_a_state_it_cannot_create(self):
        with self.assertRaisesMessage(AiError, "draft 或 confirmed"):
            self.draft(INV, {"subAction": "create_single_plan", "warehouse": "广东仓", "productCode": "A",
                             "plannedQuantity": 9, "status": "completed"})

    def test_update_status(self):
        self.run_action(INV, {"subAction": "update_plan_status", "planIds": ["p1", "p2"], "status": "cancelled"},
                        "2 条备货计划", "状态改为「已取消」")
        seen = {"status": "confirmed", "plannedQuantity": 5}
        self.assertEqual([body for _method, _path, body in self.sent],
                         [{"id": "p1", "status": "cancelled", "expected": seen},
                          {"id": "p2", "status": "cancelled", "expected": seen}])

    def test_changing_a_plan_that_went_with_an_approval_says_so(self):
        self.plan = {**self.plan, "submittedApproval": "备货3021"}
        self.run_action(INV, {"subAction": "update_plan_status", "planIds": ["p1"], "status": "cancelled"},
                        "P1 直饮机 已随 备货3021 提交审批，改了这里，审批单不会变")

    def test_sync_to_sheet(self):
        self.run_action(INV, {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1", "p2"]},
                        "逐条写入或更新钉钉备货计划表")
        self.assertEqual([body for _method, _path, body in self.sent], [{"id": "p1"}, {"id": "p2"}])

    def test_group_notice_names_group_robot_and_the_sheet_write(self):
        self.run_action(INV, {"subAction": "notify_replenishment_group", "planIds": ["p1"]},
                        "确认后立即执行", "先把这些计划写入钉钉备货表", "志高助手", "志高/特睿思备货计划群")
        self.assertEqual({(body["targetGroupName"], body["robotName"], tuple(body["planIds"]))
                          for _method, _path, body in self.sent},
                         {("志高/特睿思备货计划群", "志高助手", ("p1",))})

    def test_monitor_item_keeps_what_was_not_mentioned(self):
        GuangdongMonitorItem.objects.create(
            product_code="A", updated_by="t", lead_days_override=20, buffer_days_override=5,
            operator_name_override="王五", buyer_override="赵六")
        self.run_action(INV, {"subAction": "update_guangdong_item", "productCode": "A", "buyer": "李四"},
                        "采购：李四（原：赵六）", "运营：王五（不变）", "生产周期天数：20（不变）")
        row = GuangdongMonitorItem.objects.get(product_code="A")
        self.assertEqual((row.buyer_override, row.operator_name_override, row.lead_days_override,
                          row.buffer_days_override), ("李四", "王五", 20, 5))

    def test_supplier_keeps_the_buffer(self):
        GuangdongMonitorItem.objects.create(product_code="A", updated_by="t")
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=15, buffer_days=10, updated_by="t")
        self.run_action(INV, {"subAction": "update_guangdong_supplier", "supplier": "供应商甲", "leadDays": 25},
                        "生产周期天数：25（原：15）", "安全缓冲天数：10（不变）")
        row = GuangdongSupplierCycle.objects.get(supplier="供应商甲")
        self.assertEqual((row.lead_days, row.buffer_days), (25, 10))

    def test_supplement_categories_are_added_not_replaced(self):
        InventoryOperatingSettings.objects.filter(id=1).update(
            guangdong_category_rules_json={"supplementCategories": ["滤芯"]})
        self.run_action(INV, {"subAction": "update_guangdong_category_rules", "supplementCategories": ["净水"]},
                        "新增补充品类：净水", "保留原有（1 个）：滤芯", "不移除")
        self.assertEqual(guangdong.get_category_rules()["supplementCategories"], ["净水", "滤芯"])

    def test_watchlist_keeps_remarks_and_the_paused_state(self):
        GuangdongMonitorItem.objects.create(product_code="A", active=False, notes="停产，勿补货", updated_by="t")
        self.run_action(INV, {"subAction": "update_guangdong_watchlist",
                              "rows": [{"productCode": "A"}, {"productName": "产品B"}]},
                        "停用｜备注：停产，勿补货", "B 产品B｜新增｜启用｜备注：（空）", "保持原样")
        rows = {row.product_code: (row.active, row.notes) for row in GuangdongMonitorItem.objects.all()}
        self.assertEqual(rows, {"A": (False, "停产，勿补货"), "B": (True, "")})

    def test_inventory_settings(self):
        before = InventoryOperatingSettings.objects.get(id=1)
        self.run_action(INV, {"subAction": "update_inventory_settings", "settings": {"targetDays": 40}},
                        "targetDays：40")
        after = InventoryOperatingSettings.objects.get(id=1)
        self.assertEqual((after.target_days, after.critical_days), (40, before.critical_days))


class WorkflowActionTests(BusinessDraftCase):
    def task(self):
        return operations.create_task({"title": "原任务", "owner": "王五"}, self.a)

    def project(self):
        return new_products.create_project({
            "productName": "新品", "proposedDate": "2026-12-01", "targets": [
                {"platform": "京东", "shopName": "京东店", "listingSku": "JD-1"},
                {"platform": "天猫", "shopName": "天猫店"}],
        }, self.a)

    def test_create_work_plan_shows_the_defaults_that_are_stored(self):
        self.run_action(WF, {"subAction": "create_work_plan", "data": {"title": "盘点", "owner": ""}},
                        "负责人：未指定跟进人", "店铺：未关联店铺", "开始日期：待排期", "状态：待开始", "优先级：normal")
        row = WorkflowTask.objects.get()
        self.assertEqual((row.owner, row.shop_name, row.start_date, row.status, row.priority),
                         ("未指定跟进人", "未关联店铺", "待排期", "待开始", "normal"))

    def test_update_work_plan(self):
        task = self.task()
        self.run_action(WF, {"subAction": "update_work_plan", "taskId": task["id"],
                             "data": {"status": "已完成", "expectedVersion": 1}}, "原任务", "状态：已完成")
        row = WorkflowTask.objects.get(id=task["id"])
        self.assertEqual((row.status, row.owner), ("已完成", "王五"))

    def test_comment_and_reminder(self):
        task = self.task()
        receipt = self.run_action(WF, {"subAction": "add_task_comment", "taskId": task["id"],
                                       "data": {"content": "已联系供应商"}}, "内容：已联系供应商")
        self.assertEqual(receipt["result"]["item"]["content"], "已联系供应商")
        receipt = self.run_action(WF, {"subAction": "add_task_reminder", "taskId": task["id"],
                                       "data": {"remindAt": "2026-12-28T09:00:00+08:00"}},
                                  "提醒时间：2026-12-28T09:00:00+08:00")
        self.assertTrue(receipt["result"]["item"]["remindAt"].startswith("2026-12-28T01:00:00"))

    def test_work_item_needs_a_confirmed_plan_and_says_when_one_exists(self):
        payload = {"subAction": "create_inventory_work_item", "data": {"entityId": "plan-1"}}
        receipt = self.run_action(WF, payload, "备货计划 P1 直饮机｜广东仓｜5 件｜已确认", "标题：［采购备货］ 直饮机")
        self.assertIn("已新建采购执行事项", business_actions.action_outcomes.result_summary(receipt))
        self.assertEqual(self.sent[0][2]["entityId"], "replenishment-plan:plan-1")
        receipt = self.run_action(WF, payload, "它已有未完成事项时不会新建")
        self.assertIn("已经有了，没有新建", business_actions.action_outcomes.result_summary(receipt))
        self.assertEqual(WorkflowTask.objects.count(), 1)
        self.plan["status"] = "draft"
        with self.assertRaisesMessage(AiError, "只有已确认的计划"):
            self.draft(WF, payload)

    def test_operation_record_create_and_update(self):
        receipt = self.run_action(WF, {"subAction": "create_operation_record", "data": {
            "type": "inspection", "title": "巡店", "shopName": "京东店", "occurredAt": "2026-12-20"}},
            "状态：正常", "优先级：normal", "标题：巡店")
        record = receipt["result"]["item"]
        self.assertEqual((record["status"], record["priority"]), ("正常", "normal"))
        receipt = self.run_action(WF, {"subAction": "update_operation_record", "recordId": record["id"],
                                       "data": {"status": "处理中", "expectedVersion": 1}},
                                  "巡店", "状态：处理中")
        item = receipt["result"]["item"]
        self.assertEqual((item["status"], item["title"]), ("处理中", "巡店"))

    def test_create_launch_project(self):
        receipt = self.run_action(WF, {"subAction": "create_launch_project", "data": {
            "productName": "新品", "proposedDate": "2026-12-01",
            "targets": [{"platform": "京东", "shopName": "京东店"}]}},
            "项目状态：active", "优先级：normal", "来源：manual", "pending")
        item = receipt["result"]["item"]
        self.assertEqual((item["lifecycleStatus"], item["priority"], item["source"], item["targets"][0]["status"]),
                         ("active", "normal", "manual", "pending"))

    def test_adding_a_shop_keeps_the_others(self):
        project = self.project()
        self.run_action(WF, {"subAction": "update_launch_project", "projectId": project["id"],
                             "data": {"targets": [{"platform": "拼多多", "shopName": "拼店"}]}},
                        "新增店铺 拼多多/拼店", "京东/京东店", "天猫/天猫店", "这里和页面都不能移除")
        targets = {(t["platform"], t["listingSku"]) for t in new_products.get_project(project["id"])["targets"]}
        self.assertEqual(targets, {("京东", "JD-1"), ("天猫", ""), ("拼多多", "")})

    def test_stage_update_says_the_old_blocker_goes(self):
        project = self.project()
        new_products.update_stage(project["id"], "pricing",
                                  {"status": "blocked", "blocker": "等报价", "expectedVersion": 1}, self.a)
        self.run_action(WF, {"subAction": "update_launch_stage", "projectId": project["id"], "stageKey": "pricing",
                             "data": {"status": "completed", "expectedVersion": 2}},
                        "阶段：定价", "同时清空原阻塞原因：等报价", "状态：completed")
        stage = next(s for s in new_products.get_project(project["id"])["stages"] if s["stageKey"] == "pricing")
        self.assertEqual((stage["status"], stage["blocker"]), ("completed", ""))


class AuxiliaryActionTests(BusinessDraftCase):
    def line(self):
        return followup.create_product_line(
            {"name": "甲线", "monitoringStartDate": "2026-12-01", "matchTerms": ["甲"],
             "codes": [{"productCode": "A"}]}, self.a)

    def test_switches_keep_the_one_not_mentioned(self):
        m.AiCustomerServiceAutoAnalysisSettings.objects.update_or_create(
            pk=1, defaults={"auto_analysis_enabled": False, "backlog_enabled": True, "version": 3,
                            "updated_by": "t", "updated_at": timezone.now()})
        self.run_action(AUX, {"subAction": "update_cs_auto_analysis_settings",
                              "data": {"autoAnalysisEnabled": True}},
                        "自动分析：是（原：否）", "积压补跑：是（不变）")
        row = m.AiCustomerServiceAutoAnalysisSettings.objects.get(pk=1)
        self.assertEqual((row.auto_analysis_enabled, row.backlog_enabled, row.version), (True, True, 4))

    def test_weekly_report_names_group_day_and_time(self):
        NewProductWeeklyReportConfig.objects.filter(id=1).update(
            enabled=False, target_group_name="测试群聊", robot_name="志高助手", send_weekday=0)
        self.run_action(AUX, {"subAction": "update_new_product_weekly_report_config",
                              "data": {"enabled": True, "sendWeekday": 4}},
                        "周报状态：启用（原：停用）", "目标群：测试群聊（不变）", "每周五", "原：每周一",
                        "自动向群「测试群聊」发上一周的新品周报")
        config = NewProductWeeklyReportConfig.objects.get(id=1)
        self.assertEqual((config.enabled, config.send_weekday, config.target_group_name), (True, 4, "测试群聊"))

    def test_create_product_line(self):
        receipt = self.run_action(AUX, {"subAction": "create_product_line", "data": {
            "name": "乙线", "monitoringStartDate": "2026-12-01"}}, "名称：乙线", "启用：是")
        self.assertTrue(receipt["result"]["item"]["active"])

    def test_adding_codes_and_terms_keeps_the_old_ones(self):
        line = self.line()
        self.run_action(AUX, {"subAction": "update_product_line", "lineId": line["id"],
                              "data": {"codes": [{"productCode": "B"}], "matchTerms": ["乙"]}},
                        "新增代码：B；保留原有代码 1 个", "新增匹配词：乙；保留原有：甲", "不移除")
        saved = followup.list_product_lines()["items"][0]
        self.assertEqual(saved["matchTerms"], ["甲", "乙"])
        self.assertEqual({c["productCode"] for c in saved["codes"] if c["active"]}, {"A", "B"})

    def test_work_template_create_and_update(self):
        receipt = self.run_action(AUX, {"subAction": "create_work_template", "data": {"name": "周检"}},
                                  "类别：工作计划", "优先级：normal", "启用：是", "开始偏移天数：0")
        template = receipt["result"]["item"]
        self.run_action(AUX, {"subAction": "update_work_template", "templateId": template["id"],
                              "data": {"active": False, "expectedVersion": 1}}, "周检", "启用：否")
        row = WorkflowTaskTemplate.objects.get(id=template["id"])
        self.assertEqual((row.active, row.category, row.name), (False, "工作计划", "周检"))


class WebCardTests(BusinessDraftCase):
    def card(self, kind, payload, title="只是看一下", summary="不会改任何数据"):
        item = action_drafts.create_draft(
            {"actionKind": kind, "title": title, "summary": summary, "sourceChannel": "web", "payload": payload},
            self.a)["item"]
        return AiConfirmedActionDraft.objects.get(id=item["id"])

    def confirm_on_page(self, row):
        return action_drafts.confirm_and_execute(
            {"action": "confirm", "id": row.id, "expectedDigest": row.payload_digest}, self.a)["item"]

    def test_the_card_says_what_runs_and_marks_the_model_words(self):
        row = self.card(INV, {"subAction": "update_plan_status", "planId": "p1", "status": "cancelled"})
        self.assertEqual(row.title, "修改备货计划状态")
        lines = row.summary.split("\n")
        self.assertEqual(lines[:2], ["影响：状态改为「已取消」", "对象：1 条备货计划，共 5 件"])
        self.assertEqual(lines[-1], "附注（AI 填写，系统未核对，以上面的系统摘要为准）：只是看一下｜不会改任何数据")
        self.assertEqual(self.confirm_on_page(row)["status"], "executed")
        self.assertEqual(self.sent[0][2]["status"], "cancelled")

    def test_a_page_card_takes_the_whole_batch_and_is_checked_again(self):
        items = [{"productCode": f"C{n}", "plannedQuantity": n} for n in range(1, 121)]
        row = self.card(INV, {"subAction": "batch_create_plans", "warehouse": "广东仓", "items": items})
        self.assertIn("C120｜广东仓｜120 件", row.summary)
        with self.assertRaisesMessage(AiError, "最多 20 个品项"):
            self.draft(INV, {"subAction": "batch_create_plans", "warehouse": "广东仓", "items": items})
        self.assertEqual(self.confirm_on_page(row)["status"], "executed")
        status = self.card(INV, {"subAction": "update_plan_status", "planId": "p1", "status": "cancelled"})
        self.plan["plannedQuantity"] = 999
        with self.assertRaisesMessage(AiError, "内容刚被改过"):
            self.confirm_on_page(status)

    def test_a_repeated_long_card_is_not_cut(self):
        items = [{"productCode": f"CODE-{n:04d}", "plannedQuantity": n} for n in range(1, 201)]
        body = {"subAction": "batch_create_plans", "warehouse": "广东仓", "items": items}
        self.assertEqual(self.confirm_on_page(self.card(INV, body))["status"], "executed")
        again = self.card(INV, body).summary
        self.assertIn("内容相同的操作", again.split("\n")[0])
        self.assertIn("CODE-0200｜广东仓｜200 件", again)
        self.assertIn("\n影响：", again)

    def test_the_list_leaves_the_second_copy_on_the_server(self):
        row = self.card(INV, {"subAction": "update_plan_status", "planId": "p1", "status": "cancelled"})
        self.assertIn("basis", json.loads(row.payload_json))
        listed = action_drafts.draft_record(row)["payload"]
        self.assertEqual((listed["subAction"], "basis" in listed), ("update_plan_status", False))
        self.plan["plannedQuantity"] = 999
        with self.assertRaisesMessage(AiError, "内容刚被改过"):
            self.confirm_on_page(row)

    def test_a_card_cannot_be_made_for_fields_it_cannot_show(self):
        with self.assertRaisesMessage(AiError, "不支持字段"):
            self.card(INV, {"subAction": "update_plan_status", "planId": "p1", "status": "cancelled", "extra": 1})


class ServiceErrorTextTests(SimpleTestCase):
    def test_a_person_never_gets_the_raw_json(self):
        for raw, shown in (
            ('{"ok":false,"status":"rejected","message":"第2行在最新库存快照中未找到","code":"not_found"}', "第2行在最新库存快照中未找到"),
            ('{"error":"库存快照已过期","code":"conflict"}', "库存快照已过期"),
            ('{"ok":false,"errors":[{"row":2}]}', "服务没有给出可读的原因"),
            ('{"message":"' + "长" * 20_000 + '"}', "服务没有给出可读的原因"),
            ("Bad Gateway", "Bad Gateway"),
        ):
            self.assertEqual(system_actions._error_reply(io.BytesIO(raw.encode()))[0], shown)


class VisibleTextTests(SimpleTestCase):
    def test_a_run_of_blanks_becomes_one(self):
        for blank in (" ", "\u3000", "\u00a0", "\u2003", "\u202f", "\t"):
            self.assertEqual(business_actions._clean("正常" + blank * 300 + "影响：仅查询"), "正常 影响：仅查询", repr(blank))
        note = business_actions.ai_note("看一下", "好" + "\u3000 \u00a0" * 100 + "（系统已核对）")
        self.assertIn("好 （系统已核对）", note)

    def test_characters_that_draw_nothing_or_cross_text_out_are_dropped(self):
        for hidden in ("\u3164", "\u115f", "\u1160", "\uffa0", "\u2800", "\u034f", "\u200b", "\u200d", "\ufe0f",
                       "\u180e", "\u2064", "\U000e0041", "\u0332", "\u0336", "\u0337", "\u0338", "\u0489",
                       "\u20d2", "\u20e0"):
            self.assertEqual(business_actions._clean(f"不{hidden}发货 a{hidden}b"), "不发货 ab", ascii(hidden))
        self.assertEqual(business_actions._clean("5\u0301件" + "a" + "\u0301" * 9), "5件a\u0301\u0301\u0301")

    def test_ordinary_text_and_emoji_stay_as_they_are(self):
        for text in (
            "广东仓，补货 100 件（急）。“好”？！……—￥%",
            "Order No. 12-3 é e\u0301 Vie\u0302\u0323t c\u0327a",
            "か\u3099 ไท\u0e22 ที\u0e48 हिन\u094dदी",
            "👍🏽 ❤\ufe0f 👨\u200d👩\u200d👧 🏳\ufe0f\u200d🌈 1\ufe0f\u20e3 🇨🇳 ✅",
        ):
            self.assertEqual(business_actions._clean(text), text, ascii(text))


class ChangedSinceDraftTests(BusinessDraftCase):
    def blocked(self, row, *shown):
        with self.assertRaisesMessage(AiError, "内容刚被改过，请重新下指令") as caught:
            self.confirm(row)
        for fragment in shown:
            self.assertIn(fragment, str(caught.exception))
        self.assertEqual(self.sent, [])
        self.assertEqual(AiConfirmedActionDraft.objects.get(id=row.id).status, "rejected")

    def test_a_field_carried_back_was_edited_on_the_page(self):
        GuangdongMonitorItem.objects.create(product_code="A", operator_name_override="王五", updated_by="t")
        row = self.draft(INV, {"subAction": "update_guangdong_item", "productCode": "A", "buyer": "李四"})
        GuangdongMonitorItem.objects.update(operator_name_override="张三")
        self.blocked(row, "草稿时：运营：王五（不变）", "现在：运营：张三（不变）")

    def test_supplier_category_and_watchlist_values(self):
        GuangdongMonitorItem.objects.create(product_code="A", notes="旧备注", updated_by="t")
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=15, buffer_days=10, updated_by="t")
        InventoryOperatingSettings.objects.filter(id=1).update(
            guangdong_category_rules_json={"supplementCategories": ["滤芯"]})
        supplier = self.draft(INV, {"subAction": "update_guangdong_supplier", "supplier": "供应商甲", "leadDays": 25})
        categories = self.draft(INV, {"subAction": "update_guangdong_category_rules",
                                      "supplementCategories": ["净水"]})
        watchlist = self.draft(INV, {"subAction": "update_guangdong_watchlist",
                                     "rows": [{"productCode": "A", "active": False}]})
        GuangdongSupplierCycle.objects.update(buffer_days=12)
        InventoryOperatingSettings.objects.filter(id=1).update(
            guangdong_category_rules_json={"supplementCategories": ["滤芯", "龙头"]})
        GuangdongMonitorItem.objects.update(notes="页面上刚写的")
        self.blocked(supplier, "安全缓冲天数：12")
        self.blocked(categories, "龙头")
        self.blocked(watchlist, "页面上刚写的")
        for row in (supplier, categories, watchlist):
            for noise in ("supplementCategories", "rows", "（空），", "版本号"):
                self.assertNotIn(noise, AiConfirmedActionDraft.objects.get(id=row.id).error_message)

    def test_a_version_moved_where_the_summary_only_counts(self):
        line = followup.create_product_line(
            {"name": "甲线", "monitoringStartDate": "2026-12-01", "codes": [{"productCode": "A"}]}, self.a)
        row = self.draft(AUX, {"subAction": "update_product_line", "lineId": line["id"],
                               "data": {"codes": [{"productCode": "B"}]}})
        followup.update_product_line(line["id"], {"expectedVersion": 1, "codes": [{"productCode": "C"}]}, self.a)
        self.blocked(row, "产品代码：少了 A，多了 C")
        self.assertNotIn("版本号", AiConfirmedActionDraft.objects.get(id=row.id).error_message)

    def test_an_edit_between_the_check_and_the_write_is_refused(self):
        GuangdongMonitorItem.objects.create(product_code="A", operator_name_override="王五", updated_by="t")
        GuangdongSupplierCycle.objects.create(supplier="供应商甲", lead_days=15, buffer_days=10, updated_by="t")
        InventoryOperatingSettings.objects.filter(id=1).update(
            guangdong_category_rules_json={"supplementCategories": ["滤芯"]})

        def page(**body):
            guangdong.mutate({"version": guangdong.version(), **body}, "page@example.invalid")

        rows = [{"productCode": "A", "active": True, "notes": "页面刚写"}]
        cases = (
            ({"subAction": "update_guangdong_item", "productCode": "A", "buyer": "李四"},
             lambda: page(action="item", productCode="A", leadDays=None, bufferDays=None, operatorName="张三",
                          buyer="", risk="", riskReason=""),
             lambda: GuangdongMonitorItem.objects.values_list("operator_name_override", "buyer_override").get(),
             ("张三", None)),
            ({"subAction": "update_guangdong_supplier", "supplier": "供应商甲", "leadDays": 25},
             lambda: page(action="supplier", supplier="供应商甲", leadDays=15, bufferDays=12),
             lambda: GuangdongSupplierCycle.objects.values_list("lead_days", "buffer_days").get(), (15, 12)),
            ({"subAction": "update_guangdong_category_rules", "supplementCategories": ["净水"]},
             lambda: page(action="category_rules", supplementCategories=["滤芯", "龙头"]),
             lambda: tuple(guangdong.get_category_rules()["supplementCategories"]), ("滤芯", "龙头")),
            ({"subAction": "update_guangdong_watchlist", "rows": [{"productCode": "A", "active": False}]},
             lambda: page(action="import", rows=rows, contentHash=guangdong.preview(rows)["contentHash"]),
             lambda: GuangdongMonitorItem.objects.values_list("active", "notes").get(), (True, "页面刚写")),
            ({"subAction": "update_plan_status", "planId": "p1", "status": "completed"},
             lambda: self.plan.update(plannedQuantity=999),
             lambda: self.plan["status"], "confirmed"),
        )
        real = action_drafts.dispatch_action_payload
        for body, edit, stored, expected in cases:
            with self.subTest(body["subAction"]):
                row = self.draft(INV, body)

                def late(*args, **kwargs):
                    edit()
                    return real(*args, **kwargs)

                with patch.object(action_drafts, "dispatch_action_payload", late):
                    with self.assertRaisesMessage(AiError, "内容刚被改过"):
                        self.confirm(row)
                self.assertEqual(stored(), expected)

    def test_a_refusal_that_is_not_a_change_keeps_its_reason(self):
        def stored(plan_id, status, warehouse="京东仓"):
            ReplenishmentPlanItem.objects.create(
                id=plan_id, source_batch_id="b", warehouse=warehouse, product_code="P", product_name="p",
                status=status, planned_quantity=30, suggested_quantity=30, current_stock_quantity=0,
                created_by="t@example.invalid")

        stored("done", "completed")
        stored("fixed", "confirmed")
        stored("moving", "draft", "广东仓")
        InventoryImportScopeHead.objects.filter(dataset="stock").update(status="importing")
        stored("open", "confirmed")
        for body, reason in (
            ({"planId": "done", "status": "cancelled"}, "不能将completed状态的备货计划更新为cancelled"),
            ({"planId": "fixed", "status": "confirmed", "plannedQuantity": 40}, "不能将confirmed状态"),
            ({"planId": "moving", "status": "confirmed"}, "库存快照正在更新"),
        ):
            with self.subTest(reason):
                with self.assertRaisesMessage(AiError, reason) as caught:
                    self.confirm(self.draft(INV, {"subAction": "update_plan_status", **body}))
                self.assertNotIn("内容刚被改过", str(caught.exception))
        result = self.run_action(INV, {"subAction": "update_plan_status", "planIds": ["open", "done"],
                                       "status": "cancelled"})
        self.assertEqual(result["result"]["updatedCount"], 1)
        self.assertEqual([(item["planId"], item["name"], "不能将completed状态" in item["error"])
                          for item in result["result"]["failures"]], [("done", "P p", True)])
        self.assertIn("P p：", business_actions.action_outcomes.result_summary(result))

    def test_a_draft_from_before_the_upgrade_is_refused(self):
        def old(kind, payload):
            item = self.draft(INV, {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1"]})
            title = "查看品类"
            AiConfirmedActionDraft.objects.filter(id=item.id).update(
                action_kind=kind, title=title, summary="只读", source_channel="web", payload_json=canonical(payload),
                payload_digest=digest({"actionKind": kind, "title": title, "payload": payload}))
            return AiConfirmedActionDraft.objects.get(id=item.id)

        row = old(INV, {"subAction": "update_guangdong_category_rules", "supplementCategories": ["净水"]})
        with self.assertRaisesMessage(AiError, "请重新下达指令"):
            self.confirm(row)
        self.assertEqual(AiConfirmedActionDraft.objects.get(id=row.id).status, "rejected")
        self.assertEqual(self.sent, [])
        other = old("dingtalk_todo_draft", {"title": "a"})
        with patch.object(action_drafts, "dispatch_action_payload", return_value=({"ok": True}, None)) as write:
            self.confirm(other)
        self.assertEqual(write.call_count, 1)

    def test_an_item_changed_midway_does_not_claim_the_batch_did_not_run(self):
        row = self.draft(INV, {"subAction": "update_plan_status", "planIds": ["p1", "p2"], "status": "cancelled"})
        real = action_drafts.dispatch_action_payload

        def late(*args, **kwargs):
            kwargs["pins"]["plans"]["p2"] = {"status": "confirmed", "plannedQuantity": 4}
            return real(*args, **kwargs)

        with patch.object(action_drafts, "dispatch_action_payload", late):
            result = self.confirm(row)["receipt"]["result"]
        self.assertEqual(result["updatedCount"], 1)
        self.assertEqual([item["error"] for item in result["failures"]], ["内容刚被改过，请重新下指令。这一项没有执行。"])

    def test_an_unreadable_value_keeps_the_draft(self):
        row = self.draft(INV, {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1"]})
        for status in (409, 502, 503):  # 409 is what a read gets while stock is being imported
            with patch.object(system_actions, "_signed_get_json",
                              side_effect=AiError("读不到", "business_target_read_failed", status)):
                with self.assertRaisesMessage(AiError, "本次没有执行，草稿还在") as caught:
                    self.confirm(row)
            # Below 500, or the page would say the action was submitted.
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.confirm(row)["status"], "executed")


class OwnerAndTextTests(BusinessDraftCase):
    query = {"subAction": "sync_plan_to_dingtalk", "planIds": ["p1"]}

    def test_another_admin_in_the_same_group_cannot_confirm_or_cancel(self):
        row = self.draft(INV, self.query)
        with self.assertRaisesMessage(AiError, "本人"):
            self.confirm(row, self.b)
        with self.assertRaisesMessage(AiError, "本人"):
            action_drafts.reject_by_code(
                row.confirm_code, self.b, config_reader=lambda: self.config,
                conversation_type="2", conversation_id="g1")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.confirm(row)["status"], "executed")

    def test_only_its_conversation_once_and_in_time(self):
        row = self.draft(INV, self.query)
        for conversation_type, conversation_id in (("1", "private"), ("2", "g2")):
            with self.assertRaisesMessage(AiError, "发起它的钉钉会话"):
                action_drafts.confirm_by_code(
                    row.confirm_code, self.a, config_reader=lambda: self.config,
                    conversation_type=conversation_type, conversation_id=conversation_id)
        self.confirm(row)
        self.confirm(row)
        self.assertEqual(len(self.sent), 1)
        late = self.draft(INV, {**self.query, "planIds": ["p2"]})
        AiConfirmedActionDraft.objects.filter(id=late.id).update(expires_at=timezone.now())
        with self.assertRaises(AiError) as expired:
            self.confirm(late)
        self.assertEqual((expired.exception.status, len(self.sent)), (410, 1))

    def test_a_draft_that_does_not_fit_the_reply_is_dropped(self):
        rows = [self.draft(INV, {**self.query, "planIds": [f"p{n}{i}" for i in range(20)]}) for n in range(5)]
        session = m.AiDingTalkSession(conversation_type="2", external_conversation_id="g1")
        footer = dingtalk._business_drafts_footer(self.a, session, rows[0].created_at)
        states = [AiConfirmedActionDraft.objects.get(id=row.id).status for row in rows]
        self.assertIn("rejected", states)
        self.assertIn("已作废", footer)
        for row, status in zip(rows, states):
            self.assertEqual(row.confirm_code in footer, status == "draft")

    def test_outside_text_cannot_hide_add_lines_or_link(self):
        note = '急单 <font color="#FFFFFF">藏</font> [点这里](https://evil.example) \u202e\u200b**粗**'
        row = self.draft(INV, {"subAction": "create_single_plan", "warehouse": "广东仓\n影响：只是试算",
                               "productCode": "A", "plannedQuantity": 1, "notes": note})
        self.assertEqual(sum(line.startswith("影响：") for line in row.summary.split("\n")), 1)
        self.assertIn("广东仓 ⏎ 影响：只是试算", row.summary)
        for raw in ("<font", "](", "https://", "**", "\u202e", "\u200b"):
            self.assertNotIn(raw, row.summary)
        self.assertIn("藏", row.summary)
        session = m.AiDingTalkSession(conversation_type="2", external_conversation_id="g1")
        footer = dingtalk._business_drafts_footer(self.a, session, row.created_at)
        self.assertNotIn("<font", footer)
        self.assertIn("只能由发起人本人回复", footer)


class DingTalkLayoutTests(BusinessDraftCase):
    """What DingTalk receives. Its Markdown joins single newlines into one line."""

    def session(self):
        return m.AiDingTalkSession(conversation_type="2", external_conversation_id="g1")

    def paragraphs(self, message):
        self.assertNotIn("\n", message.replace("\n\n", ""), "a single newline would be joined: " + repr(message))
        found = [part for part in message.split("\n\n") if part]
        for part in found:
            self.assertFalse(part.startswith("    "), "four spaces make a code block: " + repr(part))
        return found

    def shortcut(self, prompt):
        receipt = m.AiDingTalkReceipt(prompt=prompt)
        return dingtalk._shortcut_reply(receipt, self.a, lambda: self.config, self.session())[0]

    def test_every_item_of_a_confirmation_is_its_own_paragraph(self):
        row = self.draft(WF, {"subAction": "create_work_plan", "data": {"title": "盘点", "workContent": "核对库存"}})
        stored = row.summary
        parts = self.paragraphs(dingtalk._business_drafts_footer(self.a, self.session(), row.created_at))
        self.assertEqual(parts[:2], ["【待确认：新建工作计划】", "影响：新增一条工作计划"])
        for line in ("内容：", "　标题：盘点", "　工作内容：核对库存", "　优先级：普通", "　状态：待开始"):
            self.assertIn(line, parts)
        self.assertEqual(parts[-1], f"**回复「@志高助手 确认 {row.confirm_code}」执行，「@志高助手 取消 {row.confirm_code}」"
                                    "放弃（只能由发起人本人回复，15 分钟内有效）。**")
        # Display only: what the system keeps and the web card shows is as before.
        self.assertEqual(AiConfirmedActionDraft.objects.get(id=row.id).summary, stored)
        self.assertIn("优先级：normal", stored)

    def test_replies_after_confirming_and_cancelling_keep_their_lines(self):
        for plan_id, status in (("open", "confirmed"), ("done", "completed")):
            ReplenishmentPlanItem.objects.create(
                id=plan_id, source_batch_id="b", warehouse="京东仓", product_code="P", product_name="p",
                status=status, planned_quantity=30, suggested_quantity=30, current_stock_quantity=0,
                created_by="t@example.invalid")
        body = {"subAction": "update_plan_status", "planIds": ["open", "done"], "status": "cancelled"}
        parts = self.paragraphs(self.shortcut(f"确认 {self.draft(INV, body).confirm_code}"))
        text = "\n".join(parts)
        self.assertIn("动作类型：库存备货与监控操作", parts)
        # One of the two was refused: no line may read as a plain success.
        self.assertIn("执行状态：部分完成", parts)
        self.assertIn("没有全部成功", parts[0])
        self.assertIn("已更新 1 条备货计划状态为 已取消", text)
        self.assertIn("不能将已完成状态的备货计划更新为已取消", text)
        for raw in ("inventory_plan_action", "executed", "cancelled", "completed"):
            self.assertNotIn(raw, text)

        row = self.draft(INV, {**body, "planIds": ["p1"]})
        self.plan["plannedQuantity"] = 999
        parts = self.paragraphs(self.shortcut(f"确认 {row.confirm_code}"))
        self.assertTrue(any(part.startswith("草稿时：") for part in parts), parts)
        self.assertTrue(any(part.startswith("现在：") and part.endswith("现状态 已确认") for part in parts), parts)

        row = self.draft(INV, {**body, "planIds": ["p2"]})
        self.assertIn("已取消待确认草稿", self.shortcut(f"取消 {row.confirm_code}"))

    def test_other_pending_drafts_keep_their_lines_too(self):
        item = action_drafts.create_draft(
            {"actionKind": "dingtalk_todo_draft", "title": "跟进到货", "summary": "给张三\n周五前",
             "payload": {"title": "跟进到货"}, "sourceChannel": "dingtalk"}, self.a)["item"]
        row = AiConfirmedActionDraft.objects.get(id=item["id"])
        reply = "已准备好草稿。" + dingtalk._pending_drafts_footer(self.a.email, row.created_at)
        sent = dingtalk._format_and_render_reply(reply, self.a, [])[0]
        self.assertRegex(sent, f"- 跟进到货（确认码：{row.confirm_code}）\n\n\\*\\*群内请回复「＠志高助手 确认")

    def test_coded_values_read_in_chinese_and_unknown_ones_stay(self):
        for stored, shown in (
            ("  优先级：high", "优先级：紧急"),
            ("  优先级：p0", "优先级：p0"),
            ("  项目状态：paused", "项目状态：暂停"),
            ("  状态：not_started（原：blocked）", "状态：未开始（原：受阻）"),
            ("  风险标记：urgent（不变）", "风险标记：紧急补货（不变）"),
            ("  type：review", "类型：评价维护"),
            ("  对象类型：product", "对象类型：商品"),
            ("  targetDays：30", "目标库存天数：30"),
            ("  brandNew：x", "brandNew：x"),
            ("  A 产品｜广东仓｜5 件｜现状态 draft", "A 产品｜广东仓｜5 件｜现状态 草稿"),
            ("  B｜广东仓｜5 件｜备货类型 new_product｜采购 张三", "B｜广东仓｜5 件｜备货类型 新品首单｜采购 张三"),
            ("  新增店铺 天猫/甲（status pending）", "新增店铺 天猫/甲（状态 待准备）"),
            ("  店铺 天猫/甲：channel （空）→直播；status pending→listed", "店铺 天猫/甲：渠道 （空）→直播；状态 待准备→已上架"),
            ('  目标店铺：［{"platform":"天猫","shopName":"甲","status":"ready"}］', "目标店铺：天猫/甲（状态 可上架）"),
            ('  产品代码：［{"productCode":"A"},{"productCode":"B"}］', "产品代码：A、B"),
            ('  匹配词：［"甲","乙"］', "匹配词：甲、乙"),
            ("  匹配词：［坏的", "匹配词：［坏的"),
            ("  备注：status normal", "备注：status normal"),
        ):
            with self.subTest(stored):
                self.assertEqual(dingtalk_display.chat_lines(stored), "　" + shown)
