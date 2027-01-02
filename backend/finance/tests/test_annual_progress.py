import json
from unittest.mock import patch

from django.test import TestCase

from finance.models import FinanceLine, FinanceMonth, FinanceTarget, FinanceWriteAuthority
from finance.annual_progress import annual_progress
from finance.import_service import import_finance_payload
from finance.target_service import upsert_target
from sales.tests.factories import TEST_SECRET, signed_headers
from .factories import prepared_payload


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class AnnualProgressTests(TestCase):
    def setUp(self):
        FinanceWriteAuthority.objects.filter(id=1).update(status="postgres")
        import_finance_payload(prepared_payload("2026-01", "2026-03"), "fixture@example.invalid")

    def target(self, **overrides):
        return upsert_target({"periodType": "year", "periodKey": "2026", "platform": "京东", "shopName": "同名店",
                              "salesTargetCents": 360_000, "profitTargetCents": 90_000,
                              "grossMarginBps": 4_500, "promotionFeeRatioBps": 600, **overrides})[0]

    def test_annual_uses_only_whole_shop_year_target_and_monthly_facts(self):
        self.target()
        self.target(periodType="month", periodKey="2026-03", salesTargetCents=1)
        self.target(category="风扇", salesTargetCents=2)
        payload = annual_progress("2026", 1, 100)
        jd = next(row for row in payload["items"] if row["platform"] == "京东")
        tm = next(row for row in payload["items"] if row["platform"] == "天猫")
        self.assertEqual(jd["netSalesCents"], 180_000)
        self.assertEqual(jd["profitCents"], 45_000)
        self.assertEqual(jd["salesProgress"], 0.5)
        self.assertEqual(jd["profitProgress"], 0.5)
        self.assertEqual(jd["grossMarginBps"], 4_000)
        self.assertEqual(jd["grossMarginGapBps"], -500)
        self.assertEqual(jd["promotionFeeRatioBps"], 500)
        self.assertEqual(jd["promotionFeeGapBps"], -100)
        self.assertEqual(tm["netSalesCents"], 120_000)
        self.assertIsNone(tm["salesProgress"])
        self.assertEqual(payload["cutoffMonth"], "2026-03")
        self.assertEqual(jd["missingMonths"], ["2026-02"])
        self.assertEqual(jd["missingGrossMarginMonths"], ["2026-02"])

    def test_same_name_shops_remain_separate_across_pages(self):
        self.target()
        first, second = annual_progress("2026", 1, 1), annual_progress("2026", 2, 1)
        self.assertEqual(first["pagination"]["total"], 2)
        self.assertTrue(first["pagination"]["truncated"])
        self.assertNotEqual(first["items"][0]["key"], second["items"][0]["key"])
        self.assertFalse(second["pagination"]["truncated"])

    def test_target_without_financial_data_is_not_zero_completion(self):
        self.target(periodKey="2025")
        row = annual_progress("2025", 1, 100)["items"][0]
        self.assertIsNone(row["netSalesCents"])
        self.assertIsNone(row["salesProgress"])

    def test_missing_shop_metric_discloses_gap_and_negative_profit_is_preserved(self):
        self.target()
        FinanceLine.objects.filter(month="2026-03", group_name="京东", metric_key="net_sales").delete()
        FinanceLine.objects.filter(month="2026-01", group_name="京东", metric_key="profit").update(amount_cents=-10_000)
        row = next(row for row in annual_progress("2026", 1, 100)["items"] if row["platform"] == "京东")
        self.assertEqual(row["netSalesCents"], 60_000)
        self.assertEqual(row["profitCents"], -10_000)
        self.assertLess(row["profitProgress"], 0)
        self.assertEqual(row["missingMonths"], ["2026-02", "2026-03"])

    def test_incomplete_import_and_zero_targets_do_not_generate_progress(self):
        self.target(salesTargetCents=0, profitTargetCents=0)
        FinanceMonth.objects.filter(month="2026-03").update(status="processing")
        payload = annual_progress("2026", 1, 100)
        self.assertEqual(payload["cutoffMonth"], "2026-01")
        self.assertTrue(all(row["salesProgress"] is None for row in payload["items"]))

    def test_reimport_replaces_actuals_without_double_counting_or_changing_targets(self):
        self.target()
        snapshot = list(FinanceTarget.objects.values())
        imported = prepared_payload("2026-01", "2026-03")
        from .factories import changed_raw_file
        imported = changed_raw_file(imported)
        for row in imported["months"][1]["lines"]:
            if row["groupName"] == "京东" and row["metricKey"] == "net_sales":
                row["amountCents"] = 140_000
        import_finance_payload(imported, "fixture@example.invalid")
        jd = next(row for row in annual_progress("2026", 1, 100)["items"] if row["platform"] == "京东")
        self.assertEqual(jd["netSalesCents"], 200_000)
        self.assertEqual(list(FinanceTarget.objects.values()), snapshot)

    def test_annual_endpoint_validates_year_and_enforces_scope(self):
        url = "/api/finance/targets?view=annual&year=2026"
        response = self.client.get(url, headers=signed_headers(url, role="viewer"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("X-Finance-Data-Revision", response)
        for query in ("view=annual", "view=annual&year=no", "view=annual&year=2026&year=2025"):
            url = "/api/finance/targets?" + query
            self.assertEqual(self.client.get(url, headers=signed_headers(url)).status_code, 400)
        url = "/api/finance/targets?view=annual&year=2026"
        self.assertEqual(self.client.get(url).status_code, 401)

    def test_annual_endpoint_returns_company_target_while_annual_progress_stays_closed(self):
        self.target()
        # Core annual_progress() must keep its exact 6-key closed contract for netshop_finance_read_v1.
        self.assertNotIn("companyTarget", annual_progress("2026", 1, 100))
        url = "/api/finance/targets?view=annual&year=2026"
        res_empty = self.client.get(url, headers=signed_headers(url, role="viewer"))
        self.assertEqual(res_empty.status_code, 200, res_empty.content)
        self.assertIsNone(res_empty.json()["companyTarget"])

        company = upsert_target({
            "periodType": "year", "periodKey": "2026", "platform": "", "shopName": "",
            "manager": "邓伟章", "salesTargetCents": 13_500_000_000, "profitTargetCents": 910_000_000,
            "grossMarginBps": 4_600, "promotionFeeRatioBps": 550,
        })[0]
        res_set = self.client.get(url, headers=signed_headers(url, role="viewer"))
        self.assertEqual(res_set.status_code, 200, res_set.content)
        payload = res_set.json()
        self.assertEqual(payload["companyTarget"]["id"], company["id"])
        self.assertEqual(payload["companyTarget"]["manager"], "邓伟章")
        self.assertTrue(all(row["platform"] != "" for row in payload["items"]))

    def test_monthly_trend_returns_12_months_for_shop_platform_and_project(self):
        from urllib.parse import urlencode

        self.target()
        url = "/api/finance/targets/monthly?" + urlencode({"year": "2026", "platform": "京东", "shopName": "同名店"})
        res = self.client.get(url, headers=signed_headers(url, role="viewer"))
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        self.assertEqual(payload["scope"], "shop")
        self.assertEqual(len(payload["months"]), 12)
        jan = payload["months"][0]
        feb = payload["months"][1]
        mar = payload["months"][2]
        self.assertTrue(jan["hasData"])
        self.assertFalse(feb["hasData"])
        self.assertIsNone(feb["netSalesCents"])
        self.assertTrue(mar["hasData"])
        self.assertEqual(payload["totals"]["netSalesCents"], 180_000)
        self.assertEqual(payload["totals"]["profitCents"], 45_000)
        self.assertEqual(payload["totals"]["availableMonthCount"], 2)
        self.assertIn("2026", payload["factYears"])

        # Platform-wide monthly trend sums across matching platform shops.
        plat_url = "/api/finance/targets/monthly?" + urlencode({"year": "2026", "platform": "京东"})
        plat_res = self.client.get(plat_url, headers=signed_headers(plat_url, role="viewer"))
        self.assertEqual(plat_res.status_code, 200, plat_res.content)
        self.assertEqual(plat_res.json()["scope"], "platform")
        self.assertEqual(plat_res.json()["totals"]["netSalesCents"], 180_000)

        # Project-wide monthly trend sums across all shops.
        proj_url = "/api/finance/targets/monthly?year=2026"
        proj_res = self.client.get(proj_url, headers=signed_headers(proj_url, role="viewer"))
        self.assertEqual(proj_res.status_code, 200, proj_res.content)
        self.assertEqual(proj_res.json()["scope"], "project")
        self.assertEqual(proj_res.json()["totals"]["netSalesCents"], 300_000)

        # Missing platform when shopName is supplied must fail 400.
        bad_url = "/api/finance/targets/monthly?" + urlencode({"year": "2026", "shopName": "同名店"})
        self.assertEqual(self.client.get(bad_url, headers=signed_headers(bad_url, role="viewer")).status_code, 400)

    def test_year_target_list_excludes_month_category_and_other_year(self):
        self.target()
        self.target(periodType="month", periodKey="2026-03")
        self.target(category="风扇")
        self.target(periodKey="2025")
        url = "/api/finance/targets?view=items&year=2026"
        result = self.client.get(url, headers=signed_headers(url))
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["pagination"]["total"], 1)
