"""库存服务那一半：提交前预览（只读）和“建计划并登记”。快照、钉钉全用假的。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from ai_assistant.policy import canonical
from ai_assistant.system_actions import _signed_internal_headers
from inventory import replenishment_run as run
from inventory.models import InventoryImportScopeHead, ReplenishmentPlanItem, ReplenishmentSubmission
from inventory.tests.test_overview_plan import overview_item
from inventory.tests.test_replenishment_run import RunCase
from sales.auth import Principal


URL = "/api/inventory/replenishment/submissions"


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "s" * 40})
class SubmitApiTests(RunCase):
    def setUp(self):
        super().setUp()
        InventoryImportScopeHead.objects.filter(dataset="stock").update(status="ready", current_batch_id="batch-1")
        self.enabled = {"enabled": True, "systemLaunch": False}
        items = {}
        for code, supplier in (("P1", "供应商甲"), ("P2", "供应商甲"), ("P3", "供应商乙")):
            items[f"广东仓\x1f{code}"] = {
                **overview_item("广东仓", available=20, sales=30, product_sales=40),
                "key": f"广东仓\x1f{code}", "productCode": code, "productName": f"货品{code}",
                "brand": "特睿思", "supplier": supplier,
            }
        sources = {"latestBatchId": "batch-1", "inventoryAsOf": "2026-12-26", "inventoryStale": False,
                   "itemsByKey": items}
        for patcher in (
            patch("inventory.views.replenishment_plan_sources", return_value=sources),
            patch.object(run, "approval_table", return_value=self.table),
            patch.object(run, "switches", side_effect=lambda: self.enabled),
            patch.object(run, "load_target", return_value=SimpleNamespace(profile="corp:user-胡博")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def row(self, code="P1", quantity=10, **values):
        return {
            "productCode": code, "warehouse": "广东仓", "plannedQuantity": quantity, "buyer": "采购甲",
            "operatorName": "胡博", "department": "志高项目组", "planType": "日常备货",
            "orderDate": "2026-12-26", "expectedArrivalDate": None, "expectedConsumptionDays": 45,
            "status": "confirmed", "requiresInspection": False, "notes": "", **values,
        }

    def post(self, payload):
        body = canonical(payload).encode("utf-8")
        headers = _signed_internal_headers("POST", URL, "", body, Principal("op@example.invalid", "运营", "operator", None))
        return self.client.generic("POST", URL, body, **{
            "CONTENT_TYPE" if key == "Content-Type" else "HTTP_" + key.upper().replace("-", "_"): value
            for key, value in headers.items()
        })

    def preview(self, rows, **extra):
        return self.post({"action": "preview", "rows": rows, "acknowledgeStale": False, "allowRepeat": False,
                          "confirmerUserId": "user-胡博", **extra})

    def submit(self, rows, digest, key="draft-1", **extra):
        return self.post({"action": "submit", "rows": rows, "acknowledgeStale": False, "allowRepeat": False,
                          "confirmerUserId": "user-胡博", "confirmerName": "胡博", "sourceKey": key,
                          "contentSha256": digest, **extra})

    def test_preview_says_what_will_happen_and_writes_nothing(self):
        response = self.preview([self.row("P1", 10), self.row("P2", 5), self.row("P3", 7)])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data["problems"], [])
        self.assertEqual(
            [(a["supplier"], a["suppliers"], a["count"], a["quantity"], a["mode"], a["mainProductCode"])
             for a in data["approvals"]],
            [("供应商甲、供应商乙（共 2 家）", ["供应商甲", "供应商乙"], 3, 22, "click", "P1")])
        self.assertEqual((data["totalQuantity"], data["group"]["mentions"], data["inventoryAsOf"]),
                         (22, ["采购甲"], "2026-12-26"))
        self.assertEqual([row["productName"] for row in data["rows"]], ["货品P1", "货品P2", "货品P3"])
        self.assertRegex(data["contentSha256"], r"^[0-9a-f]{64}$")
        self.assertEqual((ReplenishmentPlanItem.objects.count(), self.fake.writes()), (0, []))

    def test_system_mode_shows_only_for_the_bound_operator_who_confirms(self):
        self.enabled = {"enabled": True, "systemLaunch": True}
        self.assertEqual(self.preview([self.row()]).json()["approvals"][0]["mode"], "system")
        for rows, extra in (([self.row(operatorName="别人")], {}), ([self.row()], {"confirmerUserId": "user-别人"}),
                            ([self.row()], {"confirmerUserId": ""})):
            self.assertEqual(self.preview(rows, **extra).json()["approvals"][0]["mode"], "click")

    def test_everything_wrong_is_listed_before_anything_is_created(self):
        rows = [self.row("P1", orderDate=None, department=""), self.row("P2", status="draft")]
        data = self.preview(rows).json()
        self.assertEqual(data["problems"], ["P1：缺部门、下单日期", "P2：是草稿，只能提交已确认的计划"])
        response = self.submit(rows, data["contentSha256"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual((ReplenishmentPlanItem.objects.count(), ReplenishmentSubmission.objects.count()), (0, 0))

    def test_switched_off_refuses(self):
        self.enabled = {"enabled": False, "systemLaunch": False}
        self.assertEqual(self.preview([self.row()]).status_code, 409)
        self.assertEqual(self.submit([self.row()], "0" * 64).status_code, 409)
        self.assertEqual(ReplenishmentPlanItem.objects.count(), 0)

    def test_submit_creates_the_plans_and_the_record_once(self):
        rows = [self.row("P1"), self.row("P2")]
        digest = self.preview(rows).json()["contentSha256"]
        first = self.submit(rows, digest).json()
        again = self.submit(rows, digest).json()
        self.assertEqual(first, again)
        self.assertEqual((first["importedCount"], len(first["planIds"])), (2, 2))
        self.assertEqual((ReplenishmentPlanItem.objects.count(), ReplenishmentSubmission.objects.count()), (2, 1))
        submission = ReplenishmentSubmission.objects.get()
        self.assertEqual((submission.confirmed_by, submission.confirmer_name, submission.source_key),
                         ("op@example.invalid", "胡博", "draft-1"))
        self.assertTrue(ReplenishmentPlanItem.objects.first().reason.startswith("钉钉下单提交审批；"))
        self.assertEqual(self.drive(submission).status, "waiting_click")

    def test_changed_content_needs_a_new_instruction(self):
        rows = [self.row("P1")]
        digest = self.preview(rows).json()["contentSha256"]
        response = self.submit([self.row("P1", 11)], digest)
        self.assertEqual(response.status_code, 409)
        self.assertIn("内容变了", response.json()["error"])
        self.assertEqual(ReplenishmentPlanItem.objects.count(), 0)

    def test_the_same_content_again_says_where_it_went_unless_those_plans_were_cancelled(self):
        rows = [self.row("P1"), self.row("P2")]
        digest = self.preview(rows).json()["contentSha256"]
        self.submit(rows, digest)
        self.drive(ReplenishmentSubmission.objects.get())
        problems = self.preview(rows).json()["problems"]
        self.assertIn("P1（广东仓）：", problems[0])
        self.assertIn("已随 备货3021 提交 10 件", problems[0])
        self.assertIn("再备一次", problems[-1])
        self.assertEqual(self.submit(rows, digest, key="draft-2").status_code, 409)
        self.assertEqual(ReplenishmentSubmission.objects.count(), 1)
        again = self.preview(rows, allowRepeat=True).json()
        self.assertEqual((again["problems"], len(again["repeats"])), ([], 2))
        ReplenishmentPlanItem.objects.update(status="cancelled")
        self.assertEqual(self.preview(rows).json()["problems"], [])

    def test_status_and_replies_go_through_the_same_door(self):
        rows = [self.row("P1"), self.row("P2")]
        preview = self.preview(rows).json()
        self.assertEqual(
            [(row["planType"], row["orderDate"], row["department"], row["notes"]) for row in preview["rows"]],
            [("日常备货", "2026-12-26", "志高项目组", "")] * 2)
        self.assertEqual(preview["approvals"][0]["productCodes"], ["P1", "P2"])
        self.submit(rows, preview["contentSha256"])
        self.assertIn("正在做", self.post({"action": "status", "sourceKey": "draft-1"}).json()["text"])
        waiting = self.drive(ReplenishmentSubmission.objects.get())
        with patch.object(run, "Engine", return_value=self.engine()):
            self.assertIn("备货流程发起", self.post({"action": "reply", "word": "continue"}).json()["text"])
            self.assertFalse(self.post({"action": "reply", "word": "declared"}).json()["handled"])
            approval = self.approvals(waiting)[0]
            for action in ("followup", "followupRun"):
                response = self.post({"action": action, "step": "relaunch", "approvalId": approval.id})
                self.assertEqual(response.status_code, 409, response.content)
        for bad in ({"action": "reply", "word": "再来"}, {"action": "status"},
                    {"action": "followup", "step": "relaunch", "approvalId": "1"}):
            self.assertEqual(self.post(bad).status_code, 400, bad)

    def test_requests_with_extra_or_missing_parts_are_rejected(self):
        for payload in ({"action": "preview", "rows": []}, {"action": "submit", "rows": [self.row()]},
                        {"action": "preview", "rows": [self.row()], "acknowledgeStale": False, "allowRepeat": False,
                         "confirmerUserId": "", "extra": 1}):
            self.assertEqual(self.post(payload).status_code, 400)

    def test_approval_defaults_fill_operator_brand_and_zero_sales_only_for_submissions(self):
        items = {
            "广东仓\x1fPJ-HQ-01": {
                **overview_item("广东仓", available=15, sales=0, product_sales=None),
                "key": "广东仓\x1fPJ-HQ-01",
                "productCode": "PJ-HQ-01",
                "productName": "华泉滤芯",
                "brand": "",
                "supplier": "华泉工厂",
                "productSales30d": None,
                "coverageDays": None,
            }
        }
        sources = {"latestBatchId": "batch-1", "inventoryAsOf": "2026-12-26", "inventoryStale": False,
                   "itemsByKey": items}
        with patch("inventory.views.replenishment_plan_sources", return_value=sources):
            # Missing operatorName resolved from confirmerUserId; brand="" -> "志高"; productSales30d=None -> 0.
            minimal_row = self.row("PJ-HQ-01", 500, operatorName="", expectedConsumptionDays=60)
            preview = self.preview([minimal_row], confirmerUserId="user-邓伟章").json()
            self.assertEqual(preview["problems"], [])
            self.assertEqual(preview["rows"][0]["operatorName"], "邓伟章")
            self.assertEqual(preview["rows"][0]["brand"], "志高")
            self.assertEqual(preview["rows"][0]["sales30dQuantity"], 0)
            self.assertEqual(len(preview["autoFilled"]), 1)
            self.assertEqual(set(preview["autoFilled"][0]["fields"]), {"brand", "sales30dQuantity", "operatorName"})

            # Submit persists the auto-filled values identically.
            submitted = self.submit([minimal_row], preview["contentSha256"], confirmerUserId="user-邓伟章")
            self.assertEqual(submitted.status_code, 200, submitted.content)
            plan = ReplenishmentPlanItem.objects.get(product_code="PJ-HQ-01")
            self.assertEqual((plan.operator_name, plan.brand, plan.sales_30d_quantity), ("邓伟章", "志高", 0))

            # Missing buyer or missing expectedConsumptionDays (when snapshot coverageDays is None) is strictly rejected!
            no_buyer = self.preview([self.row("PJ-HQ-01", 10, buyer="", expectedConsumptionDays=30)]).json()
            self.assertTrue(any("缺采购" in p for p in no_buyer["problems"]), no_buyer["problems"])
            no_days = self.preview([self.row("PJ-HQ-01", 10, expectedConsumptionDays=None)]).json()
            self.assertTrue(any("预计消耗天数" in p for p in no_days["problems"]), no_days["problems"])

            # Unknown confirmerUserId leaves operatorName empty and reports missing operator.
            unknown_op = self.preview([minimal_row], confirmerUserId="unknown-uid").json()
            self.assertTrue(any("缺运营" in p for p in unknown_op["problems"]), unknown_op["problems"])

            # Ordinary replenishment_import is 100% unchanged: keeps brand="" and sales_30d_quantity=None.
            import_url = "/api/inventory/replenishment/import"
            import_body = canonical({
                "rows": [self.row("PJ-HQ-01", 10, operatorName="胡博", expectedConsumptionDays=30)],
                "acknowledgeStale": False,
                "fileSha256": "b" * 64,
            }).encode("utf-8")
            import_headers = _signed_internal_headers(
                "POST", import_url, "", import_body, Principal("op@example.invalid", "运营", "operator", None)
            )
            imp_resp = self.client.generic("POST", import_url, import_body, **{
                "CONTENT_TYPE" if k == "Content-Type" else "HTTP_" + k.upper().replace("-", "_"): v
                for k, v in import_headers.items()
            })
            self.assertEqual(imp_resp.status_code, 201, imp_resp.content)
            imported_plan = ReplenishmentPlanItem.objects.filter(product_code="PJ-HQ-01").order_by("-created_at").first()
            self.assertEqual(imported_plan.brand, "")
            self.assertIsNone(imported_plan.sales_30d_quantity)
