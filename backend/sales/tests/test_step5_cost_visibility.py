"""Step 5-4 cost visibility, sort blocking, and anti-poisoning cache tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from django.core.cache import cache as django_cache
from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.encoding import iri_to_uri

from access_control.models import AppUser
from access_control.store_scope import resolve_store
from netshop.read_cache import cached_netshop_read, cache as netshop_cache
from sales.auth import Principal
from sales.cost_visibility import apply_cost_visibility, is_cost_field_key
from sales.models import ErpProductMaster, SalesDataRevision, SalesImportBatch, SalesOrderLine
from sales.tests.factories import TEST_SECRET, make_line


STAFF_SECRET = "django-staff-entry-step5-cost-secret-32b"
ADMIN_EMAIL = "admin-cost@example.test"
MANAGER_EMAIL = "manager-a@example.test"
MARKETER_EMAIL = "marketer-a@example.test"
STORE_A_KEY = "jd-yiyong-director"
STORE_B_KEY = "jd-maidehao-operator1"
DAY = "2026-12-20"
PAGES = ["sales-category"]


def _signed_headers(path: str, *, email: str, role: str, scope, pages=None, can_view_cost=True, staff_key=False, req_id="c54-1"):
    claims = {"email": email, "displayName": "Test", "role": role, "scope": scope}
    if scope and "stores" in scope:
        claims["pages"] = list(pages or [])
        claims["canViewCost"] = bool(can_view_cost)
    encoded = base64.urlsafe_b64encode(json.dumps(claims, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")
    split = urlsplit(iri_to_uri(path))
    ts = str(int(time.time()))
    digest = hashlib.sha256(b"").hexdigest()
    canonical = "\n".join(["v1", ts, req_id, "GET", split.path, split.query, digest, encoded])
    secret = STAFF_SECRET if staff_key else TEST_SECRET
    sig = "v1=" + hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "HTTP_X_TERUISI_PRINCIPAL": encoded,
        "HTTP_X_TERUISI_TIMESTAMP": ts,
        "HTTP_X_TERUISI_REQUEST_ID": req_id,
        "HTTP_X_TERUISI_CONTENT_SHA256": digest,
        "HTTP_X_TERUISI_SIGNATURE": sig,
    }
    if staff_key:
        headers["HTTP_X_TERUISI_KEY"] = "staff"
    return headers


def _find_non_null_cost_fields(obj, path=""):
    hits = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            cur = f"{path}.{k}" if path else k
            if isinstance(k, str) and is_cost_field_key(k) and v is not None:
                hits.append((cur, v))
            else:
                hits.extend(_find_non_null_cost_fields(v, cur))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(_find_non_null_cost_fields(item, f"{path}[{idx}]"))
    return hits


@override_settings(
    TERUISI_DJANGO_ENVIRONMENT="test",
    SALES_READ_CACHE_SECONDS=60,
    DEBUG=False,
)
class Step5CostVisibilityTests(TestCase):
    def setUp(self):
        self.env_patch = patch.dict(
            os.environ,
            {
                "TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET,
                "TERUISI_DJANGO_STAFF_SECRET": STAFF_SECRET,
            },
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        django_cache.clear()
        netshop_cache.clear()

        self.store_a = resolve_store(STORE_A_KEY)
        self.store_b = resolve_store(STORE_B_KEY)
        self.scope_a = {"channels": [], "platforms": [], "stores": [STORE_A_KEY], "warehouses": []}

        now = timezone.now()
        AppUser.objects.create(email=ADMIN_EMAIL, display_name="Admin", role_id="admin", status="active", scope=None, created_at=now, updated_at=now)
        AppUser.objects.create(email=MANAGER_EMAIL, display_name="ManagerA", role_id="viewer", status="active", scope=self.scope_a, created_at=now, updated_at=now)
        AppUser.objects.create(email=MARKETER_EMAIL, display_name="MarketerA", role_id="viewer", status="active", scope=self.scope_a, created_at=now, updated_at=now)

        SalesDataRevision.objects.update_or_create(domain="sales", defaults={"revision": 5, "source_digest": "s5"})
        SalesDataRevision.objects.update_or_create(domain="erp", defaults={"revision": 3, "source_digest": "e3"})
        SalesImportBatch.objects.create(
            id="b-cost-1", source="sales", file_name="cost.xlsx", file_size_bytes=100,
            file_hash="c" * 64, sheet_name="销售", status="completed", row_count=2,
            created_at=now.isoformat(), completed_at=now.isoformat(),
        )
        ErpProductMaster.objects.create(
            product_code="SKU-COST-A", product_name="制冰机A", brand="志高", specification="S", barcode="bc-a",
            category="制冰设备", supplier="秘密供应商甲", product_status="上架", source_row_number=1,
            last_import_batch_id="erp-1", created_at=now.isoformat(), updated_at=now.isoformat(),
        )
        SalesOrderLine.objects.bulk_create([
            make_line(
                101, "CA-1", first_import_batch_id="b-cost-1", last_import_batch_id="b-cost-1",
                ship_time=f"{DAY} 10:00:00", platform=self.store_a.platform, shop_name=self.store_a.netshop_shop_name,
                channel=self.store_a.sales_channel, product_code="SKU-COST-A", product_name="制冰机A",
                category="制冰设备", supplier="秘密供应商甲", quantity=2,
                allocated_amount_cents=100_000, cost_amount_cents=62_000, gross_profit_cents=38_000,
            ),
            make_line(
                102, "CB-1", first_import_batch_id="b-cost-1", last_import_batch_id="b-cost-1",
                ship_time=f"{DAY} 10:00:00", platform=self.store_b.platform, shop_name=self.store_b.netshop_shop_name,
                channel=self.store_b.sales_channel, product_code="SKU-COST-B", product_name="制冰机B",
                category="制冰设备", supplier="秘密供应商乙", quantity=1,
                allocated_amount_cents=500_000, cost_amount_cents=300_000, gross_profit_cents=200_000,
            ),
        ])

    def _get(self, path: str, *, email: str, role: str, scope, can_view_cost: bool, staff_key=False, req_id="req"):
        return self.client.get(
            path,
            **_signed_headers(path, email=email, role=role, scope=scope, pages=PAGES, can_view_cost=can_view_cost, staff_key=staff_key, req_id=req_id),
        )

    def test_unit_apply_cost_visibility_replaces_with_none_and_strips_hints(self):
        hidden = Principal(email=MARKETER_EMAIL, display_name="M", role="viewer", scope=self.scope_a, pages=("sales-category",), can_view_cost=False)
        sample = {
            "netSalesCents": 100000,
            "costAmountCents": 62000,
            "grossProfitCents": 38000,
            "grossMarginRate": 0.38,
            "untaxedGrossProfitCents": 35000,
            "breakEvenRoi": 2.63,
            "supplierName": "秘密供应商甲",
            "purchasePriceCents": 31000,
            "settlementPriceCents": 30000,
            "inventoryValueCents": 90000,
            "limitations": ["商品SKU-1没有成本数据", "退款已按负值计入"],
            "nested": [{"grossProfitCents": 1200, "roas": 4.2, "visitors": 80}],
        }
        redacted = apply_cost_visibility(sample, hidden)
        self.assertTrue(redacted["costHidden"])
        self.assertEqual(_find_non_null_cost_fields(redacted), [])
        self.assertEqual(redacted["netSalesCents"], 100000)
        self.assertEqual(redacted["nested"][0]["roas"], 4.2)
        self.assertEqual(redacted["nested"][0]["visitors"], 80)
        self.assertEqual(redacted["limitations"], ["退款已按负值计入"])
        # Original untouched
        self.assertEqual(sample["costAmountCents"], 62000)

    def test_manager_marketer_cache_isolation_and_zero_non_null_cost(self):
        cat_url = f"/api/sales/category-analysis?startDate={DAY}&endDate={DAY}&granularity=day&sortBy=netSalesCents&direction=desc&page=1&pageSize=20"
        detail_url = f"/api/sales/category-analysis/detail?{urlencode({'startDate': DAY, 'endDate': DAY, 'category': '制冰设备'})}"
        shop_url = f"/api/sales/shop-detail?{urlencode({'startDate': DAY, 'endDate': DAY, 'targetPlatform': self.store_a.platform, 'targetShop': self.store_a.netshop_shop_name})}"

        # 1. Manager (canViewCost=True) queries first -> populates cache
        mgr1 = self._get(cat_url, email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="m1")
        self.assertEqual(mgr1.status_code, 200, mgr1.content)
        m1 = mgr1.json()
        self.assertNotIn("costHidden", m1)
        self.assertEqual(m1["summary"]["costAmountCents"], 62_000)
        self.assertEqual(m1["summary"]["grossProfitCents"], 38_000)
        self.assertNotIn(self.store_b.netshop_shop_name, mgr1.content.decode("utf-8"))
        self.assertNotIn(self.store_b.sales_channel, mgr1.content.decode("utf-8"))

        # 2. Marketer (canViewCost=False) queries immediately after -> ZERO non-null cost fields, costHidden=True
        for url in (cat_url, detail_url, shop_url):
            resp = self._get(url, email=MARKETER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=False, staff_key=True, req_id="mk1")
            self.assertEqual(resp.status_code, 200, f"{url} -> {resp.status_code}: {resp.content}")
            data = resp.json()
            self.assertTrue(data.get("costHidden"), f"costHidden missing on {url}")
            self.assertEqual(_find_non_null_cost_fields(data), [], f"Non-null cost leaked on {url}")
            self.assertNotIn("秘密供应商", resp.content.decode("utf-8"))
            self.assertNotIn(self.store_b.netshop_shop_name, resp.content.decode("utf-8"))

        # 3. Manager queries again -> STILL sees full cost (reverse cache isolation!)
        mgr2 = self._get(cat_url, email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="m2")
        self.assertEqual(mgr2.status_code, 200)
        self.assertEqual(mgr2.json()["summary"]["costAmountCents"], 62_000)
        self.assertEqual(mgr2.json()["summary"]["grossProfitCents"], 38_000)

        # 4. Admin sees unrestricted full totals untouched
        adm = self._get(cat_url, email=ADMIN_EMAIL, role="admin", scope=None, can_view_cost=True, req_id="adm1")
        self.assertEqual(adm.status_code, 200)
        self.assertNotIn("costHidden", adm.json())
        self.assertEqual(adm.json()["summary"]["netSalesCents"], 600_000)
        self.assertEqual(adm.json()["summary"]["costAmountCents"], 362_000)

    def test_cost_sort_blocked_403_for_no_cost_user(self):
        for sort_key in ("grossProfitCents", "grossMarginRate"):
            url = f"/api/sales/category-analysis?startDate={DAY}&endDate={DAY}&granularity=day&sortBy={sort_key}&direction=desc&page=1&pageSize=20"
            r_mk = self._get(url, email=MARKETER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=False, staff_key=True, req_id="s-mk")
            self.assertEqual(r_mk.status_code, 403, f"Expected 403 for sortBy={sort_key}, got {r_mk.status_code}")
            r_mgr = self._get(url, email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="s-mgr")
            self.assertEqual(r_mgr.status_code, 200)
            r_adm = self._get(url, email=ADMIN_EMAIL, role="admin", scope=None, can_view_cost=True, req_id="s-adm")
            self.assertEqual(r_adm.status_code, 200)

        # Sales foreign outlet/channel/platform/whitespace variants -> 403
        for bad_q in (
            urlencode({"channel": self.store_b.sales_channel}),
            urlencode({"channel": f" {self.store_a.sales_channel} "}),
            urlencode({"platform": "天猫"}),
            urlencode({"outlet": f"京东\x1f{self.store_b.netshop_shop_name}"}),
            urlencode({"outlet": f"京东\x1f{self.store_a.netshop_shop_name} "}),
        ):
            r = self._get(
                f"/api/sales/category-analysis?startDate={DAY}&endDate={DAY}&{bad_q}",
                email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="bad-s",
            )
            self.assertEqual(r.status_code, 403, f"Expected 403 for sales {bad_q}, got {r.status_code}")

    def test_netshop_read_cache_separates_can_view_cost(self):
        p_yes = Principal(email=MANAGER_EMAIL, display_name="M", role="viewer", scope=self.scope_a, pages=("sales-category",), can_view_cost=True)
        p_no = Principal(email=MANAGER_EMAIL, display_name="M", role="viewer", scope=self.scope_a, pages=("sales-category",), can_view_cost=False)
        calls = []
        v1 = cached_netshop_read("test-cost-sep", p_yes, {"s": "a"}, "r1", lambda: (calls.append("yes"), {"cost": 100})[1], lambda: None)
        v2 = cached_netshop_read("test-cost-sep", p_no, {"s": "a"}, "r1", lambda: (calls.append("no"), {"cost": None})[1], lambda: None)
        self.assertEqual(v1, {"cost": 100})
        self.assertEqual(v2, {"cost": None})
        self.assertEqual(calls, ["yes", "no"])

    def test_netshop_product_metrics_and_sales_client_redact_cost_as_none(self):
        from netshop.sales_client import sales_product_metrics
        from sales.consumers import _netshop_product_metrics

        p_no = Principal(email=MARKETER_EMAIL, display_name="M", role="viewer", scope=self.scope_a, pages=("product-performance",), can_view_cost=False)
        p_yes = Principal(email=MANAGER_EMAIL, display_name="M", role="viewer", scope=self.scope_a, pages=("product-performance",), can_view_cost=True)
        req = {
            "identities": [{
                "platform": self.store_a.platform,
                "rawShopName": self.store_a.netshop_shop_name,
                "canonicalShopName": self.store_a.netshop_shop_name,
                "rawChannel": self.store_a.sales_channel,
                "salesProductCode": "SKU-COST-A",
            }],
            "outletScopes": [{
                "platform": self.store_a.platform,
                "rawShopName": self.store_a.netshop_shop_name,
                "canonicalShopName": self.store_a.netshop_shop_name,
                "rawChannel": self.store_a.sales_channel,
            }],
            "allowedChannels": [self.store_a.sales_channel],
            "startDate": DAY,
            "endDate": "2026-12-21",
        }
        redacted = _netshop_product_metrics(p_no, req)
        self.assertTrue(redacted.get("costHidden"))
        self.assertEqual(len(redacted["rows"]), 1)
        row_no = redacted["rows"][0]
        self.assertIsNone(row_no["grossProfitCents"])
        self.assertIsNone(row_no["absoluteCostCents"])
        self.assertEqual(row_no["netSalesCents"], 100_000)

        full = _netshop_product_metrics(p_yes, req)
        self.assertNotIn("costHidden", full)
        self.assertEqual(full["rows"][0]["grossProfitCents"], 38_000)
        self.assertEqual(full["rows"][0]["absoluteCostCents"], 62_000)

        with patch("netshop.sales_client.read_sales_consumer", return_value=(redacted, "5:3")):
            mapped, payload, rev = sales_product_metrics(
                p_no,
                identities=[{"platform": self.store_a.platform, "shopName": self.store_a.netshop_shop_name, "salesProductCode": "SKU-COST-A"}],
                outlets=[{"platform": self.store_a.platform, "shopName": self.store_a.netshop_shop_name}],
                start_date=DAY,
                end_exclusive="2026-12-21",
                allowed_channels=[self.store_a.sales_channel],
            )
        self.assertEqual(rev, "5:3")
        self.assertTrue(payload.get("costHidden"))
        key = (self.store_a.platform, self.store_a.netshop_shop_name, "SKU-COST-A")
        self.assertIsNone(mapped[key]["costPriceCents"])
        self.assertIsNone(mapped[key]["grossMarginRate"])
        self.assertEqual(mapped[key]["netSalesCents"], 100_000)

    def test_netshop_periods_redaction_and_decoder_contract(self):
        from netshop.errors import NetshopApiError
        from netshop.sales_periods_client import _decode_response
        from sales.netshop_period_series import pack_period_point
        from sales.netshop_periods import (
            COST_METRICS,
            METRICS,
            METRIC_METADATA,
            OPERATION,
            SCHEMA,
            _redact_period_cost,
            _redact_series_cost,
            validate_netshop_periods,
        )

        win = {"startDate": DAY, "endExclusive": "2026-12-21", "endDate": DAY, "days": 1}
        raw_outlet = {"platform": self.store_a.platform, "rawShopName": self.store_a.sales_shop_name, "rawChannel": self.store_a.sales_channel}
        raw_key = json.dumps([raw_outlet["platform"], raw_outlet["rawShopName"], raw_outlet["rawChannel"]], ensure_ascii=False, separators=(",", ":"))
        spec = validate_netshop_periods({
            "operation": OPERATION,
            "current": {"startDate": DAY, "endExclusive": "2026-12-21"},
            "baseline": {"startDate": DAY, "endExclusive": "2026-12-21"},
            "rawOutlets": [raw_outlet],
            "seriesGrain": "day",
            "seriesOutlets": [raw_outlet],
        })

        def make_period():
            vals = {k: 0 for k in METRICS}
            vals.update({
                "netSalesCents": 100_000, "positiveSalesCents": 100_000, "refundCents": 0,
                "costCents": 62_000, "grossProfitCents": 38_000, "reportedGrossProfitCents": 38_000,
                "feeCents": 0, "netQuantity": 2, "positiveQuantity": 2, "returnQuantity": 0,
                "netSalesExcludingAccessoriesCents": 100_000,
            })
            return {
                "values": vals, "rowCount": 1, "rowPresence": True,
                "orders": {
                    "basis": "ERP_order_no_only_within_exact_raw_source_identity",
                    "trustedOrderCount": 1, "missingOrderNoRows": 0,
                    "netAmountPerOrder": {"unit": "CNY_CENT_PER_ORDER", "value": 100_000.0, "numerator": 100_000, "denominator": 1, "status": "available", "reasonCode": None},
                },
                "observations": {
                    "basis": "imported_business_date_records", "requestedDays": 1, "observedDateCount": 1,
                    "observedDateRanges": [{"startDate": DAY, "endDate": DAY}],
                    "completeness": "unknown", "absenceMeaning": "无记录日期不能判为店日缺源、真实零或完整结算",
                },
            }

        p_cur = _redact_period_cost(make_period())
        p_base = _redact_period_cost(make_period())
        point = pack_period_point(win, make_period())
        series = {
            "schemaVersion": "netshop-sales-period-series-v1",
            "projection": "native-period-tuples-v1",
            "windowColumns": ["startDate", "endDate", "endExclusive", "days"],
            "metricColumns": list(METRICS),
            "pointColumns": ["window", "values", "rowCount", "trustedOrderCount", "missingOrderNoRows", "netAmountPerOrderValue", "observedDateCount", "observedDateRanges"],
            "scopeKey": "a" * 64,
            "intent": {"grain": "day", "rawOutlets": [raw_outlet]},
            "periods": {"current": win, "baseline": win},
            "basis": {"date": "imported_business_date", "bucket": "clipped_calendar_day_week_monday_sunday_month", "orders": "distinct_ERP_order_no_within_exact_raw_identity_and_bucket", "category": "native_resolved_category_cohort", "completeness": "unknown"},
            "metricMetadata": {k: dict(v) for k, v in METRIC_METADATA.items()},
            "sourceRevisions": [{"domain": "sales", "kind": "sales_erp_revision_pair", "scopeKey": "a" * 64, "revision": "5:3"}],
            "items": [{"identity": raw_outlet, "identityKey": raw_key, "current": [point], "baseline": [json.loads(json.dumps(point))]}],
        }
        _redact_series_cost(series)
        data = {
            "schemaVersion": SCHEMA,
            "operation": OPERATION,
            "scopeKey": "a" * 64,
            "snapshotToken": "b" * 64,
            "requestedScope": {"current": win, "baseline": win, "rawOutlets": [raw_outlet], "categories": [], "seriesIntent": {"grain": "day", "rawOutlets": [raw_outlet]}},
            "scopeMode": "restricted",
            "periods": {"current": win, "baseline": win},
            "periodTotals": {"current": p_cur, "baseline": p_base},
            "items": [{"identity": raw_outlet, "identityKey": raw_key, "current": json.loads(json.dumps(p_cur)), "baseline": json.loads(json.dumps(p_base))}],
            "candidatePagination": {"collection": "authorized_two_period_union_before_search_pagination", "candidateCount": 1, "filteredCount": 1, "q": "", "page": 1, "pageSize": 20, "returned": 1, "hasMore": False, "truncated": False},
            "latestRelevantBatch": None,
            "sourceRevisions": [{"domain": "sales", "kind": "sales_erp_revision_pair", "scopeKey": "a" * 64, "revision": "5:3"}],
            "metricSemantics": {k: "ok" for k in ("date", "netSalesCents", "costCents", "grossProfitCents", "reportedGrossProfitCents", "quantity", "orders", "category")},
            "metricMetadata": {k: dict(v) for k, v in METRIC_METADATA.items()},
            "series": series,
            "costHidden": True,
        }
        # Clean redacted response passes strict decoder
        _decode_response(data, "5:3", spec)
        for cost_key in COST_METRICS:
            self.assertIsNone(data["periodTotals"]["current"]["values"][cost_key])
        cost_indices = [idx for idx, key in enumerate(METRICS) if key in COST_METRICS]
        for idx in cost_indices:
            self.assertIsNone(data["series"]["items"][0]["current"][0][1][idx])

        # Tampered non-null cost inside hidden response MUST be rejected
        tampered = json.loads(json.dumps(data))
        tampered["periodTotals"]["current"]["values"]["costCents"] = 0
        with self.assertRaises(NetshopApiError):
            _decode_response(tampered, "5:3", spec)

    def test_jd_sales_shop_name_allowed_and_sibling_denied(self):
        self.assertTrue(self.store_a.sales_shop_name)
        self.assertNotEqual(self.store_a.sales_shop_name, self.store_a.netshop_shop_name)
        own_outlet = urlencode({"outlet": f"{self.store_a.platform}\x1f{self.store_a.sales_shop_name}"})
        cat_resp = self._get(
            f"/api/sales/category-analysis?startDate={DAY}&endDate={DAY}&{own_outlet}",
            email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="jd-own-cat",
        )
        self.assertEqual(cat_resp.status_code, 200, cat_resp.content)
        detail_resp = self._get(
            f"/api/sales/shop-detail?{urlencode({'startDate': DAY, 'endDate': DAY, 'targetPlatform': self.store_a.platform, 'targetShop': self.store_a.sales_shop_name})}",
            email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="jd-own-dtl",
        )
        self.assertEqual(detail_resp.status_code, 200, detail_resp.content)

        # Sibling sales_shop_name still 403
        bad_resp = self._get(
            f"/api/sales/shop-detail?{urlencode({'startDate': DAY, 'endDate': DAY, 'targetPlatform': self.store_b.platform, 'targetShop': self.store_b.sales_shop_name})}",
            email=MANAGER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=True, staff_key=True, req_id="jd-bad-dtl",
        )
        self.assertEqual(bad_resp.status_code, 403)

    def test_cost_sort_variants_all_return_403_not_400(self):
        variants = (
            "margin", "-margin", "+margin", "MARGIN",
            "profit", "-profit", "PROFIT",
            "cost", "-cost", "costAmountCents", "-costAmountCents",
            "grossMarginRate", "breakEvenRoi", "supplierName",
            "purchasePrice", "settlementPrice", "inventoryValue",
        )
        for sort_key in variants:
            url = f"/api/sales/category-analysis?startDate={DAY}&endDate={DAY}&granularity=day&{urlencode({'sortBy': sort_key})}&direction=desc&page=1&pageSize=20"
            r = self._get(url, email=MARKETER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=False, staff_key=True, req_id="sv")
            self.assertEqual(r.status_code, 403, f"Expected 403 for category sortBy={sort_key!r}, got {r.status_code}: {r.content}")
            sub_url = f"/api/sales/category-analysis/subdivisions?startDate={DAY}&endDate={DAY}&{urlencode({'sortBy': sort_key})}&direction=desc&page=1&pageSize=20"
            rs = self._get(sub_url, email=MARKETER_EMAIL, role="viewer", scope=self.scope_a, can_view_cost=False, staff_key=True, req_id="ssv")
            self.assertEqual(rs.status_code, 403, f"Expected 403 for subdivisions sortBy={sort_key!r}, got {rs.status_code}: {rs.content}")
