"""Step 5-3 isolation tests: store-bound accounts never see sibling stores or unopened pages."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from django.core.cache import cache as django_cache
from django.test import TestCase, override_settings
from django.utils import timezone
from django.utils.encoding import iri_to_uri

from access_control.models import AppUser
from access_control.store_scope import registered_stores, resolve_store
from netshop.models import (
    NetshopDataRevision,
    NetshopImportBatch,
    NetshopPromotionAggregateManifest,
    NetshopPromotionAggregateState,
    NetshopPromotionProductDaily,
    NetshopPromotionShopDaily,
    NetshopRow,
)
from netshop.read_cache import cache as netshop_cache
from netshop.sales_client import CONTROLLED_JD_ALIASES
from sales.auth import Principal
from sales.models import SalesDataRevision, SalesImportBatch, SalesOrderLine
from sales.query import _apply_principal_scope
from sales.tests.factories import TEST_SECRET, make_line
from workflow.models import WorkflowOperationRecord
from workflow.operations import _scope_query


STAFF_SECRET = "django-staff-entry-step5-test-secret-32b"
ADMIN_EMAIL = "admin@example.test"
STAFF_EMAIL = "storea@example.test"
STORE_A_KEY = "jd-yiyong-director"
STORE_B_KEY = "jd-maidehao-operator1"
DAY = "2026-12-20"
PREV_DAY = "2026-12-19"
ALL_PAGES = ["store-panorama", "cs-manager", "product-performance", "promotion", "sales-category"]


def _signed_headers(path: str, *, email: str, role: str, scope, pages=None, can_view_cost=False, staff_key=False, req_id="s5-1"):
    claims = {"email": email, "displayName": "Test User", "role": role, "scope": scope}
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


@override_settings(
    TERUISI_DJANGO_ENVIRONMENT="test",
    DEBUG=False,
)
class Step5StoreIsolationTests(TestCase):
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
        netshop_cache.clear()
        django_cache.clear()

        # Mock internal cross-service HTTP calls so tests stay 100% isolated from any local ports.
        p1 = patch(
            "netshop.query.read_sales_consumer",
            return_value=({"latestDate": DAY, "dataCutoffDate": DAY, "latestBatch": None}, "10:10"),
        )
        p2 = patch(
            "netshop.query.sales_product_metrics",
            return_value=({}, {"dataCutoffDate": DAY, "latestBatch": None}, "10:10"),
        )
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

        self.store_a = resolve_store(STORE_A_KEY)
        self.store_b = resolve_store(STORE_B_KEY)
        self.scope_a = {"channels": [], "platforms": [], "stores": [STORE_A_KEY], "warehouses": []}

        # Collect every other store name & sales channel to assert zero leakage across all responses.
        self.forbidden_tokens = set()
        for key, row in registered_stores().items():
            if key == STORE_A_KEY:
                continue
            name = str(row.get("shopName") or "").strip()
            if name:
                self.forbidden_tokens.add(name)
            alias = CONTROLLED_JD_ALIASES.get(name)
            if alias:
                self.forbidden_tokens.update(alias)

        now = timezone.now()
        AppUser.objects.create(email=ADMIN_EMAIL, display_name="Admin", role_id="admin", status="active", scope=None, created_at=now, updated_at=now)
        AppUser.objects.create(email=STAFF_EMAIL, display_name="StaffA", role_id="viewer", status="active", scope=self.scope_a, created_at=now, updated_at=now)

        NetshopDataRevision.objects.update_or_create(domain="netshop", defaults={"revision": 10})
        SalesDataRevision.objects.update_or_create(domain="sales", defaults={"revision": 10})
        SalesDataRevision.objects.update_or_create(domain="erp", defaults={"revision": 10})
        NetshopPromotionAggregateManifest.objects.update_or_create(platform="京东", defaults={"ready": True, "data_version": 1})

        self._seed_store(self.store_a, sku="SKU-A-1001", spu="SPU-A-1001", amt=120000, spend=20000, waiter="客服小甲")
        self._seed_store(self.store_b, sku="SKU-B-2002", spu="SPU-B-2002", amt=999000, spend=88800, waiter="客服小乙")

        # Seed workflow records: one for Store A, one for Store B, one with blank shop_name.
        from datetime import datetime, timedelta, timezone as dt_timezone
        wf_occurred = datetime(2026, 12, 20, 10, 0, tzinfo=dt_timezone(timedelta(hours=8)))
        WorkflowOperationRecord.objects.create(
            id="wf-a", record_type="inspection", title="A店巡店", status="正常", priority="normal",
            platform=self.store_a.platform, channel=self.store_a.sales_channel, shop_name=self.store_a.netshop_shop_name,
            occurred_at=wf_occurred, created_by=ADMIN_EMAIL, updated_by=ADMIN_EMAIL,
        )
        WorkflowOperationRecord.objects.create(
            id="wf-b", record_type="inspection", title="B店巡店", status="正常", priority="normal",
            platform=self.store_b.platform, channel=self.store_b.sales_channel, shop_name=self.store_b.netshop_shop_name,
            occurred_at=wf_occurred, created_by=ADMIN_EMAIL, updated_by=ADMIN_EMAIL,
        )
        WorkflowOperationRecord.objects.create(
            id="wf-blank", record_type="inspection", title="无店名事项", status="正常", priority="normal",
            platform=self.store_a.platform, channel="", shop_name="",
            occurred_at=wf_occurred, created_by=ADMIN_EMAIL, updated_by=ADMIN_EMAIL,
        )

    def _seed_store(self, store, *, sku: str, spu: str, amt: int, spend: int, waiter: str):
        suffix = store.store_key
        for src, ds in (
            ("jd_sku_daily", "sku_daily"),
            ("jd_sku_daily", "spu_daily"),
            ("jd_promotion", "ad"),
            ("jd_cs_reception", "cs_reception_daily"),
            ("jd_cs_promoted_orders", "cs_promoted_order_daily"),
            ("jd_cs_recommended_orders", "cs_recommended_order_daily"),
            ("jd_product_master", "product_master"),
        ):
            digest = hashlib.sha256(f"{suffix}:{src}:{ds}".encode()).hexdigest()
            batch = NetshopImportBatch.objects.create(
                id=f"batch-{suffix}-{src}-{ds}",
                source=src,
                dataset=ds,
                platform=store.platform,
                shop_name=store.netshop_shop_name,
                file_name=f"{suffix}.xlsx",
                file_size_bytes=100,
                file_hash=digest,
                raw_file_hash=digest,
                content_hash=digest,
                scope_key=digest,
                status="completed",
                row_count=2 if src == "jd_cs_reception" else 1,
                snapshot_date=DAY if ds == "product_master" else "",
                created_at=timezone.now().isoformat(),
                completed_at=timezone.now().isoformat(),
            )
            common = {
                "source": src,
                "dataset": ds,
                "platform": store.platform,
                "shop_name": store.netshop_shop_name,
                "first_import_batch_id": batch.id,
                "last_import_batch_id": batch.id,
                "source_row_hash": digest,
            }
            if src == "jd_sku_daily":
                for idx, d in enumerate((PREV_DAY, DAY), start=1):
                    NetshopRow.objects.create(
                        **common,
                        source_row_key=f"{suffix}:{ds}:{d}:{sku}", source_row_number=idx, business_date=d,
                        sku_id=sku if ds == "sku_daily" else "", spu_id=spu, product_code=sku,
                        product_name=f"商品-{sku}", category="商用设备",
                        transaction_amount_cents=amt, visitors=50, transaction_customers=5, transaction_quantity=3, add_cart_customers=8,
                        metrics_json={"transactionAmountCents": amt, "visitors": 50, "transactionCustomers": 5, "transactionQuantity": 3, "addCartCustomers": 8},
                    )
            elif src == "jd_promotion":
                NetshopRow.objects.create(
                    **common,
                    source_row_key=f"{suffix}:ad:{DAY}:{sku}", source_row_number=1, business_date=DAY,
                    sku_id=sku, spu_id=spu, product_code=sku, product_name=f"推广-{sku}",
                    spend_cents=spend, net_transaction_amount_cents=amt, gross_transaction_amount_cents=amt,
                    impressions=1000, clicks=100, net_orders=2,
                    metrics_json={"spendCents": spend, "netTransactionAmountCents": amt, "impressions": 1000, "clicks": 100, "netOrders": 2},
                )
                NetshopPromotionShopDaily.objects.create(
                    platform=store.platform, shop_name=store.netshop_shop_name, source=src, business_date=DAY,
                    spend_cents=spend, net_transaction_amount_cents=amt, gross_transaction_amount_cents=amt,
                    impressions=1000, clicks=100, net_orders=2, source_row_count=1, product_count=1,
                    source_batch_id=batch.id, source_batch_count=1,
                )
                NetshopPromotionAggregateState.objects.create(
                    platform=store.platform, shop_name=store.netshop_shop_name, source=src, business_date=DAY,
                    ready=True, raw_row_count=1, product_row_count=1, source_batch_id=batch.id, source_batch_count=1,
                )
                NetshopPromotionProductDaily.objects.create(
                    platform=store.platform, shop_name=store.netshop_shop_name, source=src, business_date=DAY,
                    product_id=sku, product_name=f"推广-{sku}",
                    spend_cents=spend, net_transaction_amount_cents=amt, gross_transaction_amount_cents=amt,
                    impressions=1000, clicks=100, net_orders=2, source_row_count=1,
                    source_batch_id=batch.id, source_batch_count=1,
                )
            elif src == "jd_cs_reception":
                NetshopRow.objects.create(
                    **common,
                    source_row_key=f"{suffix}:cs:total:{DAY}", source_row_number=1, business_date=DAY,
                    warehouse_type="店铺合计",
                    metrics_json={"consultCount": 20, "receptionCount": 18, "preSaleCustomers": 10, "promotedCustomers": 4, "promotedOrders": 4, "promotedAmountCents": amt},
                )
                NetshopRow.objects.create(
                    **common,
                    source_row_key=f"{suffix}:cs:waiter:{DAY}:{waiter}", source_row_number=2, business_date=DAY,
                    warehouse_type="客服", product_code=waiter,
                    metrics_json={"consultCount": 20, "receptionCount": 18, "promotedCustomers": 4, "promotedOrders": 4, "promotedAmountCents": amt},
                )
            elif src == "jd_product_master":
                NetshopRow.objects.create(
                    **common,
                    source_row_key=f"{suffix}:master:{sku}", source_row_number=1, business_date=DAY,
                    sku_id=sku, spu_id=spu, product_code=sku, product_name=f"主数据-{sku}", product_status="上架",
                    inventory_quantity=10,
                )

        # Sales order lines for both stores
        SalesImportBatch.objects.create(
            id=f"sales-batch-{suffix}", source="sales", file_name=f"{suffix}.xlsx", file_size_bytes=100,
            file_hash=hashlib.sha256(f"sales:{suffix}".encode()).hexdigest(), sheet_name="Sheet1",
            status="completed", row_count=1, created_at=timezone.now().isoformat(), completed_at=timezone.now().isoformat(),
        )
        make_line(
            identifier=1 if store.store_key == STORE_A_KEY else 2,
            key=f"line-{suffix}",
            first_import_batch_id=f"sales-batch-{suffix}",
            last_import_batch_id=f"sales-batch-{suffix}",
            business_date=DAY,
            platform=store.platform,
            shop_name=store.netshop_shop_name,
            channel=store.sales_channel,
            product_code=sku,
            product_name=f"货品-{sku}",
            category="商用设备",
            quantity=2,
            allocated_amount_cents=amt,
            cost_amount_cents=amt // 2,
            gross_profit_cents=amt // 2,
        ).save()

    def _get(self, path: str, *, email=STAFF_EMAIL, role="viewer", scope=None, pages=ALL_PAGES, can_view_cost=False, staff_key=False, req_id="req-1"):
        use_scope = self.scope_a if scope is None and email == STAFF_EMAIL else scope
        return self.client.get(
            path,
            **_signed_headers(path, email=email, role=role, scope=use_scope, pages=pages, can_view_cost=can_view_cost, staff_key=staff_key, req_id=req_id),
        )

    def _assert_zero_sibling_leak(self, body_text: str):
        for token in self.forbidden_tokens:
            self.assertNotIn(token, body_text, f"Leaked sibling store/channel token: {token}")

    def test_cs_manager_isolates_store_and_rejects_variants(self):
        resp = self._get(f"/api/netshop/cs-manager?startDate={DAY}&endDate={DAY}", staff_key=True, req_id="cs-1")
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertEqual(data["stores"], [self.store_a.netshop_shop_name])
        self.assertEqual(data["shop"], self.store_a.netshop_shop_name)
        self._assert_zero_sibling_leak(resp.content.decode("utf-8"))

        # Exact parity with admin selecting Store A
        admin_resp = self._get(
            f"/api/netshop/cs-manager?startDate={DAY}&endDate={DAY}&{urlencode({'shop': self.store_a.netshop_shop_name})}",
            email=ADMIN_EMAIL, role="admin", scope=None, req_id="cs-admin",
        )
        self.assertEqual(admin_resp.status_code, 200)
        self.assertEqual(data["kpis"], admin_resp.json()["kpis"])

        # Foreign store, "全部", A+B, leading/trailing space all -> 403
        for bad_shop in (
            self.store_b.netshop_shop_name,
            "全部",
            f"{self.store_a.netshop_shop_name},{self.store_b.netshop_shop_name}",
            f" {self.store_a.netshop_shop_name} ",
            f"{self.store_a.netshop_shop_name} ",
        ):
            r = self._get(f"/api/netshop/cs-manager?startDate={DAY}&endDate={DAY}&{urlencode({'shop': bad_shop})}", staff_key=True, req_id="cs-bad")
            self.assertEqual(r.status_code, 403, f"Expected 403 for shop={bad_shop!r}, got {r.status_code}: {r.content}")

    def test_netshop_insights_and_lists_isolate_and_hide_foreign_skus(self):
        outlet_a = f"{self.store_a.platform}\x1f{self.store_a.netshop_shop_name}"
        outlet_b = f"{self.store_b.platform}\x1f{self.store_b.netshop_shop_name}"

        # 1. insights-context omits outlet -> auto-fills Store A only
        ctx = self._get(f"/api/netshop/insights-context?dimension=sku&startDate={DAY}&endDate={DAY}", staff_key=True, req_id="ctx-1")
        self.assertEqual(ctx.status_code, 200, ctx.content)
        self.assertEqual(ctx.json()["effectiveScope"]["shopKeys"], [outlet_a])
        self._assert_zero_sibling_leak(ctx.content.decode("utf-8"))

        # 2. Bad outlets across insights-context, product-insights, promotion-insights, products, product-performance, promotion-performance
        for bad_q in (
            urlencode({"platform": "京东", "outlet": outlet_b}),
            urlencode({"platform": "京东", "outlet": "京东\x1f全部"}),
            urlencode([("platform", "京东"), ("outlet", outlet_a), ("outlet", outlet_b)]),
            urlencode({"platform": "京东", "outlet": f"{outlet_a} "}),
            urlencode({"platform": "天猫"}),
        ):
            for base in (
                f"/api/netshop/insights-context?dimension=sku&startDate={DAY}&endDate={DAY}&",
                f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}&",
                f"/api/netshop/promotion-insights?startDate={DAY}&endDate={DAY}&",
                f"/api/netshop/products?startDate={DAY}&endDate={DAY}&",
                f"/api/netshop/product-performance?dimension=sku&startDate={DAY}&endDate={DAY}&",
                f"/api/netshop/promotion-performance?startDate={DAY}&endDate={DAY}&",
            ):
                r = self._get(base + bad_q, staff_key=True, req_id="bad-out")
                self.assertEqual(r.status_code, 403, f"Expected 403 for {base}{bad_q}, got {r.status_code}")

        # 3. Querying foreign SKU ID returns empty 200 (never 403 to prevent enumeration)
        for path in (
            f"/api/netshop/products?q=SKU-B-2002&startDate={DAY}&endDate={DAY}",
            f"/api/netshop/product-performance?dimension=sku&q=SKU-B-2002&startDate={DAY}&endDate={DAY}",
            f"/api/netshop/product-insights?dimension=sku&q=SKU-B-2002&startDate={DAY}&endDate={DAY}",
        ):
            r = self._get(path, staff_key=True, req_id="sku-b")
            self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code}: {r.content}")
            self._assert_zero_sibling_leak(r.content.decode("utf-8"))
            payload = r.json()
            items = payload.get("items") if "items" in payload else payload.get("sections", {}).get("items", [])
            self.assertEqual(items, [], f"Foreign SKU leaked in {path}: {items}")

        # 4. Products catalog shops list contains ONLY Store A
        prod_resp = self._get(f"/api/netshop/products?startDate={DAY}&endDate={DAY}", staff_key=True, req_id="prod-a")
        self.assertEqual(prod_resp.status_code, 200, prod_resp.content)
        self._assert_zero_sibling_leak(prod_resp.content.decode("utf-8"))
        self.assertEqual([s["shopName"] for s in prod_resp.json()["shops"]], [self.store_a.netshop_shop_name])

        # 5. Promotion insights & performance omit outlet -> Store A only, no sibling leakage
        for path in (
            f"/api/netshop/promotion-insights?startDate={DAY}&endDate={DAY}",
            f"/api/netshop/promotion-performance?startDate={DAY}&endDate={DAY}",
            f"/api/netshop/promotion-performance/items?startDate={DAY}&endDate={DAY}",
            f"/api/netshop/promotion-performance/overview?startDate={DAY}&endDate={DAY}",
        ):
            r = self._get(path, staff_key=True, req_id="promo-a")
            self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code}: {r.content}")
            self._assert_zero_sibling_leak(r.content.decode("utf-8"))

        # 6. Admin vs staff alternating reads stay isolated and consistent
        pi_admin = self._get(
            f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}&{urlencode({'platform': '京东', 'outlet': outlet_a})}",
            email=ADMIN_EMAIL, role="admin", scope=None, req_id="pi-adm",
        )
        pi_staff = self._get(
            f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}",
            staff_key=True, req_id="pi-stf",
        )
        pi_admin_after = self._get(
            f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}&{urlencode({'platform': '京东', 'outlet': outlet_a})}",
            email=ADMIN_EMAIL, role="admin", scope=None, req_id="pi-adm2",
        )
        self.assertEqual(pi_admin.status_code, 200)
        self.assertEqual(pi_staff.status_code, 200)
        self.assertEqual(pi_admin_after.status_code, 200)
        self.assertEqual(pi_staff.json()["sections"]["summary"], pi_admin.json()["sections"]["summary"])
        self.assertEqual(pi_admin_after.json()["sections"]["summary"], pi_admin.json()["sections"]["summary"])
        self._assert_zero_sibling_leak(pi_staff.content.decode("utf-8"))

    def test_missing_page_grant_and_unopened_routes_denied(self):
        # Store A account with ONLY store-panorama cannot hit cs-manager / product / promotion
        for path in (
            f"/api/netshop/cs-manager?startDate={DAY}&endDate={DAY}",
            f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}",
            f"/api/netshop/products?startDate={DAY}&endDate={DAY}",
            f"/api/netshop/promotion-insights?startDate={DAY}&endDate={DAY}",
        ):
            r = self._get(path, pages=["store-panorama"], staff_key=True, req_id="no-page")
            self.assertEqual(r.status_code, 403, f"Expected 403 for {path}")

        # Even with ALL_PAGES, unopened endpoints stay 403
        for path in (
            f"/api/netshop/promotion-diagnostic?{urlencode({'platform': '京东', 'startDate': DAY, 'endDate': DAY})}",
            "/api/netshop/exclusions",
            "/api/netshop/jzt/status",
            "/api/netshop/hot-keywords",
            "/api/netshop/keyword-ranks",
            "/api/netshop/analysis-options",
            "/api/sales/analysis-options",
        ):
            r = self._get(path, pages=ALL_PAGES, staff_key=True, req_id="closed")
            self.assertEqual(r.status_code, 403, f"Expected 403 for closed endpoint {path}, got {r.status_code}")

    def test_workflow_and_sales_scope_helpers(self):
        principal = Principal(
            email=STAFF_EMAIL, display_name="StaffA", role="viewer",
            scope=self.scope_a, pages=tuple(ALL_PAGES), can_view_cost=False,
        )
        # Workflow: exact (platform, shop_name) only; blank shop_name excluded
        ids = list(WorkflowOperationRecord.objects.filter(_scope_query(principal)).values_list("id", flat=True))
        self.assertEqual(ids, ["wf-a"])

        # Sales: translates storeKey to exact sales_channel
        qs, mode = _apply_principal_scope(SalesOrderLine.objects.all(), principal)
        self.assertEqual(mode, "restricted")
        self.assertEqual(list(qs.values_list("product_code", flat=True)), ["SKU-A-1001"])

    def test_staff_entry_control_restarts_entry_on_release_switch(self):
        repo_root = str(Path(__file__).resolve().parents[3])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from tools.mac.stack import staff_entry_control, stack_layout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            layout = stack_layout.Layout(app_root=root, pg_root=root / "pg", source_repo=root, support_dir=root / "support", home=root)
            runtime = layout.runtime_dir
            runtime.mkdir(parents=True, exist_ok=True)
            cfg_file = runtime / "staff-entry-enabled.json"
            gw_cfg = runtime / "gw.json"
            env_file = runtime / "entry.env"
            gw_cfg.write_text("{}", encoding="utf-8")
            env_file.write_text("TERUISI_ENTRY_MODE=staff\n", encoding="utf-8")
            os.chmod(env_file, 0o600)
            cfg_file.write_text(json.dumps({"enabled": True, "gatewayConfigPath": str(gw_cfg), "entryEnvPath": str(env_file)}), encoding="utf-8")
            old_rel = root / ".runtime/staff-entry/releases/old123"
            old_rel.mkdir(parents=True)
            pid_file = runtime / "staff-entry.pids.json"
            pid_file.write_text(json.dumps({"entry": {"pid": 99999, "release": str(old_rel)}}), encoding="utf-8")
            ensure_calls = []

            def fake_export(_repo, _commit, target_dir):
                target_dir.mkdir(parents=True, exist_ok=True)
                (target_dir / "ok.txt").write_text("ok", encoding="utf-8")

            killed = []
            cmds = iter(["node staff-entry --port 3100", "", ""])
            ok, msg = staff_entry_control.update_after_publish(
                layout, "abcdef1234567890",
                export_fn=fake_export,
                ensure_fn=lambda l: (ensure_calls.append(l), (True, "ensured"))[1],
                command_line_fn=lambda _pid: next(cmds, ""),
                killpg_fn=lambda pid, sig: killed.append((pid, sig)),
                sleep_fn=lambda _s: None,
            )
            self.assertTrue(ok, msg)
            self.assertEqual(len(ensure_calls), 1)
            self.assertEqual(len(killed), 1)
            saved = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["entry"], {})

    def test_staff_entry_control_refuses_pid_reuse_and_waits_for_exit(self):
        repo_root = str(Path(__file__).resolve().parents[3])
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        from tools.mac.stack import staff_entry_control, stack_layout

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            layout = stack_layout.Layout(app_root=root, pg_root=root / "pg", source_repo=root, support_dir=root / "support", home=root)
            runtime = layout.runtime_dir
            runtime.mkdir(parents=True, exist_ok=True)
            gw_cfg = runtime / "gw.json"
            env_file = runtime / "entry.env"
            gw_cfg.write_text("{}", encoding="utf-8")
            env_file.write_text("TERUISI_ENTRY_MODE=staff\n", encoding="utf-8")
            os.chmod(env_file, 0o600)
            (runtime / "staff-entry-enabled.json").write_text(
                json.dumps({"enabled": True, "gatewayConfigPath": str(gw_cfg), "entryEnvPath": str(env_file)}),
                encoding="utf-8",
            )
            old_rel = root / ".runtime/staff-entry/releases/old123"
            old_rel.mkdir(parents=True)
            pid_file = runtime / "staff-entry.pids.json"
            pid_file.write_text(json.dumps({"entry": {"pid": 42424, "release": str(old_rel)}}), encoding="utf-8")

            def fake_export(_repo, _commit, target_dir):
                target_dir.mkdir(parents=True, exist_ok=True)
                (target_dir / "ok.txt").write_text("ok", encoding="utf-8")

            # 1. Foreign PID reuse -> refuse to kill, do NOT call ensure_fn
            killed = []
            ensured = []
            ok, msg = staff_entry_control.update_after_publish(
                layout, "1111111111111111",
                export_fn=fake_export,
                ensure_fn=lambda l: (ensured.append(l), (True, "ensured"))[1],
                command_line_fn=lambda _pid: "python3 unrelated-daemon",
                killpg_fn=lambda pid, sig: killed.append((pid, sig)),
                kill_fn=lambda pid, sig: killed.append((pid, sig)),
                sleep_fn=lambda _s: None,
            )
            self.assertFalse(ok)
            self.assertIn("staff_entry_pid_mismatch", msg)
            self.assertEqual(killed, [])
            self.assertEqual(ensured, [])

            # 2. Matching PID waits for SIGTERM exit before calling ensure_fn
            import signal
            events = []
            state = {"polls": 0}
            def fake_cmd(_pid):
                state["polls"] += 1
                # alive on initial check, alive twice during poll, exited on 4th
                return "node staff-entry" if state["polls"] <= 3 else ""
            def fake_killpg(pid, sig):
                events.append(("killpg", pid, sig))
            def fake_sleep(_s):
                events.append(("sleep",))
            def fake_ensure(_layout):
                events.append(("ensure",))
                return True, "ensured"
            clock = {"t": 0.0}
            def fake_mono():
                clock["t"] += 0.2
                return clock["t"]
            ok, msg = staff_entry_control.update_after_publish(
                layout, "2222222222222222",
                export_fn=fake_export,
                ensure_fn=fake_ensure,
                command_line_fn=fake_cmd,
                killpg_fn=fake_killpg,
                sleep_fn=fake_sleep,
                monotonic_fn=fake_mono,
                stop_timeout_seconds=5.0,
            )
            self.assertTrue(ok, msg)
            self.assertEqual(events[0], ("killpg", 42424, signal.SIGTERM))
            self.assertEqual(events[-1], ("ensure",))
            self.assertIn(("sleep",), events)

    def test_workflow_operations_records_get_allowed_for_store_panorama_post_and_tasks_denied(self):
        # GET /api/workflow/operations-records succeeds for store-panorama with scoped records only
        path = f"/api/workflow/operations-records?{urlencode({'shopName': self.store_a.netshop_shop_name, 'from': f'{DAY}T00:00:00+08:00', 'to': '2026-12-21T00:00:00+08:00'})}"
        resp = self._get(path, pages=["store-panorama"], staff_key=True, req_id="wf-get-a")
        self.assertEqual(resp.status_code, 200, resp.content)
        self._assert_zero_sibling_leak(resp.content.decode("utf-8"))
        ids = [item["id"] for item in resp.json()["items"]]
        self.assertEqual(ids, ["wf-a"])

        # Same endpoint through panorama_workflow_client with configured reader base URL
        import io
        from netshop.panorama_workflow_client import read_panorama_workflow
        from urllib.parse import urlsplit as _split

        class _Headers:
            def __init__(self, mapping: dict[str, str]):
                self._m = {k.lower(): v for k, v in mapping.items()}
            def get(self, key: str, default: str = "") -> str:
                return self._m.get(key.lower(), default)
            def get_all(self, key: str, default=None):
                v = self._m.get(key.lower())
                return [v] if v is not None else (default if default is not None else [])

        class _FakeResp(io.BytesIO):
            def __init__(self, body: bytes, status: int, headers: dict[str, str]):
                super().__init__(body)
                self.status = status
                self.headers = _Headers(headers)
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_open(req, deadline=None, timeout_cap=None):
            parsed = _split(req.full_url)
            rel = parsed.path + ("?" + parsed.query if parsed.query else "")
            django_headers = {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in req.header_items()}
            r = self.client.get(rel, **django_headers)
            hdrs = {k: v for k, v in r.items()}
            return _FakeResp(r.content, r.status_code, hdrs)

        principal = Principal(
            email=STAFF_EMAIL, display_name="StaffA", role="viewer",
            scope=self.scope_a, pages=("store-panorama",), can_view_cost=False,
        )
        with patch.dict(os.environ, {"TERUISI_DJANGO_WORKFLOW_READER_BASE_URL": "http://127.0.0.1:8004"}), \
             patch("netshop.panorama_workflow_client.open_bounded_consumer_request", side_effect=fake_open):
            wf_data = read_panorama_workflow(
                principal,
                {"platform": self.store_a.platform, "shopName": self.store_a.netshop_shop_name, "startDate": DAY, "endDate": DAY},
                deadline=time.monotonic() + 10,
            )
        self.assertEqual([item["id"] for item in wf_data["items"]], ["wf-a"])

        # POST /api/workflow/operations-records stays 403
        post_path = "/api/workflow/operations-records"
        post_body = json.dumps({"type": "note", "title": "x", "shopName": self.store_a.netshop_shop_name}).encode("utf-8")
        claims = {"email": STAFF_EMAIL, "displayName": "StaffA", "role": "viewer", "scope": self.scope_a, "pages": ["store-panorama"], "canViewCost": False}
        encoded = base64.urlsafe_b64encode(json.dumps(claims, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")
        ts = str(int(time.time()))
        digest = hashlib.sha256(post_body).hexdigest()
        canonical = "\n".join(["v1", ts, "wf-post", "POST", post_path, "", digest, encoded])
        sig = "v1=" + hmac.new(STAFF_SECRET.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
        r_post = self.client.post(
            post_path, data=post_body, content_type="application/json",
            HTTP_X_TERUISI_PRINCIPAL=encoded, HTTP_X_TERUISI_TIMESTAMP=ts,
            HTTP_X_TERUISI_REQUEST_ID="wf-post", HTTP_X_TERUISI_CONTENT_SHA256=digest,
            HTTP_X_TERUISI_SIGNATURE=sig, HTTP_X_TERUISI_KEY="staff",
        )
        self.assertEqual(r_post.status_code, 403, r_post.content)

        # GET /api/workflow/tasks stays 403
        r_tasks = self._get("/api/workflow/tasks", pages=["store-panorama"], staff_key=True, req_id="wf-tasks")
        self.assertEqual(r_tasks.status_code, 403, r_tasks.content)

    def test_access_control_development_urls_dispatch_get_and_post(self):
        import importlib
        import access_control.urls as ac_urls

        with override_settings(DJANGO_PROCESS_ROLE="development"):
            reloaded = importlib.reload(ac_urls)
            matches = [p for p in reloaded.urlpatterns if getattr(p, "pattern", None) and str(p.pattern) == "access-events"]
            self.assertEqual(len(matches), 1)
            dispatcher = matches[0].callback
            from django.http import JsonResponse
            from django.test import RequestFactory
            rf = RequestFactory()
            with patch.object(reloaded.views, "access_events_read", return_value=JsonResponse({"ok": "get"}, status=200)) as mock_get, \
                 patch.object(reloaded.views, "access_events_write", return_value=JsonResponse({"ok": "post"}, status=201)) as mock_post:
                self.assertEqual(dispatcher(rf.get("/api/access-control/access-events")).status_code, 200)
                self.assertEqual(dispatcher(rf.post("/api/access-control/access-events")).status_code, 201)
                self.assertEqual(dispatcher(rf.delete("/api/access-control/access-events")).status_code, 405)
                mock_get.assert_called_once()
                mock_post.assert_called_once()
        importlib.reload(ac_urls)

    def test_erp_mapping_redacts_cost_and_shared_inventory_end_to_end(self):
        # Seed a real completed jackyun_shop_goods / shop_goods_mapping batch with non-zero cost & inventory.
        digest = hashlib.sha256(b"jackyun-shop-goods-step5").hexdigest()
        now_iso = timezone.now().isoformat()
        batch = NetshopImportBatch.objects.create(
            id="batch-shop-goods-a",
            source="jackyun_shop_goods",
            dataset="shop_goods_mapping",
            platform=self.store_a.platform,
            shop_name=self.store_a.netshop_shop_name,
            file_name="shop-goods.xlsx",
            file_size_bytes=120,
            file_hash=digest,
            raw_file_hash=digest,
            content_hash=digest,
            scope_key=digest,
            status="completed",
            row_count=1,
            snapshot_date=DAY,
            created_at=now_iso,
            completed_at=now_iso,
        )
        NetshopRow.objects.create(
            source="jackyun_shop_goods",
            dataset="shop_goods_mapping",
            platform=self.store_a.platform,
            shop_name=self.store_a.netshop_shop_name,
            warehouse_type="京东",
            first_import_batch_id=batch.id,
            last_import_batch_id=batch.id,
            source_row_hash=digest,
            source_row_key="sgm:a:1001",
            source_row_number=1,
            business_date=DAY,
            sku_id="SKU-A-1001",
            spu_id="SPU-A-1001",
            product_code="ERP-A-1001",
            product_name="吉客云货品A",
            sale_attribute="标准款",
            price_cents=45600,
            inventory_quantity=78,
            raw_json={"平台": "京东", "网店名称": self.store_a.netshop_shop_name, "网店规格编码": "SKU-A-1001"},
        )

        def collect_verified_mappings(obj):
            found = []
            if isinstance(obj, dict):
                mapping = obj.get("erpMapping")
                if isinstance(mapping, dict) and mapping.get("status") == "verified":
                    found.append(mapping)
                for v in obj.values():
                    found.extend(collect_verified_mappings(v))
            elif isinstance(obj, list):
                for item in obj:
                    found.extend(collect_verified_mappings(item))
            return found

        outlet_a = f"{self.store_a.platform}\x1f{self.store_a.netshop_shop_name}"
        endpoints = [
            f"/api/netshop/products?startDate={DAY}&endDate={DAY}",
            f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}",
            f"/api/netshop/product-insights?dimension=spu&startDate={DAY}&endDate={DAY}",
            f"/api/netshop/store-panorama?dimension=sku&startDate={DAY}&endDate={DAY}",
        ]
        admin_endpoints = [
            f"/api/netshop/products?startDate={DAY}&endDate={DAY}&{urlencode({'platform': '京东', 'outlet': outlet_a})}",
            f"/api/netshop/product-insights?dimension=sku&startDate={DAY}&endDate={DAY}&{urlencode({'platform': '京东', 'outlet': outlet_a})}",
            f"/api/netshop/product-insights?dimension=spu&startDate={DAY}&endDate={DAY}&{urlencode({'platform': '京东', 'outlet': outlet_a})}",
            f"/api/netshop/store-panorama?dimension=sku&startDate={DAY}&endDate={DAY}&{urlencode({'platform': '京东', 'outlet': outlet_a})}",
        ]

        # 1. Store account with can_view_cost=False: costPriceCents is None AND availableInventory is None
        for path in endpoints:
            r = self._get(path, can_view_cost=False, staff_key=True, req_id="sgm-nocost")
            self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code}: {r.content}")
            mappings = collect_verified_mappings(r.json())
            self.assertGreater(len(mappings), 0, f"Expected verified erpMapping on {path}")
            for m in mappings:
                self.assertIsNone(m["costPriceCents"], f"costPriceCents leaked on {path}: {m}")
                self.assertIsNone(m["availableInventory"], f"availableInventory leaked on {path}: {m}")
            self.assertNotIn("45600", r.content.decode("utf-8"))

        # 2. Store account with can_view_cost=True: costPriceCents == 45600 BUT availableInventory is STILL None
        for path in endpoints:
            r = self._get(path, can_view_cost=True, staff_key=True, req_id="sgm-cost")
            self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code}: {r.content}")
            mappings = collect_verified_mappings(r.json())
            self.assertGreater(len(mappings), 0, f"Expected verified erpMapping on {path}")
            for m in mappings:
                self.assertEqual(m["costPriceCents"], 45600, f"Expected costPriceCents on {path}: {m}")
                self.assertIsNone(m["availableInventory"], f"Shared availableInventory leaked to store account on {path}: {m}")

        # 3. Admin account sees BOTH original costPriceCents and shared availableInventory
        for path in admin_endpoints:
            r = self._get(path, email=ADMIN_EMAIL, role="admin", scope=None, req_id="sgm-admin")
            self.assertEqual(r.status_code, 200, f"{path} -> {r.status_code}: {r.content}")
            mappings = collect_verified_mappings(r.json())
            self.assertGreater(len(mappings), 0, f"Expected verified erpMapping on admin {path}")
            for m in mappings:
                self.assertEqual(m["costPriceCents"], 45600, f"Expected admin costPriceCents on {path}: {m}")
                self.assertEqual(m["availableInventory"], 78, f"Expected admin availableInventory on {path}: {m}")
