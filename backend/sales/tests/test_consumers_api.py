from __future__ import annotations

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase

from sales.models import SalesOrderLine

from .factories import TEST_SECRET, install_fixture, make_line, signed_headers


URL = "/api/sales/consumers/query"


def encoded(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class SalesConsumerApiTests(TestCase):
    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_product_bounds_can_be_omitted_without_changing_complete_business_rows(self):
        request = {"operation":"product_performance", "startDate":"2026-08-01", "endDate":"2026-08-03", "productCodes":["P1"]}
        default = self.post(request).json()["data"]
        explicit = self.post({**request,"includeBounds":True}).json()["data"]
        self.assertEqual(default, explicit)
        with patch("sales.consumers._bounds", side_effect=AssertionError("unused per-chunk bounds must not be read")):
            compact = self.post({**request,"includeBounds":False})
        self.assertEqual(compact.status_code,200,compact.content)
        self.assertEqual(compact.json()["data"],{k:v for k,v in default.items() if k not in {"dataStartDate","dataCutoffDate"}})
        for invalid in (0,1,None,"false",[],{}):
            self.assertEqual(self.post({**request,"includeBounds":invalid}).status_code,400)

    def setUp(self) -> None:
        cache.clear()
        install_fixture()

    def post(self, payload: object, *, scope=None, role: str = "admin"):
        body = encoded(payload)
        return self.client.post(
            URL,
            data=body,
            content_type="application/json",
            headers=signed_headers(
                URL, scope=scope, role=role, method="POST", body=body
            ),
        )

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_freshness_inventory_and_product_queries_are_scoped_and_revisioned(self) -> None:
        freshness = self.post({"operation": "freshness"})
        self.assertEqual(freshness.status_code, 200, freshness.content)
        self.assertEqual(
            freshness.json(),
            {
                "operation": "freshness",
                "data": {
                    "dataStartDate": "2026-08-01",
                    "dataCutoffDate": "2026-08-02",
                    "latestBatch": {
                        "id": "batch-1",
                        "fileName": "sales.xlsx",
                        "completedAt": "2026-08-01 11:01:00",
                        "rowCount": 5,
                    },
                    "spanDayCount": 2,
                    "actualCoveredDayCount": 2,
                    "missingDayCount": 0,
                    "shopCoverage": [
                        {
                            "platform": "京东",
                            "shop": "京东一店",
                            "startDate": "2026-08-01",
                            "cutoffDate": "2026-08-02",
                            "spanDayCount": 2,
                            "actualCoveredDayCount": 2,
                            "missingDayCount": 0,
                        },
                        {
                            "platform": "京东",
                            "shop": "京东二店",
                            "startDate": "2026-08-02",
                            "cutoffDate": "2026-08-02",
                            "spanDayCount": 1,
                            "actualCoveredDayCount": 1,
                            "missingDayCount": 0,
                        },
                    ],
                    "shopCoverageTruncated": False,
                },
            },
        )
        self.assertEqual(freshness["X-Sales-Data-Revision"], "7:3")
        self.assertEqual(freshness["X-Sales-Source-Revision"], "7:3")

        inventory = self.post(
            {
                "operation": "inventory_demand",
                "startDate": "2026-08-01",
                "endDate": "2026-08-03",
                "productCodes": ["P1", "P4"],
                "limit": 100,
            }
        )
        self.assertEqual(inventory.status_code, 200, inventory.content)
        inventory_data = inventory.json()["data"]
        self.assertFalse(inventory_data["truncated"])
        self.assertEqual(
            inventory_data["rows"],
            [
                {
                    "productCode": "P1",
                    "warehouseKey": "主",
                    "productName": "饮水机",
                    "salesQuantity": 2,
                    "sales7dQuantity": 2,
                    "absoluteQuantity": 3,
                    "absoluteCostCents": 8_500,
                    "positiveSalesDates": ["2026-08-01"],
                }
            ],
        )

        SalesOrderLine.objects.bulk_create(
            [make_line(
                6, "L6", quantity=5,
                ship_time="2026-07-24 10:00:00",
                line_ship_time="2026-07-24 10:00:00",
            )]
        )

        inbound = self.post(
            {
                "operation": "inventory_inbound_windows",
                "asOfDate": "2026-08-02",
                "productCodes": ["P1", "P4"],
                "limit": 100,
            }
        )
        self.assertEqual(inbound.status_code, 200, inbound.content)
        inbound_data = inbound.json()["data"]
        self.assertEqual(inbound_data["asOfDate"], "2026-08-02")
        self.assertEqual(inbound_data["dataCutoffDate"], "2026-08-02")
        self.assertFalse(inbound_data["truncated"])
        self.assertEqual(
            inbound_data["rows"],
            [
                {
                    "productCode": "P1",
                    "warehouseKey": "主",
                    "productName": "饮水机",
                    "sales7dQuantity": 2,
                    "sales15dQuantity": 7,
                    "sales30dQuantity": 7,
                    "sales90dQuantity": 7,
                }
            ],
        )
        SalesOrderLine.objects.filter(source_line_key="L6").delete()

        product = self.post(
            {
                "operation": "product_performance",
                "startDate": "2026-08-01",
                "endDate": "2026-08-03",
                "platforms": ["京东"],
                "productCodes": ["P1"],
                "limit": 100,
            }
        )
        self.assertEqual(product.status_code, 200, product.content)
        product_data = product.json()["data"]
        self.assertFalse(product_data["truncated"])
        self.assertEqual(product_data["dataStartDate"], "2026-08-01")
        self.assertEqual(product_data["dataCutoffDate"], "2026-08-02")
        self.assertEqual(product_data["rows"][0]["productCode"], "P1")
        self.assertEqual(product_data["rows"][0]["netSalesCents"], 8_000)
        self.assertEqual(product_data["rows"][0]["absoluteQuantity"], 3)
        self.assertEqual(product_data["rows"][0]["outlets"][0]["shopName"], "京东一店")

        restricted = self.post(
            {"operation": "freshness"},
            scope={"warehouses": [], "channels": [], "platforms": ["天猫"]},
        )
        self.assertEqual(restricted.status_code, 200)
        restricted_data = restricted.json()["data"]
        self.assertIsNone(restricted_data["dataCutoffDate"])
        self.assertIsNone(restricted_data["latestBatch"])
        self.assertEqual(restricted_data["spanDayCount"], 0)
        self.assertEqual(restricted_data["actualCoveredDayCount"], 0)
        self.assertEqual(restricted_data["missingDayCount"], 0)
        self.assertEqual(restricted_data["shopCoverage"], [])
        self.assertFalse(restricted_data["shopCoverageTruncated"])

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_freshness_reports_internal_day_gaps_and_per_shop_coverage(self) -> None:
        # Existing fixture already has 2026-08-01 and 2026-08-02 for 京东一店, 2026-08-02 for 京东二店.
        # Add 5 more days up to 2026-08-10 (total span 10 days, 7 distinct business days -> 3 missing days).
        SalesOrderLine.objects.bulk_create(
            [
                make_line(10, "GAP-1", shop_name="京东一店", ship_time="2026-08-04 10:00:00"),
                make_line(11, "GAP-2", shop_name="京东一店", ship_time="2026-08-05 10:00:00"),
                make_line(12, "GAP-3", shop_name="京东一店", ship_time="2026-08-07 10:00:00"),
                make_line(13, "GAP-4", shop_name="京东二店", ship_time="2026-08-08 10:00:00"),
                make_line(14, "GAP-5", platform="天猫", shop_name="天猫一店", ship_time="2026-08-10 10:00:00"),
                # Excluded warehouse row on 2026-08-03 must NOT count as covered day
                make_line(15, "GAP-EXCL", warehouse="刷刷仓", shop_name="京东一店", ship_time="2026-08-03 10:00:00"),
            ]
        )
        response = self.post({"operation": "freshness"})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()["data"]
        self.assertEqual(data["dataStartDate"], "2026-08-01")
        self.assertEqual(data["dataCutoffDate"], "2026-08-10")
        self.assertEqual(data["spanDayCount"], 10)
        self.assertEqual(data["actualCoveredDayCount"], 7)
        self.assertEqual(data["missingDayCount"], 3)
        self.assertFalse(data["shopCoverageTruncated"])
        self.assertEqual(
            data["shopCoverage"],
            [
                {
                    "platform": "京东",
                    "shop": "京东一店",
                    "startDate": "2026-08-01",
                    "cutoffDate": "2026-08-07",
                    "spanDayCount": 7,
                    "actualCoveredDayCount": 5,
                    "missingDayCount": 2,
                },
                {
                    "platform": "京东",
                    "shop": "京东二店",
                    "startDate": "2026-08-02",
                    "cutoffDate": "2026-08-08",
                    "spanDayCount": 7,
                    "actualCoveredDayCount": 2,
                    "missingDayCount": 5,
                },
                {
                    "platform": "天猫",
                    "shop": "天猫一店",
                    "startDate": "2026-08-10",
                    "cutoffDate": "2026-08-10",
                    "spanDayCount": 1,
                    "actualCoveredDayCount": 1,
                    "missingDayCount": 0,
                },
            ],
        )

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_freshness_sanitizes_control_chars_whitespace_and_dedupes_colliding_shop_days(self) -> None:
        # Directly insert rows with dirty platform_key / shop_key (newline, tab, whitespace-only)
        # that collide after sanitization on overlapping dates (2026-08-05 overlaps -> must NOT double-count).
        dirty_tab = make_line(20, "DIRTY-1", ship_time="2026-08-04 10:00:00")
        dirty_tab.platform_key = "京东\t"
        dirty_tab.shop_key = "清洗\n店铺"

        dirty_overlap = make_line(21, "DIRTY-2", ship_time="2026-08-05 10:00:00")
        dirty_overlap.platform_key = "京东\t"
        dirty_overlap.shop_key = "清洗\n店铺"

        dirty_collide = make_line(22, "DIRTY-3", ship_time="2026-08-05 15:00:00")
        dirty_collide.platform_key = "京东"
        dirty_collide.shop_key = "清洗\t店铺"

        dirty_collide_day2 = make_line(23, "DIRTY-4", ship_time="2026-08-07 10:00:00")
        dirty_collide_day2.platform_key = "京东"
        dirty_collide_day2.shop_key = "清洗 店铺"

        blank_shop = make_line(24, "DIRTY-5", ship_time="2026-08-06 10:00:00")
        blank_shop.platform_key = " \n\t "
        blank_shop.shop_key = "\x00  \t"

        SalesOrderLine.objects.bulk_create(
            [dirty_tab, dirty_overlap, dirty_collide, dirty_collide_day2, blank_shop]
        )

        response = self.post({"operation": "freshness"})
        self.assertEqual(response.status_code, 200, response.content)
        shop_coverage = response.json()["data"]["shopCoverage"]

        # Keys must be strictly unique and contain no control characters or empty labels
        keys = [(item["platform"], item["shop"]) for item in shop_coverage]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(keys, sorted(keys))
        for item in shop_coverage:
            self.assertNotRegex(item["platform"], r"[\x00-\x1f\x7f]")
            self.assertNotRegex(item["shop"], r"[\x00-\x1f\x7f]")
            self.assertTrue(item["platform"].strip())
            self.assertTrue(item["shop"].strip())

        by_key = {(item["platform"], item["shop"]): item for item in shop_coverage}
        # Colliding raw keys ("清洗\n店铺", "清洗\t店铺", "清洗 店铺") span 08-04..08-07 (4 days)
        # with distinct dates {08-04, 08-05, 08-07} -> actualCoveredDayCount == 3 (NOT 4!), missing == 1.
        self.assertEqual(
            by_key[("京东", "清洗 店铺")],
            {
                "platform": "京东",
                "shop": "清洗 店铺",
                "startDate": "2026-08-04",
                "cutoffDate": "2026-08-07",
                "spanDayCount": 4,
                "actualCoveredDayCount": 3,
                "missingDayCount": 1,
            },
        )
        # Whitespace/control-only platform_key & shop_key fall back to "未分类"
        self.assertEqual(
            by_key[("未分类", "未分类")],
            {
                "platform": "未分类",
                "shop": "未分类",
                "startDate": "2026-08-06",
                "cutoffDate": "2026-08-06",
                "spanDayCount": 1,
                "actualCoveredDayCount": 1,
                "missingDayCount": 0,
            },
        )

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_freshness_honestly_reports_truncation_on_both_bucket_and_raw_limits(self) -> None:
        # Case 1: 3 clean shops exceed SHOP_COVERAGE_LIMIT=2 -> returns 2 shops & shopCoverageTruncated=True
        SalesOrderLine.objects.bulk_create(
            [
                make_line(30, "TRUNC-1", platform="天猫", shop_name="天猫三店", ship_time="2026-08-02 10:00:00"),
            ]
        )
        with (
            patch("sales.consumers.SHOP_COVERAGE_LIMIT", 2),
            patch("sales.consumers.RAW_SHOP_COVERAGE_LIMIT", 10),
        ):
            resp = self.post({"operation": "freshness"})
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()["data"]
        self.assertTrue(data["shopCoverageTruncated"])
        self.assertEqual(len(data["shopCoverage"]), 2)

        # Case 2: raw groups exceed RAW_SHOP_COVERAGE_LIMIT=2, even though colliding dirty keys
        # collapse to < SHOP_COVERAGE_LIMIT=5 clean buckets -> MUST still honestly report shopCoverageTruncated=True
        SalesOrderLine.objects.all().delete()
        r1 = make_line(31, "RAW-1", ship_time="2026-08-01 10:00:00")
        r1.platform_key = "京东"
        r1.shop_key = "同店\n"
        r2 = make_line(32, "RAW-2", ship_time="2026-08-02 10:00:00")
        r2.platform_key = "京东"
        r2.shop_key = "同店\t"
        r3 = make_line(33, "RAW-3", ship_time="2026-08-03 10:00:00")
        r3.platform_key = "京东"
        r3.shop_key = "同店 "
        SalesOrderLine.objects.bulk_create([r1, r2, r3])
        with (
            patch("sales.consumers.SHOP_COVERAGE_LIMIT", 5),
            patch("sales.consumers.RAW_SHOP_COVERAGE_LIMIT", 2),
        ):
            resp_raw = self.post({"operation": "freshness"})
        self.assertEqual(resp_raw.status_code, 200, resp_raw.content)
        raw_data = resp_raw.json()["data"]
        self.assertTrue(raw_data["shopCoverageTruncated"])
        self.assertEqual(len(raw_data["shopCoverage"]), 1)
        self.assertEqual(raw_data["shopCoverage"][0]["shop"], "同店")

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_summary_customer_netshop_and_market_contracts(self) -> None:
        summary = self.post(
            {
                "operation": "summary",
                "range": "custom",
                "startDate": "2026-08-01",
                "endDate": "2026-08-03",
                "platforms": ["京东"],
            },
            scope={"warehouses": [], "channels": [], "platforms": ["京东"]},
        )
        self.assertEqual(summary.status_code, 200, summary.content)
        self.assertEqual(summary.json()["data"]["current"]["netSalesCents"], 14_000)
        self.assertNotIn("filterOptions", summary.json()["data"])
        self.assertNotIn("latestBatch", summary.json()["data"])

        SalesOrderLine.objects.filter(product_code="P1").update(online_spec_code="SPEC-1")
        customer = self.post(
            {
                "operation": "customer_service_products",
                "onlineSpecCodes": ["SPEC-1"],
                "limit": 100,
            }
        )
        self.assertEqual(customer.status_code, 200, customer.content)
        self.assertEqual(customer.json()["data"]["rows"][0]["onlineSpecCode"], "SPEC-1")
        self.assertTrue(all(row["productCode"] == "P1" for row in customer.json()["data"]["rows"]))

        make_line(
            6,
            "L6",
            channel="京东-直营网",
            shop_name="原始店铺",
            online_spec_code="JD-SKU-1",
            product_code="ERP-1",
            quantity=2,
            allocated_amount_cents=4_000,
            cost_amount_cents=2_000,
            gross_profit_cents=2_000,
            ship_time="2026-08-02 15:00:00",
        ).save(force_insert=True)
        netshop = self.post(
            {
                "operation": "netshop_product_metrics",
                "identities": [
                    {
                        "platform": "京东",
                        "canonicalShopName": "规范店铺",
                        "rawShopName": "原始店铺",
                        "rawChannel": "京东-直营网",
                        "salesProductCode": "JD-SKU-1",
                    },
                    {
                        "platform": "京东",
                        "canonicalShopName": "规范店铺",
                        "rawShopName": "原始店铺",
                        "rawChannel": None,
                        "salesProductCode": "JD-SKU-1",
                    },
                ],
                "outletScopes": [
                    {
                        "platform": "京东",
                        "canonicalShopName": "规范店铺",
                        "rawShopName": "原始店铺",
                        "rawChannel": "京东-直营网",
                    }
                ],
                "startDate": "2026-08-01",
                "endDate": "2026-08-03",
                "allowedChannels": ["京东-直营网"],
            }
        )
        self.assertEqual(netshop.status_code, 200, netshop.content)
        self.assertEqual(netshop.json()["data"]["dataCutoffDate"], "2026-08-02")
        self.assertEqual(netshop.json()["data"]["rows"][0]["shopName"], "规范店铺")
        self.assertEqual(netshop.json()["data"]["rows"][0]["netSalesCents"], 4_000)

        market = self.post(
            {
                "operation": "market_product_metrics",
                "productCodes": ["P1", "missing", "P4"],
                "startDate": "2026-08-01",
                "endDate": "2026-08-03",
            }
        )
        self.assertEqual(market.status_code, 200, market.content)
        market_rows = {row["productCode"]: row for row in market.json()["data"]["rows"]}
        self.assertEqual(market_rows["P1"], {"productCode": "P1", "owned": True, "ownSalesCents": 8_000})
        self.assertEqual(market_rows["missing"], {"productCode": "missing", "owned": False, "ownSalesCents": 0})
        self.assertEqual(market_rows["P4"], {"productCode": "P4", "owned": False, "ownSalesCents": 0})

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_search_batch_and_category_operations_preserve_authorization(self) -> None:
        orders = self.post(
            {"operation": "order_search", "query": "order-1", "page": 1, "pageSize": 10}
        )
        self.assertEqual(orders.status_code, 200, orders.content)
        self.assertEqual(orders.json()["data"]["total"], 1)
        self.assertEqual(orders.json()["data"]["items"][0]["amountCents"], 10_000)

        batches = self.post(
            {"operation": "import_batch_search", "query": "sales", "page": 1, "pageSize": 10}
        )
        self.assertEqual(batches.status_code, 200, batches.content)
        self.assertEqual(batches.json()["data"]["items"][0]["id"], "batch-1")
        denied = self.post(
            {"operation": "import_batch_search", "query": "sales", "page": 1, "pageSize": 10},
            role="viewer",
        )
        self.assertEqual(denied.status_code, 403)

        categories = self.post({"operation": "category_options", "limit": 100})
        self.assertEqual(categories.status_code, 200, categories.content)
        self.assertNotIn("排除品类", categories.json()["data"]["categories"])
        self.assertIn("旧类目", categories.json()["data"]["categories"])

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_unknown_fields_wrong_types_and_unbounded_inputs_fail_closed(self) -> None:
        invalid = [
            {"operation": "freshness", "sql": "SELECT * FROM sales_order_lines"},
            {"operation": "inventory_demand", "productCodes": "P1"},
            {"operation": "inventory_demand", "productCodes": ["P"] * 501},
            {"operation": "inventory_inbound_windows", "productCodes": []},
            {"operation": "inventory_inbound_windows", "productCodes": ["P"] * 5_001},
            {
                "operation": "product_performance",
                "startDate": "2026-08-03",
                "endDate": "2026-08-03",
            },
            {
                "operation": "summary",
                "range": "custom",
                "startDate": "2026-08-03",
                "endDate": "2026-08-03",
            },
            {
                "operation": "summary",
                "range": "custom",
                "startDate": "2026-08-03",
            },
            {"operation": "category_options", "limit": True},
            {
                "operation": "netshop_product_metrics",
                "identities": [{"platform": "京东", "canonicalShopName": "店", "rawShopName": "店", "salesProductCode": "P", "sql": "x"}],
                "outletScopes": [],
            },
        ]
        for payload in invalid:
            response = self.post(payload)
            self.assertEqual(response.status_code, 400, (payload, response.content))

        duplicate = '{"operation":"freshness","operation":"summary"}'
        response = self.client.post(
            URL,
            data=duplicate,
            content_type="application/json",
            headers=signed_headers(URL, method="POST", body=duplicate),
        )
        self.assertEqual(response.status_code, 400)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    @patch("sales.views.revision_token", side_effect=["7:3", "8:3", "8:3", "9:3"])
    def test_consumer_response_fails_when_revision_keeps_changing(self, _revision) -> None:
        response = self.post({"operation": "freshness"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "sales_overview_revision_changed")
        self.assertEqual(response["Retry-After"], "1")
