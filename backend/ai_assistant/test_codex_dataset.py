"""Synthetic data only. No external services, models or live readers."""
import os
from unittest.mock import patch

from django.test import TestCase, override_settings
from . import codex_dataset as cd, pi_exports, test_pi_runtime as runtime
from .pi_models import PiExport, PiFile
from .policy import AiError, canonical

QUERY = {"platform": "京东", "shop": "合成店", "startDate": "2026-12-01", "endDate": "2026-12-02"}


def sample(dataset, body, *args, **kwargs):
    product = dataset == cd.PRODUCT
    days = cd.dates(QUERY)
    field = "transactionAmountCents" if product else "spendCents"
    values = [100, 300] if product else [2, 40]
    return {"dataset": dataset, "timezone": "Asia/Shanghai", "freshness": {"status": "ok"},
            "source": {"domain": "netshop", "tool": "get_pi_netshop_performance_page"},
            "dataCutoffDate": days[-1], "data": {
                "dataset": "product_daily" if product else "promotion", "sourceRevision": "rev1",
                "daily": [{"date": day, field: value} for day, value in zip(days, values)],
                "summary": {field: sum(values)}, "dataCutoffDate": days[-1],
                "coverage": {"actualDates" if product else "promotionDates": days},
                "dailyPagination": {"total": 2, "returned": 2, "truncated": False},
                "requestedPeriod": {k: QUERY[k] for k in cd.PERIOD},
                "filtersApplied": {**QUERY, "platforms": ["京东"]}, "monetaryUnit": "cents",
                "units": {"monetary": "CNY_cents", "visitor": "product_day_sum"}}}


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
@patch.dict(os.environ, AI_CODEX_DATASET_ENABLED="true")
class DatasetTests(TestCase):
    setUp = runtime.PiRuntimeTests.setUp
    user = runtime.PiRuntimeTests.user
    call = runtime.PiRuntimeTests.call
    running = runtime.PiRuntimeTests.running
    session = runtime.PiRuntimeTests.session
    prompt = runtime.PiRuntimeTests.prompt

    def begin(self):
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save(update_fields=["generation_options_json"])
        self.actor = self.user("dataset@example.invalid", "admin", None)
        session = self.session(self.actor, engine="codex", shopSelection={"platform": "京东", "shop": "合成店"})
        op, _ = self.running(actor=self.actor, session_id=session, modelId=self.model.id)
        self.binding = {"operationId": op.id, "codexReference": True, "surface": "pi_agent"}

    def start(self, dataset, query=QUERY):
        result = pi_exports.consumer({**self.binding, "operation": "pi-export-start", "dataset": dataset,
                    "queryJson": canonical(query), "collection": "daily"}, self.actor, "request")
        return PiExport.objects.get(pk=result["id"])

    def test_daily_pair(self):
        self.begin()
        with patch.object(pi_exports.datasets, "query", side_effect=sample):
            a, b = self.start(cd.PRODUCT), self.start(cd.AD)
            for row in (a, b):
                pi_exports.perform(row)
                row.refresh_from_db()
                self.assertEqual(row.status, "succeeded", row.error_code)
        query = {**self.binding, "operation": "pi-export-status", "exportId": a.id, "compareExportId": b.id}
        result = pi_exports.consumer(query, self.actor, "check")
        self.assertEqual(result["reconciliation"]["totals"], {"transactionAmountCents": 400, "spendCents": 42})
        self.assertNotIn("payload", result["file"])
        with self.assertRaises(AiError):
            pi_exports.consumer(query, self.owner, "check")
        with self.assertRaises(AiError):
            self.start(cd.AD, {**QUERY, "shop": "另一个店"})
        with self.assertRaises(AiError):
            pi_exports.consumer({**query, "codexReference": False}, self.actor, "check")

    def test_reuse_rechecks_manifest_selection_and_worker_switch(self):
        from . import codex_artifacts, pi_service
        self.begin()
        with patch.object(pi_exports.datasets, "query", side_effect=sample):
            row = self.start(cd.PRODUCT)
            pi_exports.perform(row)
            row.refresh_from_db()
        session = row.operation.session
        keys = [row.file_id]
        self.assertEqual(codex_artifacts.check_inputs(session, None, keys, codex=True, v2=True), keys)
        with patch.dict(os.environ, AI_CODEX_DATASET_ENABLED="false"):
            with self.assertRaises(AiError):
                pi_service.download(row.file_id, self.actor, content=True, codex_input=True)
            self.assertIn("base64", pi_service.download(row.file_id, self.actor, content=True))
        original = session.selection_json
        session.selection_json = canonical({"platform": "京东", "shop": "另一家店"})
        with self.assertRaises(AiError):
            codex_artifacts.check_inputs(session, None, keys, codex=True, v2=True)
        session.selection_json = original
        PiExport.objects.filter(pk=row.id).update(manifest_json="{}")
        with self.assertRaises(AiError):
            pi_service.download(row.file_id, self.actor, content=True, codex_input=True)

    def test_missing_or_duplicated(self):
        req = dict(dataset=cd.AD, collection="daily", query=QUERY, columns=cd.projection(cd.AD, "daily", QUERY, None))
        for change in ({"sourceRevision": None}, {"units": {}}, {"dataCutoffDate": None},
                       {"dailyPagination": {"truncated": True}}, {"filtersApplied": {}},
                       {"daily": [{"date": QUERY["startDate"], "spendCents": 42}]*2}):
            value = sample(cd.AD, {})
            value["data"].update(change)
            with self.assertRaises(AiError):
                cd.source_page(req, value, 1)
        with self.assertRaises(AiError):
            cd.projection(cd.AD, "daily", QUERY, ["costAmountCents"])

    def test_failed_summary(self):
        self.begin()
        page = sample(cd.AD, {})
        page["data"]["summary"]["spendCents"] = 999
        with patch.object(pi_exports.datasets, "query", return_value=page):
            row = self.start(cd.AD)
            pi_exports.perform(row)
            row.refresh_from_db()
            self.assertEqual(row.status, "failed")
            self.assertFalse(PiFile.objects.filter(operation=row.operation).exists())

    def test_ratio(self):
        totals = {k: sum(v) for k, v in {"visitors": (2, 90), "transactionCustomers": (1, 9),
                  "netSalesCents": (1000, -200), "costAmountCents": (400, 0)}.items()}
        result = cd.aggregate(totals, "合成期间")
        self.assertAlmostEqual(result["conversionRate"]["value"], 10/92)
        self.assertEqual(result["grossMarginRate"]["value"], 0.5)
        self.assertIsNone(cd.aggregate({**totals, "visitors": 0}, "天")["conversionRate"]["value"])

    def test_category_resolution_and_true_zero(self):
        data = {"categoryOptions": {"items": ["蒸饭柜"]}, "filtersApplied": {"productCodes": ["A", "B"]},
                "totalMatched": 2, "summary": {"netSalesCents": 0}, "dataCutoffDate": "2026-12-01"}
        for args in ({"productQueries": ["蒸饭柜"]}, {"categories": ["蒸饭贵"]}):
            view = cd.describe_result("get_sales_category_analysis", args, {"ok": True, "data": data})["data"]
            self.assertEqual(view["status"], "clarify")
            self.assertNotIn("summary", view)
        view = cd.describe_result("get_sales_category_analysis", {"categories": ["蒸饭柜"]}, {"ok": True, "data": data})["data"]
        self.assertEqual(view["metricBasis"]["status"], "observed")
        self.assertNotIn("grossMarginRate", view["metricBasis"]["ratios"])
        self.assertEqual(view["summary"]["netSalesCents"], 0)

    def test_missing_dates_and_version(self):
        req = dict(dataset=cd.AD, collection="daily", query=QUERY, columns=cd.projection(cd.AD, "daily", QUERY, None))
        for change in ({"coverage": {"promotionDates": ["2026-12-01"]}}, {"sourceRevision": ""}):
            value = sample(cd.AD, {})
            value["data"].update(change)
            with self.assertRaises(AiError):
                cd.source_page(req, value, 1)
        self.begin()
        for role, scope in (("viewer", None), ("analyst", {"warehouses": [], "channels": [], "platforms": ["天猫"]})):
            actor = self.user("dataset-" + role + "@example.invalid", role, scope)
            with self.assertRaises(AiError):
                pi_exports.consumer({**self.binding, "operation": "pi-export-start", "dataset": cd.AD,
                    "queryJson": canonical(QUERY), "collection": "daily"}, actor, "cross-role")

    def test_cancel_and_scope_loss(self):
        self.begin()
        row = self.start(cd.PRODUCT)
        from .pi_models import PiOperation
        from access_control.models import AppUser
        PiOperation.objects.filter(pk=row.operation_id).update(cancel_requested=True)
        with self.assertRaises(AiError):
            self.start(cd.AD)
        PiOperation.objects.filter(pk=row.operation_id).update(cancel_requested=False)
        AppUser.objects.filter(email=self.actor.email).update(status="disabled")
        with self.assertRaises(AiError):
            self.start(cd.AD)
        self.assertFalse(PiFile.objects.filter(operation=row.operation).exists())
