"""Comprehensive tests for Stage 3-B (NetshopExclusion EXCL|) & Stage 3-C (JZT autopilot)."""
from __future__ import annotations

import hashlib
import importlib
import json
import urllib.error
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from urllib.parse import urlencode
from django.db import connection
from django.db.models import F
from django.http import QueryDict
from django.test import TestCase, override_settings
from django.utils import timezone

from access_control.models import AppUser
from customer_service.models import CustomerServiceConversation
from erp_reference.models import ErpComboItem, ErpProductCostHistory
from netshop import exclusions, jzt_autopilot, jzt_economics, jzt_maturity, jzt_negatives
from netshop.errors import NetshopApiError
from netshop.import_service import import_netshop_payload
from netshop.models import (
    JztAutopilotConfig,
    JztNegativeTicket,
    JztPatrolRun,
    NetshopDataRevision,
    NetshopExclusion,
    NetshopImportBatch,
    NetshopImportFingerprint,
    NetshopProductDailyScopeRevision,
    NetshopPromotionScopeRevision,
    NetshopRow,
    NetshopWriteAuthority,
)
from netshop.promotion_insights import read_promotion_insights
from sales.auth import Principal
from sales.tests.factories import TEST_SECRET, signed_headers

from .factories import body_bytes, netshop_row, prepared_payload


MIGRATION_0006 = importlib.import_module("netshop.migrations.0006_netshop_exclusions_and_jzt")


def _bump_netshop_revision(label: str) -> None:
    NetshopDataRevision.objects.get_or_create(
        domain="netshop", defaults={"revision": 0, "source_digest": "0" * 64}
    )
    digest = hashlib.sha256(f"{label}:{uuid.uuid4().hex}".encode()).hexdigest()
    NetshopDataRevision.objects.filter(domain="netshop").update(
        revision=F("revision") + 1,
        source_digest=digest,
    )


class NetshopExclusionsAndParityTests(TestCase):
    def setUp(self) -> None:
        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="netshop-excl-test",
            migration_verify_run_id="netshop-excl-test",
            activated_at=timezone.now(),
        )
        _bump_netshop_revision(f"setup:{self.id()}")
        self.principal = Principal("admin@example.test", "Admin", "admin", None)
        AppUser.objects.create(
            email=self.principal.email,
            display_name="Admin",
            role_id="admin",
            status="active",
            scope=None,
            version=1,
            created_at=timezone.now(),
            updated_at=timezone.now(),
        )

    def tearDown(self) -> None:
        _bump_netshop_revision(f"teardown:{self.id()}")

    def _seed_sku_and_promo_day(self, *, shop: str = "志高商用设备旗舰店", day: str = "2026-09-01") -> tuple[str, str]:
        sku_payload = prepared_payload(
            netshop_row(
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name=shop,
                business_date=day,
                sku_id="SKU-100",
                spu_id="SPU-100",
                product_code="P-100",
                product_name="商用开水器",
                metrics={
                    "pageViews": 200,
                    "visitors": 100,
                    "transactionAmountCents": 50_000,
                    "transactionQuantity": 5,
                    "transactionCustomers": 4,
                    "addCartCustomers": 10,
                    "refundAmountCents": 0,
                },
            ),
            raw_seed=f"sku-{shop}-{day}",
        )
        promo_payload = prepared_payload(
            netshop_row(
                source="jd_promotion",
                dataset="ad",
                platform="京东",
                shop_name=shop,
                business_date=day,
                sku_id="SKU-100",
                spu_id="SPU-100",
                product_code="P-100",
                product_name="商用开水器",
                metrics={
                    "spendCents": 10_000,
                    "netTransactionAmountCents": 40_000,
                    "grossTransactionAmountCents": 40_000,
                    "impressions": 1_000,
                    "clicks": 50,
                    "netOrders": 4,
                },
                raw={"计划ID": "PLAN-1", "搜索词": "商用开水器", "商品名称": "商用开水器"},
            ),
            raw_seed=f"promo-{shop}-{day}",
        )
        r1 = import_netshop_payload(sku_payload, self.principal.email)
        r2 = import_netshop_payload(promo_payload, self.principal.email)
        return r1["batch"]["id"], r2["batch"]["id"]

    def test_aov_spike_never_auto_proposes_exclusion_draft(self) -> None:
        detection = exclusions.detect_exclusion_candidates(
            [
                {
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "businessDate": "2026-09-01",
                    "codeType": "sku",
                    "code": "SKU-AOV",
                    "salesDeductCents": 900_000,
                    "qtyDeduct": 1,
                    "aovSpike": True,
                    "signalType": "aov_spike",
                },
                {
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "businessDate": "2026-09-01",
                    "codeType": "sku",
                    "code": "SKU-BRUSH",
                    "salesDeductCents": 10_000,
                    "qtyDeduct": 2,
                    "warehouse": "刷刷仓",
                },
                {
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "businessDate": "2026-09-01",
                    "codeType": "sku",
                    "code": "SKU-FLAG",
                    "salesDeductCents": 5_000,
                    "qtyDeduct": 1,
                    "jackyunFlag": "刷单",
                },
            ]
        )
        self.assertEqual(detection["skippedAovSpikes"], 1)
        codes = [c["code"] for c in detection["candidates"]]
        self.assertEqual(codes, ["SKU-BRUSH", "SKU-FLAG"])

        for bad_trigger in (
            {"triggerSource": "aov_spike"},
            {"triggerSource": "manual_draft", "signalType": "客单突刺"},
            {"triggerSource": "unknown_auto"},
        ):
            with self.subTest(bad_trigger=bad_trigger):
                with self.assertRaises(NetshopApiError) as ctx:
                    exclusions.propose_exclusion_draft(
                        {
                            "platform": "京东",
                            "shopName": "志高商用设备旗舰店",
                            "businessDate": "2026-09-01",
                            "codeType": "sku",
                            "code": "SKU-100",
                            "salesDeductCents": 10_000,
                            **bad_trigger,
                        }
                    )
                self.assertEqual(ctx.exception.code, "forbidden_exclusion_trigger")

    def test_excl_commit_preserves_source_batches_and_keeps_promotion_insights_reconciled(self) -> None:
        sku_batch_id, promo_batch_id = self._seed_sku_and_promo_day()
        orig_sku_batch = NetshopImportBatch.objects.get(id=sku_batch_id)
        orig_promo_batch = NetshopImportBatch.objects.get(id=promo_batch_id)
        orig_fingerprints = list(
            NetshopImportFingerprint.objects.order_by("id").values("batch_id", "content_hash", "raw_file_hash")
        )
        rev_before = NetshopDataRevision.objects.get(domain="netshop")
        promo_scope_rev_before = NetshopPromotionScopeRevision.objects.get(
            platform="京东", shop_name="志高商用设备旗舰店"
        ).data_version
        prod_scope_rev_before = NetshopProductDailyScopeRevision.objects.get(
            platform="京东", shop_name="志高商用设备旗舰店"
        ).data_version

        result = exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "businessDate": "2026-09-01",
                "codeType": "sku",
                "code": "SKU-100",
                "salesDeductCents": 10_000,
                "qtyDeduct": 1,
                "uvDeduct": 10,
                "buyersDeduct": 1,
                "adSpendDeductCents": 2_500,
                "triggerSource": "jackyun_flag",
                "sourceOrderRefs": ["JY-9901"],
                "note": "吉客云刷单标记",
                "draftId": "draft-excl-1",
            },
            actor_email=self.principal.email,
        )
        self.assertEqual(result["status"], "applied")
        self.assertEqual(len(result["exclusionIds"]), 1)

        # 1) Original batches and fingerprints are 100% untouched.
        sku_batch_after = NetshopImportBatch.objects.get(id=sku_batch_id)
        promo_batch_after = NetshopImportBatch.objects.get(id=promo_batch_id)
        self.assertEqual(sku_batch_after.content_hash, orig_sku_batch.content_hash)
        self.assertEqual(sku_batch_after.row_count, orig_sku_batch.row_count)
        self.assertEqual(promo_batch_after.content_hash, orig_promo_batch.content_hash)
        self.assertEqual(promo_batch_after.row_count, orig_promo_batch.row_count)
        self.assertEqual(
            list(NetshopImportFingerprint.objects.order_by("id").values("batch_id", "content_hash", "raw_file_hash")),
            orig_fingerprints,
        )

        # 2) Synthetic EXCL| batch & negative-delta rows exist.
        excl_batches = NetshopImportBatch.objects.filter(
            id__startswith="excl-batch:京东:志高商用设备旗舰店:2026-09-01"
        )
        self.assertEqual(excl_batches.count(), 2)
        for eb in excl_batches:
            self.assertEqual(eb.status, "completed")
            self.assertGreaterEqual(eb.row_count, 1)
        excl_rows = NetshopRow.objects.filter(source_row_key__startswith="EXCL|")
        self.assertEqual(excl_rows.count(), 2)
        sku_excl_row = excl_rows.get(dataset="sku_daily")
        self.assertEqual(sku_excl_row.transaction_amount_cents, -10_000)
        self.assertEqual(sku_excl_row.transaction_quantity, -1)
        ad_excl_row = excl_rows.get(dataset="ad")
        self.assertEqual(ad_excl_row.spend_cents, -2_500)

        # 3) Revisions bumped cleanly.
        rev_after = NetshopDataRevision.objects.get(domain="netshop")
        self.assertGreater(rev_after.revision, rev_before.revision)
        self.assertNotEqual(rev_after.source_digest, rev_before.source_digest)
        self.assertGreater(
            NetshopPromotionScopeRevision.objects.get(platform="京东", shop_name="志高商用设备旗舰店").data_version,
            promo_scope_rev_before,
        )
        self.assertGreater(
            NetshopProductDailyScopeRevision.objects.get(platform="京东", shop_name="志高商用设备旗舰店").data_version,
            prod_scope_rev_before,
        )

        # 4) promotion_insights aggregateReconciled stays True with exact deducted spend!
        params = QueryDict(
            "platform=京东&outlet=京东%1F志高商用设备旗舰店&startDate=2026-09-01&endDate=2026-09-01"
        )
        insights = read_promotion_insights(self.principal, params)
        source_matrix = insights["sections"]["attribution"]["sourceMatrix"]
        self.assertTrue(source_matrix[0]["aggregateReconciled"], insights["sections"])
        self.assertEqual(insights["sections"].get("invalidShopDates", []), [])
        self.assertEqual(insights["sections"]["summary"]["spend"]["value"], 7_500)

        # 5) Revert restores exact original totals & aggregate parity without touching original batches
        #    and WITHOUT issuing DELETE on netshop_import_batches (PG17 teruisi_netshop_writer ACL)!
        batch_delete_sqls: list[str] = []

        def guard_batch_delete(execute, sql, params, many, context):
            lowered = " ".join(sql.lower().split())
            if lowered.startswith("delete") and "netshop_import_batches" in lowered:
                batch_delete_sqls.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(guard_batch_delete):
            revert_res = exclusions.revert_exclusion(result["exclusionIds"][0], actor_email=self.principal.email)
        self.assertEqual(batch_delete_sqls, [])
        self.assertEqual(revert_res["status"], "reverted")
        self.assertEqual(NetshopExclusion.objects.get(id=result["exclusionIds"][0]).status, "reverted")
        self.assertFalse(NetshopRow.objects.filter(source_row_key__startswith="EXCL|").exists())
        reverted_batches = list(
            NetshopImportBatch.objects.filter(id__startswith="excl-batch:京东:志高商用设备旗舰店:2026-09-01")
        )
        self.assertEqual(len(reverted_batches), 2)
        for rb in reverted_batches:
            self.assertEqual(rb.status, "reverted")
            self.assertEqual(rb.row_count, 0)
            self.assertEqual(rb.inserted_count, 0)
            self.assertIsNone(rb.completed_at)
        insights_reverted = read_promotion_insights(self.principal, params)
        self.assertTrue(
            insights_reverted["sections"]["attribution"]["sourceMatrix"][0]["aggregateReconciled"],
            insights_reverted["sections"],
        )
        self.assertEqual(insights_reverted["sections"]["summary"]["spend"]["value"], 10_000)

        # 6) Re-applying an exclusion on the same (platform, shop, date) cleanly sets status="completed"
        #    via update_or_create without any DELETE or unique-key collision.
        with connection.execute_wrapper(guard_batch_delete):
            reapplied = exclusions.apply_exclusion_confirmed(
                {
                    "platform": "京东",
                    "shopName": "志高商用设备旗舰店",
                    "businessDate": "2026-09-01",
                    "codeType": "sku",
                    "code": "SKU-100",
                    "salesDeductCents": 8_000,
                    "qtyDeduct": 1,
                    "adSpendDeductCents": 1_500,
                    "triggerSource": "jackyun_flag",
                    "draftId": "draft-excl-reapply",
                },
                actor_email=self.principal.email,
            )
        self.assertEqual(batch_delete_sqls, [])
        self.assertEqual(reapplied["status"], "applied")
        completed_again = list(
            NetshopImportBatch.objects.filter(
                id__startswith="excl-batch:京东:志高商用设备旗舰店:2026-09-01",
                status="completed",
            )
        )
        self.assertEqual(len(completed_again), 2)
        for cb in completed_again:
            self.assertGreaterEqual(cb.row_count, 1)
            self.assertIsNotNone(cb.completed_at)

    def test_cross_trigger_exclusion_replaces_without_double_deduction(self) -> None:
        self._seed_sku_and_promo_day()
        exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "businessDate": "2026-09-01",
                "codeType": "sku",
                "code": "SKU-100",
                "salesDeductCents": 10_000,
                "adSpendDeductCents": 2_000,
                "triggerSource": "jackyun_flag",
                "draftId": "draft-1",
            },
            actor_email=self.principal.email,
        )
        exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "businessDate": "2026-09-01",
                "codeType": "sku",
                "code": "SKU-100",
                "salesDeductCents": 12_000,
                "adSpendDeductCents": 3_000,
                "triggerSource": "brush_warehouse",
                "draftId": "draft-2",
            },
            actor_email=self.principal.email,
        )
        active = NetshopExclusion.objects.filter(
            platform="京东", shop_name="志高商用设备旗舰店", business_date="2026-09-01", code="SKU-100"
        ).exclude(status="reverted")
        self.assertEqual(active.count(), 1)
        self.assertEqual(active.first().trigger_source, "brush_warehouse")
        self.assertEqual(
            NetshopRow.objects.get(source_row_key__startswith="EXCL|", dataset="sku_daily").transaction_amount_cents,
            -12_000,
        )
        self.assertEqual(
            NetshopRow.objects.get(source_row_key__startswith="EXCL|", dataset="ad").spend_cents,
            -3_000,
        )

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_hmac_exclusion_endpoints_and_replay_fencing(self) -> None:
        self._seed_sku_and_promo_day()
        propose_body = body_bytes(
            {
                "platform": "京东",
                "shopName": "志高商用设备旗舰店",
                "businessDate": "2026-09-01",
                "codeType": "sku",
                "code": "SKU-100",
                "salesDeductCents": 5_000,
                "jackyunFlag": "刷单",
            }
        )
        propose_resp = self.client.post(
            "/api/netshop/exclusions/propose",
            data=propose_body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers("/api/netshop/exclusions/propose", method="POST", body=propose_body, request_id="excl-prop-1"),
        )
        self.assertEqual(propose_resp.status_code, 200, propose_resp.content)
        self.assertEqual(propose_resp.json()["actionKind"], "netshop_exclusion_draft")

        confirm_payload = propose_resp.json()["payload"]
        confirm_body = body_bytes(confirm_payload)
        h = signed_headers("/api/netshop/exclusions/confirm", method="POST", body=confirm_body, request_id="excl-conf-1")
        r1 = self.client.post("/api/netshop/exclusions/confirm", data=confirm_body, content_type="application/json; charset=utf-8", headers=h)
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertEqual(r1.get("X-Teruisi-Write-Replay"), None)

        # Replay with identical request_id returns cached replay without double-writing.
        h2 = signed_headers("/api/netshop/exclusions/confirm", method="POST", body=confirm_body, request_id="excl-conf-1")
        r2 = self.client.post("/api/netshop/exclusions/confirm", data=confirm_body, content_type="application/json; charset=utf-8", headers=h2)
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertEqual(r2.get("X-Teruisi-Write-Replay"), "1")
        self.assertEqual(NetshopExclusion.objects.count(), 1)

        list_url = f"/api/netshop/exclusions?{urlencode({'platform': '京东'})}"
        list_resp = self.client.get(
            list_url,
            headers=signed_headers(list_url, method="GET", request_id="excl-list-1"),
        )
        self.assertEqual(list_resp.status_code, 200, list_resp.content)
        self.assertTrue(list_resp.has_header("X-Netshop-Data-Revision"))
        self.assertEqual(list_resp.json()["count"], 1)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_scoped_user_exclusions_list_never_leaks_cross_platform_rows(self) -> None:
        NetshopExclusion.objects.create(
            platform="京东",
            shop_name="志高商用设备旗舰店",
            business_date="2026-09-02",
            code_type="sku",
            code="SKU-JD-1",
            sales_deduct_cents=10_000,
            trigger_source="jackyun_flag",
            status="applied",
            created_by=self.principal.email,
        )
        NetshopExclusion.objects.create(
            platform="天猫",
            shop_name="天猫-志高亿玖专卖店",
            business_date="2026-09-02",
            code_type="spu",
            code="SPU-TM-1",
            sales_deduct_cents=20_000,
            trigger_source="brush_warehouse",
            status="applied",
            created_by=self.principal.email,
        )
        _bump_netshop_revision("scoped-excl-list")

        jd_scope = {"platforms": ["京东"], "warehouses": [], "channels": []}
        # Calling GET /api/netshop/exclusions WITHOUT ?platform= must ONLY return 京东 rows!
        scoped_resp = self.client.get(
            "/api/netshop/exclusions",
            headers=signed_headers(
                "/api/netshop/exclusions",
                method="GET",
                role="viewer",
                scope=jd_scope,
                request_id="excl-scoped-list-1",
            ),
        )
        self.assertEqual(scoped_resp.status_code, 200, scoped_resp.content)
        scoped_items = scoped_resp.json()["items"]
        self.assertEqual(len(scoped_items), 1)
        self.assertEqual({item["platform"] for item in scoped_items}, {"京东"})
        self.assertEqual(scoped_items[0]["code"], "SKU-JD-1")

        # Explicitly asking for 天猫 returns 403
        tm_url = f"/api/netshop/exclusions?{urlencode({'platform': '天猫'})}"
        tm_resp = self.client.get(
            tm_url,
            headers=signed_headers(
                tm_url,
                method="GET",
                role="viewer",
                scope=jd_scope,
                request_id="excl-scoped-list-2",
            ),
        )
        self.assertEqual(tm_resp.status_code, 403, tm_resp.content)

        # Unscoped admin calling without ?platform= still sees both 京东 and 天猫
        admin_resp = self.client.get(
            "/api/netshop/exclusions",
            headers=signed_headers(
                "/api/netshop/exclusions",
                method="GET",
                role="admin",
                scope=None,
                request_id="excl-admin-list-all",
            ),
        )
        self.assertEqual(admin_resp.status_code, 200, admin_resp.content)
        self.assertEqual({item["platform"] for item in admin_resp.json()["items"]}, {"京东", "天猫"})


class JztShadowMaturityEconomicsNegativesTests(TestCase):
    def setUp(self) -> None:
        _bump_netshop_revision(f"setup:{self.id()}")
        self.shop = "志高商用设备旗舰店"
        self.admin = Principal("admin@example.test", "Admin", "admin", None)
        AppUser.objects.create(
            email=self.admin.email,
            display_name="Admin",
            role_id="admin",
            status="active",
            scope=None,
            version=1,
            created_at=timezone.now(),
            updated_at=timezone.now(),
        )
        self.config = JztAutopilotConfig.objects.create(
            shop_name=self.shop,
            account_id="701455",
            dry_run=True,
            shadow_started_at=timezone.now(),
            enabled=True,
            roi_fuse_window_days=14,
            roi_fuse_threshold=Decimal("1.50"),
            max_total_day_budget_cents=100_000,
            target_margin_bps=2500,
        )

    def tearDown(self) -> None:
        _bump_netshop_revision(f"teardown:{self.id()}")

    def _add_promo_row(self, day: str, *, plan_id: str = "PLAN-1", search_term: str = "商用开水器", spend_cents: int = 1000, amount_cents: int = 3000, clicks: int = 10, orders: int = 1, raw_extra: dict | None = None) -> None:
        key = f"test-promo|{self.shop}|{day}|{plan_id}|{search_term}|{uuid.uuid4().hex[:8]}"
        NetshopRow.objects.create(
            source_row_key=key,
            source_row_hash="c" * 64,
            first_import_batch_id="b-promo",
            last_import_batch_id="b-promo",
            source_row_number=1,
            source="jd_promotion",
            dataset="ad",
            platform="京东",
            shop_name=self.shop,
            business_date=day,
            sku_id="SKU-1",
            spu_id="SPU-1",
            product_name="商用开水器",
            spend_cents=spend_cents,
            net_transaction_amount_cents=amount_cents,
            gross_transaction_amount_cents=amount_cents,
            clicks=clicks,
            impressions=clicks * 10,
            net_orders=orders,
            metrics_json={"spendCents": spend_cents, "netTransactionAmountCents": amount_cents, "clicks": clicks, "netOrders": orders},
            raw_json={"计划ID": plan_id, "搜索词": search_term, **(raw_extra or {})},
            created_at=day,
            updated_at=day,
        )
        _bump_netshop_revision(f"promo:{key}")

    def _add_search_word(self, day: str, word: str, *, orders: int = 2, amount_cents: int = 80_000) -> None:
        NetshopRow.objects.create(
            source_row_key=f"test-sw|{self.shop}|{day}|{word}",
            source_row_hash="d" * 64,
            first_import_batch_id="b-sw",
            last_import_batch_id="b-sw",
            source_row_number=1,
            source="jd_search_words",
            dataset="search_words_daily",
            platform="京东",
            shop_name=self.shop,
            business_date=day,
            product_code=word,
            product_name=word,
            transaction_orders=orders,
            transaction_amount_cents=amount_cents,
            transaction_customers=orders,
            search_clicks=20,
            metrics_json={"transactionOrders": orders, "transactionAmountCents": amount_cents},
            raw_json={"搜索词": word},
            created_at=day,
            updated_at=day,
        )
        _bump_netshop_revision(f"sw:{day}:{word}")

    def test_maturity_cutoff_r_infinity_and_immature_guard(self) -> None:
        as_of = date(2026, 9, 25)
        self.assertEqual(jzt_maturity.matured_cutoff(as_of, 7), date(2026, 9, 17))
        self.assertEqual(jzt_maturity.matured_cutoff(as_of, 14), date(2026, 9, 10))

        early = {date(2026, 9, d): 100 for d in range(1, 11)}
        mature = {date(2026, 9, d): 145 for d in range(1, 11)}
        res_ok = jzt_maturity.compute_r_infinity(early, mature, as_of=as_of, maturity_days=14, min_matured_days=10)
        self.assertAlmostEqual(res_ok["value"], 1.45, places=3)

        res_short = jzt_maturity.compute_r_infinity(early, mature, as_of=as_of, maturity_days=14, min_matured_days=20)
        self.assertIsNone(res_short["value"])

        # Only immature spend in recent 5 days -> roiKnown must stay False (never false-fuse).
        self._add_promo_row("2026-09-22", spend_cents=5_000, amount_cents=0, orders=0)
        summary = jzt_maturity.window_maturity_summary(self.shop, date(2026, 9, 11), date(2026, 9, 24), as_of=as_of, maturity_days=14)
        self.assertFalse(summary["roiKnown"])
        self.assertIsNone(summary["maturedRoi"])

    def test_economics_breakeven_and_max_cpc(self) -> None:
        be_var, be_full, no_var, no_full = jzt_economics.breakeven(
            to_hand_price=100_00,
            cost=50_00,
            variable_fee_rate=Decimal("0.10"),
            fixed_fee_rate=Decimal("0.05"),
        )
        # pi_var = 100*(0.9)-50 = 40 -> be_var = 100/40 = 2.5
        # pi_full = 100*(0.85)-50 = 35 -> be_full = 100/35 = 2.8571
        self.assertFalse(no_var)
        self.assertFalse(no_full)
        self.assertEqual(be_var, Decimal("2.5000"))
        self.assertEqual(be_full, Decimal("2.8571"))

        tgt = jzt_economics.target_roi(be_var, tier="potential")  # 2.5 * 1.2 = 3.0
        self.assertEqual(tgt, Decimal("3.0000"))
        self.assertEqual(jzt_economics.max_cpc_cents(Decimal("0.03"), 100_00, tgt), 100)

        # Fallback from margin bps & ERP cost history lookup
        NetshopRow.objects.create(
            source_row_key="master-sku-1",
            source_row_hash="e" * 64,
            first_import_batch_id="b-master",
            last_import_batch_id="b-master",
            source_row_number=1,
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name=self.shop,
            snapshot_date="2026-09-20",
            sku_id="SKU-ECON",
            product_code="ERP-100",
            price_cents=20_000,
            raw_json={"SKU商家编码": "ERP-100"},
            created_at="2026-09-20",
            updated_at="2026-09-20",
        )
        _bump_netshop_revision("master-sku-1")
        ErpProductCostHistory.objects.create(
            product_code="ERP-100",
            effective_from=date(2026, 9, 1),
            unit_cost_cents=10_000,
            source_kind="erp_import",
        )
        econ_map = jzt_economics.sku_economics(self.shop, ["SKU-ECON", "SKU-MISSING"], as_of=date(2026, 9, 25))
        self.assertEqual(econ_map["SKU-ECON"].economics_source, "erp_cost_history")
        self.assertIsNotNone(econ_map["SKU-ECON"].be_roi_marginal)
        # 没有成本就没有保本线，不按默认毛利猜。
        self.assertEqual(econ_map["SKU-MISSING"].economics_source, "unknown")
        self.assertIsNone(econ_map["SKU-MISSING"].be_roi_marginal)
        self.assertIsNone(econ_map["SKU-MISSING"].be_roi_full)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_cost_lookup_sends_the_target_date_in_batches_and_keeps_failures_apart(self) -> None:
        codes = [f"C{index:04d}" for index in range(1_200)]
        bodies: list[dict] = []

        class Found:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def read(self, _limit=None):
                return json.dumps({"costs": {code: {"unitCostCents": 100} for code in self.body["productCodes"][:1]}}).encode()

        def lookup(req, timeout=6):
            body = json.loads(req.data.decode("utf-8"))
            bodies.append(body)
            if len(bodies) == 2:
                raise urllib.error.HTTPError(req.full_url, 400, "bad request", {}, None)
            return Found(body)

        with patch("urllib.request.urlopen", side_effect=lookup), self.assertLogs("netshop.jzt_economics", "WARNING"):
            costs, reached, failed = jzt_economics._lookup_erp_unit_cost_cents_http(codes, date(2026, 9, 25))
        self.assertEqual([len(body["productCodes"]) for body in bodies], [500, 500, 200])
        self.assertEqual({body["targetDate"] for body in bodies}, {"2026-09-25"})
        self.assertTrue(all("asOf" not in body for body in bodies))
        self.assertTrue(reached)
        self.assertEqual(failed, set(codes[500:1000]))
        self.assertEqual(sorted(costs), ["C0000", "C1000"])
        with patch("netshop.jzt_economics._lookup_erp_unit_cost_cents", return_value=({}, {"ERP-F"})):
            NetshopRow.objects.create(
                source_row_key="master-failed", source_row_hash="h", first_import_batch_id="b",
                last_import_batch_id="b", source_row_number=1, source="jd_product_master", dataset="product_master",
                platform="京东", shop_name=self.shop, snapshot_date="2026-09-20", sku_id="SKU-F", price_cents=100,
                raw_json={"SKU商家编码": "ERP-F"}, created_at="2026-09-20", updated_at="2026-09-20")
            _bump_netshop_revision("master-failed")
            econ = jzt_economics.sku_economics(self.shop, ["SKU-F"], as_of=date(2026, 9, 25))["SKU-F"]
        self.assertEqual((econ.economics_source, econ.missing, econ.be_roi_marginal),
                         ("unknown", ["cost_lookup_failed"], None))

    def test_sku_economics_combo_bom_dev_fallback_and_split_http(self) -> None:
        as_of = date(2026, 9, 25)
        for idx, (sku_id, pcode, price_cents) in enumerate(
            [
                ("SKU-COMBO-OK", "COMBO-OK", 30_000),
                ("SKU-COMBO-MISS", "COMBO-MISS", 30_000),
            ],
            1,
        ):
            NetshopRow.objects.create(
                source_row_key=f"master-combo-{idx}",
                source_row_hash=f"{idx:064x}",
                first_import_batch_id="b-master-combo",
                last_import_batch_id="b-master-combo",
                source_row_number=idx,
                source="jd_product_master",
                dataset="product_master",
                platform="京东",
                shop_name=self.shop,
                snapshot_date="2026-09-20",
                sku_id=sku_id,
                product_code=pcode,
                price_cents=price_cents,
                raw_json={"SKU商家编码": pcode},
                created_at="2026-09-20",
                updated_at="2026-09-20",
            )
        _bump_netshop_revision("master-combo")

        ErpProductCostHistory.objects.create(
            product_code="COMBO-C1",
            effective_from=date(2026, 9, 1),
            unit_cost_cents=6_000,
            source_kind="erp_import",
        )
        ErpProductCostHistory.objects.create(
            product_code="COMBO-C2",
            effective_from=date(2026, 9, 10),
            unit_cost_cents=3_000,
            source_kind="erp_import",
        )
        # Complete combo: 6000 * 1 + 3000 * 2 = 12000
        ErpComboItem.objects.create(
            parent_code="COMBO-OK",
            child_code="COMBO-C1",
            child_quantity_milli=1_000,
            source_row_number=1,
            last_import_batch_id="cb-1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-OK",
            child_code="COMBO-C2",
            child_quantity_milli=2_000,
            source_row_number=2,
            last_import_batch_id="cb-1",
        )
        # Incomplete combo: missing COMBO-C3 cost -> must fail closed
        ErpComboItem.objects.create(
            parent_code="COMBO-MISS",
            child_code="COMBO-C1",
            child_quantity_milli=1_000,
            source_row_number=3,
            last_import_batch_id="cb-1",
        )
        ErpComboItem.objects.create(
            parent_code="COMBO-MISS",
            child_code="COMBO-C3",
            child_quantity_milli=1_000,
            source_row_number=4,
            last_import_batch_id="cb-1",
        )

        # 1) Single-DB development fallback resolves combo BOM identically
        dev_map = jzt_economics.sku_economics(
            self.shop,
            ["SKU-COMBO-OK", "SKU-COMBO-MISS"],
            as_of=as_of,
            variable_fee_rate=Decimal("0.10"),
            fixed_fee_rate=Decimal("0.05"),
        )
        ok_dev = dev_map["SKU-COMBO-OK"]
        self.assertEqual(ok_dev.cost_cents, 12_000)
        self.assertEqual(ok_dev.economics_source, "erp_cost_history")
        # pi_var = 30000*0.9 - 12000 = 15000 -> be_var = 30000/15000 = 2.0000
        self.assertEqual(ok_dev.be_roi_marginal, Decimal("2.0000"))
        self.assertIsNotNone(ok_dev.be_roi_full)

        miss_dev = dev_map["SKU-COMBO-MISS"]
        self.assertIsNone(miss_dev.cost_cents)
        self.assertIsNone(miss_dev.be_roi_marginal)
        self.assertIsNone(miss_dev.be_roi_full)
        self.assertEqual(miss_dev.missing, ["no_cost"])

        # 2) Split-role netshop_reader HTTP :8091 mode (zero cross-domain SQL to erp tables)
        class FakeLookupResp:
            def __init__(self, body_obj: dict):
                self._raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=6):
            self.assertIn(":8091/api/erp-reference/cost-history/lookup", req.full_url)
            return FakeLookupResp(
                {
                    "ok": True,
                    "targetDate": as_of.isoformat(),
                    "costs": {
                        "COMBO-OK": {
                            "productCode": "COMBO-OK",
                            "unitCostCents": 12_000,
                            "costCurrency": "CNY",
                            "effectiveFrom": "2026-09-10",
                            "effectiveTo": None,
                            "sourceKind": "combo_bom",
                            "sourceRef": "combo_bom:COMBO-OK",
                            "resolvedVia": "combo_bom",
                            "bomComponents": [
                                {"childCode": "COMBO-C1", "childQuantityMilli": 1000, "unitCostCents": 6000},
                                {"childCode": "COMBO-C2", "childQuantityMilli": 2000, "unitCostCents": 3000},
                            ],
                        },
                        "COMBO-MISS": None,
                    },
                    "matchedCount": 1,
                }
            )

        forbidden_sql_hits: list[str] = []

        def guard_erp_sql(execute, sql, params, many, context):
            lowered = sql.lower()
            if "erp_product_cost_history" in lowered or "erp_combo_items" in lowered:
                forbidden_sql_hits.append(sql)
            return execute(sql, params, many, context)

        with (
            override_settings(DJANGO_PROCESS_ROLE="netshop_reader"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            connection.execute_wrapper(guard_erp_sql),
        ):
            http_map = jzt_economics.sku_economics(
                self.shop,
                ["SKU-COMBO-OK", "SKU-COMBO-MISS"],
                as_of=as_of,
                variable_fee_rate=Decimal("0.10"),
                fixed_fee_rate=Decimal("0.05"),
            )

        self.assertEqual(forbidden_sql_hits, [])
        self.assertEqual(http_map["SKU-COMBO-OK"].cost_cents, 12_000)
        self.assertEqual(http_map["SKU-COMBO-OK"].be_roi_marginal, Decimal("2.0000"))
        self.assertEqual(http_map["SKU-COMBO-OK"].economics_source, "erp_cost_history")
        self.assertIsNone(http_map["SKU-COMBO-MISS"].cost_cents)
        self.assertIsNone(http_map["SKU-COMBO-MISS"].be_roi_marginal)
        self.assertEqual(http_map["SKU-COMBO-MISS"].missing, ["no_cost"])

        # 3) Any non-development role (not only netshop_reader/writer) must stay HTTP-only and never query ERP ORM
        with (
            override_settings(DJANGO_PROCESS_ROLE="bi_reader"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            connection.execute_wrapper(guard_erp_sql),
        ):
            bi_costs, bi_failed = jzt_economics._lookup_erp_unit_cost_cents(["COMBO-OK"], as_of)
        self.assertEqual(forbidden_sql_hits, [])
        self.assertEqual(bi_costs, {"COMBO-OK": 12_000})
        self.assertEqual(bi_failed, set())

        # 4) Malformed lookup dict missing unitCostCents fails closed (returns None -> batch marked failed)
        self.assertIsNone(jzt_economics._costs_from_lookup({"costs": {"COMBO-OK": {}}}))
        self.assertIsNone(jzt_economics._costs_from_lookup({"costs": {"COMBO-OK": {"unitCostCents": None}}}))
        self.assertIsNone(jzt_economics._costs_from_lookup({"costs": {"COMBO-OK": {"unitCostCents": True}}}))
        self.assertIsNone(jzt_economics._costs_from_lookup({"costs": {"COMBO-OK": {"unitCostCents": -100}}}))

        def malformed_lookup(req, timeout=6):
            return FakeLookupResp({"costs": {"COMBO-OK": {}}})

        with (
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=malformed_lookup),
            self.assertLogs("netshop.jzt_economics", "WARNING"),
        ):
            bad_costs, bad_reached, bad_failed = jzt_economics._lookup_erp_unit_cost_cents_http(["COMBO-OK"], as_of)
        self.assertTrue(bad_reached)
        self.assertEqual(bad_costs, {})
        self.assertEqual(bad_failed, {"COMBO-OK"})

        # 5) Dataset-records fallback validates unit_cost_cents and marks malformed chunks as failed
        def malformed_dataset(req, timeout=6):
            return FakeLookupResp(
                {
                    "rows": [
                        {
                            "product_code": "COMBO-OK",
                            "effective_from": "2026-09-01",
                            "effective_to": None,
                            "unit_cost_cents": "not-an-int",
                        }
                    ],
                    "hasMore": False,
                }
            )

        with (
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=malformed_dataset),
            self.assertLogs("netshop.jzt_economics", "WARNING"),
        ):
            ds_costs, ds_reached, ds_failed = jzt_economics._lookup_erp_cost_dataset_records(
                "http://127.0.0.1:8091", ["COMBO-OK"], as_of
            )
        self.assertTrue(ds_reached)
        self.assertEqual(ds_costs, {})
        self.assertEqual(ds_failed, {"COMBO-OK"})

    def test_natural_and_cs_keyword_protection(self) -> None:
        as_of = date(2026, 9, 25)
        self._add_search_word("2026-09-24", "商用开水器", orders=3, amount_cents=120_000)
        CustomerServiceConversation.objects.create(
            conversation_key="cs-conv-1",
            first_import_batch_id="cs-b1",
            last_import_batch_id="cs-b1",
            shop_name=self.shop,
            consulted_at="2026-09-24 10:00:00",
            product_name="380V商用电炸炉",
            consultation_type="售前参数咨询",
            match_status="matched",
            match_confidence="high",
            messages=[{"sender": "customer", "text": "请问电炸炉需要接380V三相电吗"}],
        )

        res = jzt_negatives.create_negative_tickets(
            self.config,
            [
                {
                    "campaign_id": "PLAN-1",
                    "adgroup_id": "GRP-1",
                    "words": [
                        {"word": "商用开水器", "match": "exact"},
                        {"word": "商用", "match": "phrase"},
                        {"word": "电炸炉", "match": "exact"},
                        {"word": "家用塑料杯", "match": "exact", "clicks": 25, "orders": 0},
                    ],
                    "reason": "高点击零转化测试",
                }
            ],
            as_of=as_of,
        )
        blocked_words = {b["word"]: b["protectionReasons"] for b in res["blockedProtected"]}
        self.assertIn("商用开水器", blocked_words)
        self.assertIn("natural_converting_term", blocked_words["商用开水器"])
        self.assertIn("商用", blocked_words)
        self.assertIn("phrase_blocks_natural_term", blocked_words["商用"])
        self.assertIn("电炸炉", blocked_words)
        self.assertTrue(
            any(r.startswith("cs_inquiry") for r in blocked_words["电炸炉"]),
            blocked_words["电炸炉"],
        )

        # Only the unprotected word enters JztNegativeTicket & draft payload
        self.assertEqual(len(res["tickets"]), 1)
        ticket = res["tickets"][0]
        self.assertEqual(ticket.status, "shadow")
        self.assertEqual([w["word"] for w in ticket.words_json], ["家用塑料杯"])
        self.assertEqual(res["draft"]["actionKind"], "jzt_negative_keyword_draft")

        # Defense-in-depth: confirm_jzt_action rejects protected words even if sent directly
        with self.assertRaises(NetshopApiError) as ctx:
            jzt_autopilot.confirm_jzt_action(
                {
                    "action": "apply_negatives",
                    "shopName": self.shop,
                    "asOf": as_of.isoformat(),
                    "items": [{"campaign_id": "PLAN-1", "words": [{"word": "商用开水器", "match": "exact"}]}],
                },
                self.admin.email,
            )
        self.assertEqual(ctx.exception.code, "protected_keyword_blocked")

    def test_7day_shadow_gate_and_oauth_block_then_allow(self) -> None:
        # 1) Default dry_run=True -> patrol creates shadow_logged run & live confirm is blocked
        patrol1 = jzt_autopilot.run_daily_patrol(
            shop_name=self.shop,
            as_of=date(2026, 9, 25),
            candidate_negatives=[
                {"campaign_id": "PLAN-1", "words": [{"word": "家用塑料杯", "match": "exact"}]}
            ],
        )
        self.assertEqual(patrol1["runs"][0]["status"], "shadow_logged")
        self.assertTrue(patrol1["runs"][0]["dryRun"])
        self.assertFalse(patrol1["runs"][0]["liveGate"]["allowed"])
        self.assertFalse(patrol1["runs"][0]["liveGate"]["liveDispatchSupported"])
        self.assertEqual(patrol1["runs"][0]["liveGate"]["reason"], "oauth_credentials_missing")
        ticket_id = patrol1["runs"][0]["ticketIds"][0]

        with self.assertRaises(NetshopApiError) as ctx:
            jzt_autopilot.confirm_jzt_action(
                {"action": "apply_negatives", "shopName": self.shop, "ticketIds": [ticket_id]},
                self.admin.email,
            )
        self.assertEqual(ctx.exception.code, "jzt_live_write_blocked")

        # Manual export confirmation works cleanly without faking external API execution!
        manual_res = jzt_autopilot.confirm_jzt_action(
            {"action": "manual_export_confirm", "shopName": self.shop, "ticketIds": [ticket_id]},
            self.admin.email,
        )
        self.assertTrue(manual_res["ok"])
        self.assertFalse(manual_res["externalDispatched"])
        self.assertEqual(manual_res["executionMode"], "manual_export_receipt")

        # 2) dry_run=False with >=8 elapsed days BUT only 1 shadow run -> STILL blocked by shadow_ready_days_lt_7!
        self.config.dry_run = False
        self.config.shadow_started_at = timezone.now() - timedelta(days=8)
        self.config.save(update_fields=["dry_run", "shadow_started_at"])
        gate_1run = jzt_autopilot.check_live_write_gate(self.config)
        self.assertFalse(gate_1run["allowed"])
        self.assertIn("shadow_ready_days_lt_7", gate_1run["reasons"])
        self.assertIn("oauth_credentials_missing", gate_1run["reasons"])

        # 3) Seed 7 distinct patrol_date days with readiness.ok == True, still zero OAuth keys -> STILL blocked
        for offset in range(7):
            p_day = (date(2026, 9, 18) + timedelta(days=offset)).isoformat()
            JztPatrolRun.objects.create(
                config=self.config,
                patrol_date=p_day,
                dry_run=True,
                status="shadow_logged",
                mature_roi_payload={"readiness": {"ok": True}, "roiKnown": True, "maturedRoi": 2.4},
            )
        gate_no_oauth = jzt_autopilot.check_live_write_gate(self.config)
        self.assertFalse(gate_no_oauth["allowed"])
        self.assertEqual(gate_no_oauth["qualifiedShadowDaysCount"], 7)
        self.assertFalse(gate_no_oauth["liveDispatchSupported"])
        self.assertEqual(gate_no_oauth["reason"], "oauth_credentials_missing")
        self.assertEqual(gate_no_oauth["reasons"], ["oauth_credentials_missing"])

        # 4) All satisfied (dry_run=False, >=7 distinct ready shadow days, OAuth configured + real dispatcher) -> allowed!
        dispatched_calls = []

        def fake_oauth_dispatcher(*, config, items, actor_email):
            dispatched_calls.append((config.shop_name, len(items), actor_email))
            return {"ok": True, "provider": "jzt_open_api", "requestId": "jzt-ext-1"}

        with patch.dict(
            "os.environ",
            {
                "TERUISI_JZT_APP_KEY": "app-key-test",
                "TERUISI_JZT_APP_SECRET": "app-secret-test",
                "TERUISI_JZT_ACCESS_TOKEN": "access-token-test",
            },
        ):
            gate_ok = jzt_autopilot.check_live_write_gate(self.config, oauth_dispatcher=fake_oauth_dispatcher)
            self.assertTrue(gate_ok["allowed"])
            self.assertTrue(gate_ok["liveDispatchSupported"])
            applied = jzt_autopilot.confirm_jzt_action(
                {"action": "apply_negatives", "shopName": self.shop, "ticketIds": [ticket_id]},
                self.admin.email,
                oauth_dispatcher=fake_oauth_dispatcher,
            )
            self.assertEqual(applied["status"], "open")
            self.assertTrue(applied["externalDispatched"])
            self.assertEqual(len(dispatched_calls), 1)
            self.assertEqual(JztNegativeTicket.objects.get(id=ticket_id).status, "open")

    def test_one_way_fuse_intraday_spike_zero_order_guard_and_admin_reset(self) -> None:
        # 1) Intraday / 3-day 0 orders NEVER triggers budget spike or kills keywords
        guard_0_orders = jzt_autopilot.check_intraday_budget_spike(
            self.config,
            current_day_spend_cents=140_000,  # 140% <= 150%
            current_day_budget_cents=100_000,
            zero_order_days=3,
        )
        self.assertFalse(guard_0_orders["spikeDetected"])
        self.assertTrue(guard_0_orders["zeroOrderKillBlocked"])

        # 2) Low matured ROI trips fuse (False -> True)
        f1 = jzt_autopilot.evaluate_fuse(
            self.config, as_of=date(2026, 9, 25), roi_value=1.10, roi_known=True
        )
        self.assertTrue(f1["fused"])
        self.assertTrue(f1["changed"])
        self.assertEqual(f1["fuseKind"], "roi")

        # 3) Strictly one-way: high ROI NEVER clears fuse automatically!
        f2 = jzt_autopilot.evaluate_fuse(
            self.config, as_of=date(2026, 9, 26), roi_value=8.00, roi_known=True
        )
        self.assertTrue(f2["fused"])
        self.assertFalse(f2["changed"])
        self.config.refresh_from_db()
        self.assertTrue(self.config.fused)

        # 4) While fused, only downgrade actions pass; scale-up actions are blocked
        allowed, blocked = jzt_autopilot.filter_proposals_by_fuse(
            self.config,
            [
                {"actionType": "bid_down", "sku": "S1"},
                {"actionType": "negative_keyword", "word": "bad"},
                {"actionType": "bid_up", "sku": "S2"},
                {"actionType": "budget_up", "campaign": "C1"},
            ],
        )
        self.assertEqual([a["actionType"] for a in allowed], ["bid_down", "negative_keyword"])
        self.assertEqual([b["actionType"] for b in blocked], ["bid_up", "budget_up"])

        # 5) Scoped / non-admin cannot reset fuse; unscoped L1 admin can reset
        with self.assertRaises(NetshopApiError) as ctx:
            jzt_autopilot.reset_fuse(self.config, "op@example.test", role="operator", scope=None)
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(NetshopApiError):
            jzt_autopilot.reset_fuse(self.config, "scoped@example.test", role="admin", scope={"platforms": ["京东"], "warehouses": [], "channels": []})

        jzt_autopilot.reset_fuse(self.config, self.admin.email, role="admin", scope=None, reason="人工复核通过")
        self.config.refresh_from_db()
        self.assertFalse(self.config.fused)
        self.assertEqual(self.config.fuse_reset_by, self.admin.email)

        # 6) >150% intraday spend spike trips budget fuse
        f3 = jzt_autopilot.evaluate_fuse(
            self.config,
            as_of=date(2026, 9, 27),
            intraday_spend_cents=160_000,  # 160% > 150%
            day_budget_cents=100_000,
        )
        self.assertTrue(f3["fused"])
        self.assertEqual(f3["fuseKind"], "budget")

    def test_next_day_negative_ticket_verification_and_data_readiness(self) -> None:
        # Data readiness requires both jd_promotion and jd_search_words up to yesterday
        self._add_promo_row("2026-09-24")
        r_missing_sw = jzt_autopilot.data_readiness(self.shop, date(2026, 9, 25))
        self.assertFalse(r_missing_sw["ok"])
        self._add_search_word("2026-09-24", "商用开水器")
        r_ready = jzt_autopilot.data_readiness(self.shop, date(2026, 9, 25))
        self.assertTrue(r_ready["ok"])

        run = JztPatrolRun.objects.create(
            config=self.config,
            patrol_date="2026-09-21",
            dry_run=False,
            status="applied",
        )
        t_fail = JztNegativeTicket.objects.create(
            config=self.config,
            patrol_run=run,
            campaign_id="PLAN-1",
            words_json=[{"word": "漏网之词", "match": "exact"}],
            status="open",
        )
        t_pass = JztNegativeTicket.objects.create(
            config=self.config,
            patrol_run=run,
            campaign_id="PLAN-1",
            words_json=[{"word": "已拦截词", "match": "exact"}],
            status="open",
        )
        # Next-day (09-22..09-24) reports: "漏网之词" still spends on 09-22; "已拦截词" has 0 spend for 3 clean days.
        self._add_promo_row("2026-09-22", plan_id="PLAN-1", search_term="漏网之词", spend_cents=500, orders=0)
        self._add_promo_row("2026-09-23", plan_id="PLAN-1", search_term="其他正常词", spend_cents=800, orders=1)
        self._add_promo_row("2026-09-24", plan_id="PLAN-1", search_term="其他正常词", spend_cents=900, orders=1)

        ver = jzt_negatives.verify_negative_tickets(self.config, as_of=date(2026, 9, 24), clean_days_required=3)
        self.assertEqual(ver["failedTicketIds"], [t_fail.id])
        self.assertEqual(ver["verifiedTicketIds"], [t_pass.id])
        t_fail.refresh_from_db()
        t_pass.refresh_from_db()
        self.assertEqual(t_fail.status, "verify_failed")
        self.assertEqual(t_pass.status, "done")
        self.assertIsNotNone(t_pass.verified_at)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_hmac_jzt_endpoints(self) -> None:
        patrol_body = body_bytes({"shopName": self.shop, "asOf": "2026-09-25"})
        p_resp = self.client.post(
            "/api/netshop/jzt/patrol",
            data=patrol_body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers("/api/netshop/jzt/patrol", method="POST", body=patrol_body, request_id="jzt-patrol-1"),
        )
        self.assertEqual(p_resp.status_code, 200, p_resp.content)
        self.assertEqual(p_resp.json()["runCount"], 1)

        # Blocked live write returns 409 via /api/netshop/jzt/confirm
        confirm_body = body_bytes({"action": "apply_negatives", "shopName": self.shop, "ticketIds": []})
        c_resp = self.client.post(
            "/api/netshop/jzt/confirm",
            data=confirm_body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers("/api/netshop/jzt/confirm", method="POST", body=confirm_body, request_id="jzt-conf-1"),
        )
        self.assertEqual(c_resp.status_code, 409, c_resp.content)
        self.assertEqual(c_resp.json()["code"], "jzt_live_write_blocked")

        status_url = f"/api/netshop/jzt/status?{urlencode({'shopName': self.shop})}"
        status_resp = self.client.get(
            status_url,
            headers=signed_headers(status_url, method="GET", request_id="jzt-stat-1"),
        )
        self.assertEqual(status_resp.status_code, 200, status_resp.content)
        self.assertTrue(status_resp.has_header("X-Netshop-Data-Revision"))
        self.assertEqual(status_resp.json()["count"], 1)

    def test_migration_0006_reader_grants_contract(self) -> None:
        granted_tables = [table for table, _cols in MIGRATION_0006.GRANTS]
        self.assertEqual(
            granted_tables,
            [
                "netshop_exclusions",
                "netshop_jzt_autopilot_configs",
                "netshop_jzt_patrol_runs",
                "netshop_jzt_negative_tickets",
            ],
        )
        self.assertEqual(MIGRATION_0006.ROLE, "teruisi_netshop_reader")

        # Verify SQLite no-op safety and PostgreSQL grant execution SQL
        fake_schema_editor = MagicMock()
        fake_pg_conn = fake_schema_editor.connection
        fake_pg_conn.vendor = "postgresql"
        fake_cursor = MagicMock()
        fake_cursor.fetchone.return_value = (1,)
        fake_pg_conn.cursor.return_value.__enter__.return_value = fake_cursor
        MIGRATION_0006.grant_reader(None, fake_schema_editor)
        # 1 role lookup + 4 GRANT SELECT statements
        self.assertEqual(fake_cursor.execute.call_count, 5)

    def test_shadow_to_live_negative_handoff_and_match_dedup(self) -> None:
        # 1) normalize_negative_items dedupes by (word, match), preserving exact + phrase of same word
        normalized = jzt_negatives.normalize_negative_items(
            [
                {
                    "campaign_id": "PLAN-1",
                    "words": [
                        {"word": "测试词", "match": "exact"},
                        {"word": "测试词", "match": "phrase"},
                        {"word": "测试词", "match": "exact"},
                    ],
                }
            ]
        )
        self.assertEqual(
            [(w["word"], w["match"]) for w in normalized[0]["words"]],
            [("测试词", "exact"), ("测试词", "phrase")],
        )

        # 2) Prior shadow ticket must NOT block live draft creation when dry_run=False
        shadow_res = jzt_negatives.create_negative_tickets(
            self.config,
            [{"campaign_id": "PLAN-1", "words": [{"word": "家用塑料杯", "match": "exact"}]}],
            as_of=date(2026, 9, 25),
            force_shadow=True,
        )
        self.assertEqual(len(shadow_res["tickets"]), 1)
        self.assertEqual(shadow_res["tickets"][0].status, "shadow")

        live_res = jzt_negatives.create_negative_tickets(
            self.config,
            [{"campaign_id": "PLAN-1", "words": [{"word": "家用塑料杯", "match": "exact"}]}],
            as_of=date(2026, 9, 25),
            force_shadow=False,
        )
        self.assertEqual(len(live_res["tickets"]), 1)
        self.assertEqual(live_res["tickets"][0].status, "draft")

        # 3) confirm_jzt_action with empty ticketIds + items creates & opens ticket ONLY after 7 distinct ready shadow days + real OAuth dispatcher
        self.config.dry_run = False
        self.config.shadow_started_at = timezone.now() - timedelta(days=8)
        self.config.save(update_fields=["dry_run", "shadow_started_at"])
        for offset in range(7):
            JztPatrolRun.objects.create(
                config=self.config,
                patrol_date=(date(2026, 9, 18) + timedelta(days=offset)).isoformat(),
                dry_run=True,
                status="shadow_logged",
                mature_roi_payload={"readiness": {"ok": True}},
            )
        with patch.dict(
            "os.environ",
            {
                "TERUISI_JZT_APP_KEY": "k",
                "TERUISI_JZT_APP_SECRET": "s",
                "TERUISI_JZT_ACCESS_TOKEN": "t",
            },
        ):
            confirmed = jzt_autopilot.confirm_jzt_action(
                {
                    "action": "apply_negatives",
                    "shopName": self.shop,
                    "ticketIds": [],
                    "items": [{"campaign_id": "PLAN-2", "words": [{"word": "纯属无效词", "match": "exact"}]}],
                    "draftId": "draft-live-handoff-1",
                },
                self.admin.email,
                oauth_dispatcher=lambda **_kw: {"ok": True, "requestId": "ext-2"},
            )
        self.assertEqual(len(confirmed["ticketIds"]), 1)
        self.assertTrue(confirmed["externalDispatched"])
        opened = JztNegativeTicket.objects.get(id=confirmed["ticketIds"][0])
        self.assertEqual(opened.status, "open")
        self.assertEqual(opened.draft_id, "draft-live-handoff-1")

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_scoped_principal_rejected_and_weekly_archive_mounted(self) -> None:
        scoped = {"platforms": ["京东"], "warehouses": [], "channels": []}
        for idx, (path, body_obj) in enumerate(
            [
                ("/api/netshop/exclusions/propose", {"platform": "京东", "shopName": self.shop, "businessDate": "2026-09-01", "codeType": "sku", "code": "S1", "salesDeductCents": 100, "jackyunFlag": "刷单"}),
                ("/api/netshop/exclusions/confirm", {"platform": "京东", "shopName": self.shop, "businessDate": "2026-09-01", "codeType": "sku", "code": "S1", "salesDeductCents": 100, "triggerSource": "jackyun_flag"}),
                ("/api/netshop/exclusions/scan", {"days": 3}),
                ("/api/netshop/jzt/config", {"shopName": f"京东-{self.shop}", "enabled": True, "dryRun": True}),
                ("/api/netshop/jzt/confirm", {"action": "verify_negatives", "shopName": self.shop}),
                ("/api/netshop/jzt/patrol", {"shopName": self.shop}),
                ("/api/netshop/weekly-report/archive", {"dryRun": True}),
            ],
            1,
        ):
            raw = body_bytes(body_obj)
            resp = self.client.post(
                path,
                data=raw,
                content_type="application/json; charset=utf-8",
                headers=signed_headers(path, method="POST", role="operator", scope=scoped, body=raw, request_id=f"scoped-{idx}"),
            )
            self.assertEqual(resp.status_code, 403, f"{path}: {resp.content}")

        # Unscoped weekly-report/archive dry-run succeeds cleanly through HMAC + replay fence
        for d in range(14, 21):
            self._add_promo_row(f"2026-09-{d:02d}")
        NetshopRow.objects.create(
            source_row_key=f"wr-sku|{self.shop}|2026-09-14",
            source_row_hash="f" * 64,
            first_import_batch_id="b-wr",
            last_import_batch_id="b-wr",
            source_row_number=1,
            source="jd_sku_daily",
            dataset="sku_daily",
            platform="京东",
            shop_name=self.shop,
            business_date="2026-09-14",
            sku_id="SKU-1",
            spu_id="SPU-1",
            transaction_amount_cents=50_000,
            transaction_quantity=2,
            visitors=100,
            transaction_customers=2,
            created_at="2026-09-14",
            updated_at="2026-09-14",
        )
        _bump_netshop_revision("wr-sku")
        NetshopImportBatch.objects.create(
            id="b-wr",
            source="jd_sku_daily",
            dataset="sku_daily",
            platform="京东",
            shop_name=self.shop,
            file_name="wr.xlsx",
            file_size_bytes=10,
            file_hash="1" * 64,
            raw_file_hash="2" * 64,
            content_hash="3" * 64,
            scope_key="4" * 64,
            status="completed",
            row_count=1,
            date_min="2026-09-14",
            date_max="2026-09-20",
            created_at="2026-09-20",
            completed_at="2026-09-20",
        )
        _bump_netshop_revision("wr-batch")

        archive_body = body_bytes({"shop": self.shop, "end": "2026-09-20", "dryRun": True})
        archive_resp = self.client.post(
            "/api/netshop/weekly-report/archive",
            data=archive_body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers("/api/netshop/weekly-report/archive", method="POST", body=archive_body, request_id="wr-arch-1"),
        )
        self.assertEqual(archive_resp.status_code, 200, archive_resp.content)
        self.assertEqual(archive_resp.json()["status"], "dry_run_ok")
        self.assertGreater(archive_resp.json()["sizeBytes"], 0)

    def test_patrol_without_dispatcher_persists_fuse_once_config_leaves_trial_mode(self) -> None:
        self.config.dry_run = False
        self.config.save(update_fields=["dry_run"])

        explicit_trial = jzt_autopilot.run_daily_patrol(
            shop_name=self.shop, as_of=date(2026, 9, 25), dry_run=True,
            intraday_spend_cents=160_000, day_budget_cents=100_000,
        )
        self.assertTrue(explicit_trial["runs"][0]["fuse"]["wouldFuse"])
        self.config.refresh_from_db()
        self.assertFalse(self.config.fused)

        patrol = jzt_autopilot.run_daily_patrol(
            shop_name=self.shop, as_of=date(2026, 9, 25),
            intraday_spend_cents=160_000, day_budget_cents=100_000,
        )
        self.assertTrue(patrol["runs"][0]["fuse"]["fused"])
        self.config.refresh_from_db()
        self.assertTrue(self.config.fused)

    def test_matured_roi_window_t28_to_t15_trips_fuse_and_blocks_scale_up_confirm(self) -> None:
        # as_of = 2026-09-25 -> matured_cutoff = 2026-09-10 (T-15), 14d window = [2026-08-28, 2026-09-10]!
        as_of = date(2026, 9, 25)
        for offset in range(14):
            m_day = (date(2026, 8, 28) + timedelta(days=offset)).isoformat()
            # Spend 2000, return 1000 -> matured ROI = 0.50 < threshold 1.50!
            self._add_promo_row(m_day, spend_cents=2_000, amount_cents=1_000, clicks=15, orders=1)
        # Also seed yesterday (2026-09-24) promo & search_words so data_readiness.ok == True
        self._add_promo_row("2026-09-24", spend_cents=1_000, amount_cents=5_000, clicks=10, orders=2)
        self._add_search_word("2026-09-24", "商用开水器", orders=2, amount_cents=50_000)

        patrol = jzt_autopilot.run_daily_patrol(shop_name=self.shop, as_of=as_of)
        run_info = patrol["runs"][0]
        self.assertEqual(run_info["matureRoi"]["window"], ["2026-08-28", "2026-09-10"])
        self.assertTrue(run_info["matureRoi"]["roiKnown"])
        self.assertAlmostEqual(run_info["matureRoi"]["maturedRoi"], 0.5, places=3)
        # The config is still in trial mode: the patrol reports the fuse without persisting it.
        self.assertFalse(run_info["fuse"]["fused"])
        self.assertTrue(run_info["fuse"]["wouldFuse"])
        self.assertEqual(run_info["fuse"]["fuseKind"], "roi")
        self.config.refresh_from_db()
        self.assertFalse(self.config.fused)

        jzt_autopilot.evaluate_fuse(self.config, as_of=as_of, roi_value=0.5, roi_known=True)
        self.config.refresh_from_db()
        self.assertTrue(self.config.fused)

        # Write-side confirm_jzt_action MUST reject scale-up / bid-up / budget-up actions while fused!
        with self.assertRaises(NetshopApiError) as ctx1:
            jzt_autopilot.confirm_jzt_action(
                {"action": "bid_up", "shopName": self.shop},
                self.admin.email,
            )
        self.assertEqual(ctx1.exception.status, 409)
        self.assertEqual(ctx1.exception.code, "jzt_fused_scale_up_blocked")

        with self.assertRaises(NetshopApiError) as ctx2:
            jzt_autopilot.confirm_jzt_action(
                {
                    "action": "manual_export_confirm",
                    "shopName": self.shop,
                    "proposals": [{"actionType": "budget_up", "campaignId": "PLAN-1"}],
                },
                self.admin.email,
            )
        self.assertEqual(ctx2.exception.status, 409)
        self.assertEqual(ctx2.exception.code, "jzt_fused_scale_up_blocked")

    @override_settings(DJANGO_PROCESS_ROLE="netshop_writer")
    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_split_role_netshop_writer_uses_http_for_cs_and_erp_cost_without_cross_table_sql(self) -> None:
        as_of = date(2026, 9, 25)
        self._add_search_word("2026-09-24", "商用开水器", orders=3, amount_cents=120_000)
        self._add_promo_row("2026-09-24", search_term="家用塑料杯", spend_cents=1500, amount_cents=0, clicks=20, orders=0)
        NetshopRow.objects.create(
            source_row_key="split-master-sku-1",
            source_row_hash="9" * 64,
            first_import_batch_id="b-master-split",
            last_import_batch_id="b-master-split",
            source_row_number=1,
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name=self.shop,
            snapshot_date="2026-09-20",
            sku_id="SKU-SPLIT-ECON",
            product_code="ERP-SPLIT-100",
            price_cents=30_000,
            raw_json={"SKU商家编码": "ERP-SPLIT-100"},
            created_at="2026-09-20",
            updated_at="2026-09-20",
        )
        _bump_netshop_revision("split-master-sku-1")

        http_urls: list[str] = []

        class FakeHttpResp:
            def __init__(self, body_obj: dict):
                self._raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=8):
            http_urls.append(req.full_url)
            if ":8091/api/erp-reference/cost-history/lookup" in req.full_url:
                return FakeHttpResp({"costs": {"ERP-SPLIT-100": 15_000}})
            if ":8071/api/customer-service/insights" in req.full_url:
                return FakeHttpResp({"topUnconvertedTopics": [{"topic": "三相电安装", "count": 4}]})
            if ":8071/api/customer-service/conversations" in req.full_url:
                return FakeHttpResp(
                    {
                        "items": [
                            {
                                "productName": "380V商用电炸炉",
                                "consultationType": "售前参数咨询",
                                "messages": [{"sender": "customer", "text": "电炸炉功率多少"}],
                            }
                        ]
                    }
                )
            return FakeHttpResp({})

        forbidden_sql_hits: list[str] = []

        def guard_cross_domain_sql(execute, sql, params, many, context):
            lowered = sql.lower()
            if "customer_service_conversations" in lowered or "erp_product_cost_history" in lowered:
                forbidden_sql_hits.append(sql)
            return execute(sql, params, many, context)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), connection.execute_wrapper(guard_cross_domain_sql):
            econ_map = jzt_economics.sku_economics(self.shop, ["SKU-SPLIT-ECON"], as_of=as_of)
            patrol = jzt_autopilot.run_daily_patrol(
                shop_name=self.shop,
                as_of=as_of,
                candidate_negatives=[
                    {
                        "campaign_id": "PLAN-1",
                        "words": [
                            {"word": "电炸炉", "match": "exact"},
                            {"word": "家用塑料杯", "match": "exact"},
                        ],
                    }
                ],
            )
            # 巡检不再按目标毛利显示固定保本线。
            self.assertEqual(patrol["runs"][0]["matureRoi"]["breakeven"],
                             {"state": "moved", "note": "保本线见每周推广建议"})
            ticket_id = patrol["runs"][0]["ticketIds"][0]
            confirm_res = jzt_autopilot.confirm_jzt_action(
                {"action": "manual_export_confirm", "shopName": self.shop, "ticketIds": [ticket_id]},
                self.admin.email,
            )

        self.assertEqual(forbidden_sql_hits, [])
        self.assertEqual(econ_map["SKU-SPLIT-ECON"].economics_source, "erp_cost_history")
        self.assertEqual(econ_map["SKU-SPLIT-ECON"].cost_cents, 15_000)
        self.assertTrue(any(":8091/" in u for u in http_urls), http_urls)
        self.assertTrue(any(":8071/" in u for u in http_urls), http_urls)
        # CS topic "电炸炉" was protected via 8071 HTTP, leaving only "家用塑料杯"
        self.assertEqual([w["word"] for w in JztNegativeTicket.objects.get(id=ticket_id).words_json], ["家用塑料杯"])
        self.assertTrue(confirm_res["ok"])

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_jzt_negatives_cs_http_uses_shopName_snapshots_and_logs_warning_on_failure(self) -> None:
        seen_requests: list[tuple[str, str, bytes | None]] = []

        class FakeResp:
            def __init__(self, body_obj: dict):
                self._raw = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=6):
            seen_requests.append((req.get_method(), req.full_url, req.data))
            if "/api/customer-service/insights" in req.full_url:
                return FakeResp({"unconvertedTopProblems": []})
            if "/api/customer-service/conversations?" in req.full_url:
                return FakeResp(
                    {
                        "items": [
                            {
                                "id": 42,
                                "productName": "商用净水机",
                                "consultationType": "安装咨询",
                                "messages": [],
                                "messageTotalCount": 2,
                            }
                        ]
                    }
                )
            if "/api/customer-service/conversations/snapshots" in req.full_url:
                return FakeResp(
                    {
                        "items": [
                            {
                                "id": 42,
                                "messages": [
                                    {"sender": "customer", "content": "请问需要预留四分进水口吗"},
                                    {"sender": "agent", "content": "是的亲"},
                                ],
                            }
                        ]
                    }
                )
            return FakeResp({})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            cs_terms, cs_texts, reached = jzt_negatives._fetch_cs_texts_via_http(
                self.shop, "2026-09-01", "2026-09-25"
            )

        self.assertTrue(reached)
        conv_calls = [url for method, url, _data in seen_requests if "/api/customer-service/conversations?" in url]
        self.assertEqual(len(conv_calls), 1)
        self.assertIn("shopName=", conv_calls[0])
        self.assertNotIn("shop=", conv_calls[0])
        self.assertIn("includeOptions=false", conv_calls[0])
        snap_calls = [(method, url, data) for method, url, data in seen_requests if "/api/customer-service/conversations/snapshots" in url]
        self.assertEqual(len(snap_calls), 1)
        self.assertEqual(snap_calls[0][0], "POST")
        self.assertEqual(json.loads(snap_calls[0][2].decode("utf-8")), {"ids": [42]})
        self.assertIn("商用净水机", cs_terms)
        self.assertTrue(any("四分进水口" in t for t in cs_texts), cs_texts)

        # HTTP / network failure MUST log a warning instead of silent pass!
        with (
            patch("urllib.request.urlopen", side_effect=OSError("connection refused")),
            self.assertLogs("netshop.jzt_negatives", level="WARNING") as cm,
        ):
            _t, _tx, reached_fail = jzt_negatives._fetch_cs_texts_via_http(
                self.shop, "2026-09-01", "2026-09-25"
            )
        self.assertFalse(reached_fail)
        self.assertTrue(any("conversations" in msg for msg in cm.output), cm.output)
        self.assertTrue(any("insights" in msg for msg in cm.output), cm.output)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_jzt_config_endpoint_shop_prefix_normalization_and_patrol_auto_bootstrap(self) -> None:
        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="jzt-cfg-test",
            migration_verify_run_id="jzt-cfg-test",
            activated_at=timezone.now(),
        )
        JztAutopilotConfig.objects.all().delete()

        # 1) POST /api/netshop/jzt/config normalizes "京东-志高商用设备旗舰店" -> "志高商用设备旗舰店"
        cfg_body = body_bytes(
            {
                "shopName": "京东-志高商用设备旗舰店",
                "enabled": True,
                "dryRun": True,
                "roiFuseThreshold": 1.6,
            }
        )
        cfg_resp = self.client.post(
            "/api/netshop/jzt/config",
            data=cfg_body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers("/api/netshop/jzt/config", method="POST", body=cfg_body, request_id="jzt-cfg-1"),
        )
        self.assertEqual(cfg_resp.status_code, 200, cfg_resp.content)
        cfg_item = cfg_resp.json()["items"][0]
        self.assertEqual(cfg_item["shopName"], "志高商用设备旗舰店")
        self.assertEqual(cfg_item["accountId"], "701455")
        self.assertTrue(cfg_item["enabled"])
        self.assertTrue(cfg_item["dryRun"])

        # 2) Not-applicable store (志高商用厨电旗舰店) is rejected with 422
        na_body = body_bytes({"shopName": "京东-志高商用厨电旗舰店", "enabled": True})
        na_resp = self.client.post(
            "/api/netshop/jzt/config",
            data=na_body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers("/api/netshop/jzt/config", method="POST", body=na_body, request_id="jzt-cfg-na"),
        )
        self.assertEqual(na_resp.status_code, 422, na_resp.content)
        self.assertEqual(na_resp.json()["code"], "not_applicable")

        # 3) Empty config table auto-bootstraps active JD promotion stores on first run_daily_patrol()
        JztAutopilotConfig.objects.all().delete()
        boot_patrol = jzt_autopilot.run_daily_patrol(as_of=date(2026, 9, 25))
        self.assertGreaterEqual(boot_patrol["runCount"], 2)
        boot_shops = {r["shopName"] for r in boot_patrol["runs"]}
        self.assertIn("志高商用设备旗舰店", boot_shops)
        self.assertIn("志高切肉机旗舰店", boot_shops)
        for r in boot_patrol["runs"]:
            self.assertEqual(r["status"], "shadow_logged")
            self.assertTrue(r["dryRun"])

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_jzt_config_risk_controls_forbidden_for_operator_and_allowed_for_admin(self) -> None:
        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="jzt-cfg-rbac-test",
            migration_verify_run_id="jzt-cfg-rbac-test",
            activated_at=timezone.now(),
        )
        self.config.enabled = False
        self.config.dry_run = True
        self.config.save(update_fields=["enabled", "dry_run"])

        # Operator MUST get 403 for any risk-control modification!
        forbidden_payloads = [
            {"shopName": self.shop, "roiFuseThreshold": 0.1},
            {"shopName": self.shop, "roiFuseWindowDays": 30},
            {"shopName": self.shop, "maxTotalDayBudgetCents": 9_999_999},
            {"shopName": self.shop, "dryRun": False},
            {"shopName": self.shop, "enabled": True},
            {"shopName": self.shop, "targetMarginBps": 500},
        ]
        for idx, body_obj in enumerate(forbidden_payloads, 1):
            raw = body_bytes(body_obj)
            resp = self.client.post(
                "/api/netshop/jzt/config",
                data=raw,
                content_type="application/json; charset=utf-8",
                headers=signed_headers(
                    "/api/netshop/jzt/config",
                    method="POST",
                    role="operator",
                    scope=None,
                    body=raw,
                    request_id=f"jzt-op-forbid-{idx}",
                ),
            )
            self.assertEqual(resp.status_code, 403, f"payload={body_obj}: {resp.content}")
            self.assertEqual(resp.json()["code"], "access_denied")
            with self.assertRaises(NetshopApiError) as ctx:
                jzt_autopilot.upsert_jzt_config(body_obj, "op@example.test", role="operator", scope=None)
            self.assertEqual(ctx.exception.status, 403)

        # Operator can safely keep/re-enable dryRun=True without flipping enabled!
        safe_raw = body_bytes({"shopName": self.shop, "dryRun": True})
        safe_resp = self.client.post(
            "/api/netshop/jzt/config",
            data=safe_raw,
            content_type="application/json; charset=utf-8",
            headers=signed_headers(
                "/api/netshop/jzt/config",
                method="POST",
                role="operator",
                scope=None,
                body=safe_raw,
                request_id="jzt-op-safe-dryrun",
            ),
        )
        self.assertEqual(safe_resp.status_code, 200, safe_resp.content)
        self.config.refresh_from_db()
        self.assertFalse(self.config.enabled)
        self.assertTrue(self.config.dry_run)

        # Unscoped admin CAN update risk controls cleanly
        admin_raw = body_bytes(
            {
                "shopName": self.shop,
                "enabled": True,
                "roiFuseThreshold": 1.8,
                "maxTotalDayBudgetCents": 150_000,
                "targetMarginBps": 2800,
            }
        )
        admin_resp = self.client.post(
            "/api/netshop/jzt/config",
            data=admin_raw,
            content_type="application/json; charset=utf-8",
            headers=signed_headers(
                "/api/netshop/jzt/config",
                method="POST",
                role="admin",
                scope=None,
                body=admin_raw,
                request_id="jzt-admin-ok",
            ),
        )
        self.assertEqual(admin_resp.status_code, 200, admin_resp.content)
        self.config.refresh_from_db()
        self.assertTrue(self.config.enabled)
        self.assertEqual(self.config.roi_fuse_threshold, Decimal("1.80"))
        self.assertEqual(self.config.max_total_day_budget_cents, 150_000)
        self.assertEqual(self.config.target_margin_bps, 2800)


class NetshopExclusionIsolationAndScanTests(TestCase):
    def setUp(self) -> None:
        NetshopWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="netshop-excl-iso-test",
            migration_verify_run_id="netshop-excl-iso-test",
            activated_at=timezone.now(),
        )
        _bump_netshop_revision(f"setup:{self.id()}")
        self.shop = "志高商用设备旗舰店"
        self.principal = Principal("admin@example.test", "Admin", "admin", None)
        AppUser.objects.create(
            email=self.principal.email,
            display_name="Admin",
            role_id="admin",
            status="active",
            scope=None,
            version=1,
            created_at=timezone.now(),
            updated_at=timezone.now(),
        )

    def tearDown(self) -> None:
        _bump_netshop_revision(f"teardown:{self.id()}")

    def test_excl_before_import_never_pollutes_coverage_and_subsequent_reimport_preserves_excl(self) -> None:
        from netshop import query as nq
        from netshop import store_overview as so

        day = "2026-09-05"
        # 1) Apply EXCL| BEFORE any real daily batch is imported for 2026-09-05!
        res_excl = exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": self.shop,
                "businessDate": day,
                "codeType": "sku",
                "code": "SKU-UNMAPPED-905",
                "salesDeductCents": 10_000,
                "qtyDeduct": 1,
                "uvDeduct": 20,
                "buyersDeduct": 2,
                "adSpendDeductCents": 3_000,
                "triggerSource": "brush_warehouse",
                "warehouse": "刷刷仓",
                "draftId": "draft-pre-import-1",
            },
            actor_email=self.principal.email,
        )
        self.assertEqual(res_excl["status"], "applied")

        # Unmapped EXCL| row must keep product_code == "" (NEVER "异常剔除"!)
        excl_sku_row = NetshopRow.objects.get(source_row_key__startswith="EXCL|", dataset="sku_daily", business_date=day)
        self.assertEqual(excl_sku_row.product_code, "")

        # Coverage checks MUST NOT treat an EXCL|-only day as imported!
        ov_pre = nq.overview(shop=self.shop, platforms=["京东"])
        self.assertEqual(ov_pre["datasets"], {})

        perf_pre = nq.product_performance(
            platforms=["京东"],
            outlets=[{"platform": "京东", "shopName": self.shop}],
            dimension="sku",
            requested_period=nq.period(day, day),
            query="",
            page=1,
            page_size=20,
            view="summary",
            expected_snapshot_token=None,
        )
        self.assertEqual(perf_pre["summaryFieldAvailability"]["transactionAmountCents"]["complete"], False)
        self.assertEqual(perf_pre["summaryFieldAvailability"]["transactionAmountCents"]["reasonCode"], "incomplete_coverage")

        so_spec = so.validate(
            QueryDict(urlencode({"platform": "京东", "outlet": f"京东\x1f{self.shop}", "startDate": day, "endDate": day}))
        )
        so_pre = so.read(self.principal, so_spec)
        self.assertIsNone(so_pre["summary"]["payment"]["value"])
        self.assertIsNone(so_pre["summary"]["conversion"]["value"])

        # 2) Now import the REAL daily report for 2026-09-05 (50,000 sales, 10,000 spend)
        sku_payload = prepared_payload(
            netshop_row(
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name=self.shop,
                business_date=day,
                sku_id="SKU-UNMAPPED-905",
                spu_id="SPU-905",
                product_code="ERP-905",
                product_name="商用双缸炸炉",
                metrics={
                    "pageViews": 200,
                    "visitors": 100,
                    "transactionAmountCents": 50_000,
                    "transactionQuantity": 5,
                    "transactionCustomers": 5,
                    "addCartCustomers": 10,
                    "refundAmountCents": 0,
                },
            ),
            raw_seed="real-sku-905-v1",
        )
        promo_payload = prepared_payload(
            netshop_row(
                source="jd_promotion",
                dataset="ad",
                platform="京东",
                shop_name=self.shop,
                business_date=day,
                sku_id="SKU-UNMAPPED-905",
                spu_id="SPU-905",
                product_code="ERP-905",
                product_name="商用双缸炸炉",
                metrics={
                    "spendCents": 10_000,
                    "netTransactionAmountCents": 40_000,
                    "grossTransactionAmountCents": 40_000,
                    "impressions": 1000,
                    "clicks": 50,
                    "netOrders": 4,
                },
                raw={"计划ID": "PLAN-905", "搜索词": "商用炸炉"},
            ),
            raw_seed="real-promo-905-v1",
        )
        imp_sku_1 = import_netshop_payload(sku_payload, self.principal.email)
        imp_promo_1 = import_netshop_payload(promo_payload, self.principal.email)
        self.assertEqual(imp_sku_1["status"], "imported")
        self.assertEqual(imp_promo_1["status"], "imported")

        # Duplicate re-import must recognize exact duplicate without being confused by EXCL| row count!
        dup_sku = import_netshop_payload(sku_payload, self.principal.email)
        self.assertEqual(dup_sku["status"], "duplicate")

        # 3) Rolling 7-day refresh with updated amount (60,000 sales, 12,000 spend) MUST NOT delete EXCL| rows!
        sku_refresh = prepared_payload(
            netshop_row(
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name=self.shop,
                business_date=day,
                sku_id="SKU-UNMAPPED-905",
                spu_id="SPU-905",
                product_code="ERP-905",
                product_name="商用双缸炸炉",
                metrics={
                    "pageViews": 220,
                    "visitors": 100,
                    "transactionAmountCents": 60_000,
                    "transactionQuantity": 6,
                    "transactionCustomers": 5,
                    "addCartCustomers": 10,
                    "refundAmountCents": 0,
                },
            ),
            raw_seed="real-sku-905-v2-refresh",
        )
        promo_refresh = prepared_payload(
            netshop_row(
                source="jd_promotion",
                dataset="ad",
                platform="京东",
                shop_name=self.shop,
                business_date=day,
                sku_id="SKU-UNMAPPED-905",
                spu_id="SPU-905",
                product_code="ERP-905",
                product_name="商用双缸炸炉",
                metrics={
                    "spendCents": 12_000,
                    "netTransactionAmountCents": 45_000,
                    "grossTransactionAmountCents": 45_000,
                    "impressions": 1200,
                    "clicks": 60,
                    "netOrders": 5,
                },
                raw={"计划ID": "PLAN-905", "搜索词": "商用炸炉"},
            ),
            raw_seed="real-promo-905-v2-refresh",
        )
        self.assertEqual(import_netshop_payload(sku_refresh, self.principal.email)["status"], "imported")
        self.assertEqual(import_netshop_payload(promo_refresh, self.principal.email)["status"], "imported")

        # EXCL| rows survived both normal import and 7-day refresh, and net totals are 60,000-10,000=50,000 & 12,000-3,000=9,000!
        self.assertEqual(
            NetshopRow.objects.filter(source_row_key__startswith="EXCL|", business_date=day).count(),
            2,
        )
        perf_post = nq.product_performance(
            platforms=["京东"],
            outlets=[{"platform": "京东", "shopName": self.shop}],
            dimension="sku",
            requested_period=nq.period(day, day),
            query="",
            page=1,
            page_size=20,
            view="summary",
            expected_snapshot_token=None,
        )
        self.assertTrue(perf_post["summaryFieldAvailability"]["transactionAmountCents"]["complete"])
        self.assertEqual(perf_post["summary"]["transactionAmountCents"], 50_000)

        so_post = so.read(self.principal, so_spec)
        self.assertEqual(so_post["summary"]["payment"]["value"], 50_000)
        self.assertEqual(so_post["summary"]["spend"]["value"], 9_000)
        # Conversion rate = (5-2)/(100-20) = 3/80 = 0.0375
        self.assertAlmostEqual(so_post["summary"]["conversion"]["value"], 3 / 80, places=6)

        # Also verify store_overview guards against negative/negative > 100% fake conversion when EXCL| exceeds real UV & buyers!
        exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": self.shop,
                "businessDate": day,
                "codeType": "sku",
                "code": "SKU-UNMAPPED-905",
                "salesDeductCents": 60_000,
                "uvDeduct": 150,
                "buyersDeduct": 10,
                "triggerSource": "brush_warehouse",
                "warehouse": "刷刷仓",
                "draftId": "draft-over-deduct",
            },
            actor_email=self.principal.email,
        )
        so_neg = so.read(self.principal, so_spec)
        self.assertIsNone(so_neg["summary"]["conversion"]["value"])
        self.assertIn(
            so_neg["summary"]["conversion"]["reasonCode"],
            {"negative_denominator", "negative_baseline"},
        )

    def test_excl_never_hijacks_consumers_global_search_import_records_or_market_100pct_offset(self) -> None:
        from types import SimpleNamespace
        from market import query as mq
        from netshop import consumers
        from sales import import_record_query as irq

        day = "2026-09-06"
        multi_sku_payload = prepared_payload(
            netshop_row(
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name=self.shop,
                business_date=day,
                sku_id="SKU-BRUSH-100",
                spu_id="SPU-100",
                product_code="ERP-100",
                product_name="被100%冲销刷单品",
                metrics={"transactionAmountCents": 50_000, "transactionQuantity": 2, "visitors": 50, "transactionCustomers": 2},
            ),
            netshop_row(
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name=self.shop,
                business_date=day,
                sku_id="SKU-NORMAL-200",
                spu_id="SPU-200",
                product_code="ERP-200",
                product_name="正常在售商用制冰机",
                metrics={"transactionAmountCents": 80_000, "transactionQuantity": 4, "visitors": 120, "transactionCustomers": 4},
            ),
            raw_seed="multi-sku-906",
        )
        import_netshop_payload(multi_sku_payload, self.principal.email)

        # Apply 100% EXCL| offset on SKU-BRUSH-100 (50,000 - 50,000 = 0!)
        exclusions.apply_exclusion_confirmed(
            {
                "platform": "京东",
                "shopName": self.shop,
                "businessDate": day,
                "codeType": "sku",
                "code": "SKU-BRUSH-100",
                "salesDeductCents": 50_000,
                "qtyDeduct": 2,
                "triggerSource": "jackyun_flag",
                "draftId": "draft-100pct",
            },
            actor_email=self.principal.email,
        )

        # 1) Global search (consumers.row_search) MUST still find SKU-NORMAL-200 (excl-batch: did NOT replace head batch!)
        search_res = consumers.execute_consumer_query(
            self.principal,
            {"operation": "row_search", "query": "商用制冰机", "offset": 0, "limit": 20},
        )
        self.assertEqual(search_res["total"], 1)
        self.assertIn("SKU-NORMAL-200", search_res["items"][0]["id"])

        # 2) consumers.import_batch_search and sales.import_record_query MUST NOT expose synthetic excl-batch:
        batch_res = consumers.execute_consumer_query(
            self.principal,
            {"operation": "import_batch_search", "query": "", "offset": 0, "limit": 50},
        )
        self.assertTrue(all(not item["id"].startswith("excl-batch:") for item in batch_res["items"]))

        records_res = irq.list_records("netshop", QueryDict("records=1&page=1&pageSize=50"), ValueError)
        self.assertTrue(all(not str(r.get("id", "")).startswith("excl-batch:") for r in records_res["items"]))

        # 3) market.query._own_sales_metrics_detail: 100% offset SKU keeps 0 real GMV instead of falling back to 99,999 ranking estimate!
        fake_market_rows = [
            SimpleNamespace(
                id=1,
                ranking_dimension="SKU",
                sku_code="SKU-BRUSH-100",
                period_start=day,
                period_end=day,
                gmv_cents=99_999,
            ),
            SimpleNamespace(
                id=2,
                ranking_dimension="SKU",
                sku_code="SKU-NORMAL-200",
                period_start=day,
                period_end=day,
                gmv_cents=99_999,
            ),
        ]
        effective, _owned, real_ids = mq._own_sales_metrics_detail(fake_market_rows)
        self.assertIn(1, real_ids)
        self.assertEqual(effective[1], 0)
        self.assertEqual(effective[2], 80_000)

    @override_settings(DJANGO_PROCESS_ROLE="netshop_writer")
    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_scan_exclusion_candidates_endpoint_hmac_http_and_4char_draft(self) -> None:
        seen_urls: list[str] = []

        class FakeScanResp:
            def __init__(self, obj: dict):
                self._raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=15):
            seen_urls.append(req.full_url)
            if ":8001/api/ai/dataset-records" in req.full_url:
                return FakeScanResp(
                    {
                        "rows": [
                            {
                                "id": 1,
                                "order_no": "JY-BRUSH-1",
                                "online_order_no": "JY-BRUSH-1",
                                "platform": "京东",
                                "shop_name": "志高商用设备旗舰店",
                                "channel": "京东-志高商用设备旗舰店",
                                "warehouse": "刷刷仓",
                                "business_type": "销售出库",
                                "is_business_row": False,
                                "business_date": "2026-09-20",
                                "allocated_amount_cents": 29900,
                                "quantity": 1,
                                "online_spec_code": "10006601",
                                "product_code": "ERP-6601",
                            },
                            {
                                "id": 2,
                                "order_no": "JY-FLAG-2",
                                "online_order_no": "JY-FLAG-2",
                                "platform": "京东",
                                "shop_name": "志高商用设备旗舰店",
                                "channel": "京东-志高商用设备旗舰店",
                                "warehouse": "广东仓",
                                "business_type": "刷单",
                                "is_business_row": True,
                                "business_date": "2026-09-20",
                                "allocated_amount_cents": 19900,
                                "quantity": 1,
                                "online_spec_code": "10006602",
                                "product_code": "ERP-6602",
                            },
                            {
                                "id": 3,
                                "order_no": "JY-NORMAL-BIG",
                                "online_order_no": "JY-NORMAL-BIG",
                                "platform": "京东",
                                "shop_name": "志高商用设备旗舰店",
                                "channel": "京东-志高商用设备旗舰店",
                                "warehouse": "广东仓",
                                "business_type": "销售出库",
                                "is_business_row": True,
                                "business_date": "2026-09-20",
                                "allocated_amount_cents": 5800000,
                                "quantity": 10,
                                "online_spec_code": "10006603",
                                "product_code": "ERP-6603",
                            },
                        ],
                        "hasMore": False,
                        "nextCursor": None,
                    }
                )
            if ":8112/api/ai/action-drafts" in req.full_url:
                payload = json.loads(req.data.decode("utf-8"))
                code = "A7K2" if "10006601" in json.dumps(payload) else "B9M4"
                return FakeScanResp(
                    {
                        "item": {
                            "id": f"dr-{code}",
                            "confirmCode": code,
                            "status": "draft",
                        }
                    }
                )
            return FakeScanResp({})

        scan_body = body_bytes({"startDate": "2026-09-18", "endDate": "2026-09-20", "createActionDrafts": True})
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            resp = self.client.post(
                "/api/netshop/exclusions/scan",
                data=scan_body,
                content_type="application/json; charset=utf-8",
                headers=signed_headers("/api/netshop/exclusions/scan", method="POST", body=scan_body, request_id="excl-scan-1"),
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["scannedLineCount"], 3)
        # Only JY-BRUSH-1 (刷刷仓) & JY-FLAG-2 (特殊标记=刷单) become drafts; big normal order JY-NORMAL-BIG is untouched!
        # Both candidates share (platform, shop_name, business_date), so they are grouped into 1 scope draft containing 2 exclusions.
        self.assertEqual(data["candidateCount"], 2)
        self.assertEqual(data["draftCount"], 1)
        self.assertEqual(len(data["actionDrafts"]), 1)
        self.assertEqual(len(data["drafts"][0]["payload"]["exclusions"]), 2)
        codes = {c["code"] for c in data["candidates"]}
        self.assertEqual(codes, {"10006601", "10006602"})
        self.assertTrue(any(":8001/api/ai/dataset-records" in u for u in seen_urls))
        self.assertTrue(any(":8112/api/ai/action-drafts" in u for u in seen_urls))

    @override_settings(
        DJANGO_PROCESS_ROLE="netshop_writer",
        NETSHOP_WRITE_AUTHORITY_EPOCH="11111111-1111-4111-8111-111111111111",
        NETSHOP_WRITE_CUTOVER_ID="netshop-excl-iso-test",
    )
    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_scan_merges_same_day_same_sku_brush_warehouse_and_jackyun_flag_without_overwrite(self) -> None:
        minted_payloads: list[dict] = []

        class FakeScanResp:
            def __init__(self, obj: dict):
                self._raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self, _n=None):
                return self._raw

        def fake_urlopen(req, timeout=15):
            if ":8001/api/ai/dataset-records" in req.full_url:
                return FakeScanResp(
                    {
                        "rows": [
                            {
                                "id": 101,
                                "order_no": "JY-BOTH-BRUSH",
                                "online_order_no": "JY-BOTH-BRUSH",
                                "platform": "京东",
                                "shop_name": "志高商用设备旗舰店",
                                "channel": "京东-志高商用设备旗舰店",
                                "warehouse": "刷刷仓",
                                "business_type": "销售出库",
                                "is_business_row": False,
                                "business_date": "2026-09-21",
                                "allocated_amount_cents": 10_000,  # 100元
                                "quantity": 1,
                                "online_spec_code": "10008888",
                                "product_code": "ERP-8888",
                            },
                            {
                                "id": 102,
                                "order_no": "JY-BOTH-FLAG",
                                "online_order_no": "JY-BOTH-FLAG",
                                "platform": "京东",
                                "shop_name": "志高商用设备旗舰店",
                                "channel": "京东-志高商用设备旗舰店",
                                "warehouse": "广东仓",
                                "business_type": "刷单",
                                "is_business_row": True,
                                "business_date": "2026-09-21",
                                "allocated_amount_cents": 20_000,  # 200元
                                "quantity": 2,
                                "online_spec_code": "10008888",
                                "product_code": "ERP-8888",
                            },
                        ],
                        "hasMore": False,
                        "nextCursor": None,
                    }
                )
            if ":8112/api/ai/action-drafts" in req.full_url:
                body_obj = json.loads(req.data.decode("utf-8"))
                minted_payloads.append(body_obj)
                return FakeScanResp({"item": {"id": "dr-both", "confirmCode": "C8P3", "status": "draft"}})
            return FakeScanResp({})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = exclusions.scan_exclusion_candidates(
                {
                    "startDate": "2026-09-21",
                    "endDate": "2026-09-21",
                    "createActionDrafts": True,
                    "sourceChannel": "dingtalk",
                },
                self.principal,
            )

        # Must merge into ONE combined candidate deducting 300元 (30,000 cents) & qty 3!
        self.assertEqual(res["candidateCount"], 1)
        cand = res["candidates"][0]
        self.assertEqual(cand["code"], "10008888")
        self.assertEqual(cand["sales_deduct_cents"], 30_000)
        self.assertEqual(cand["qty_deduct"], 3)
        self.assertEqual(cand["trigger_source"], "jackyun_flag")
        self.assertEqual(cand["matchedTriggers"], ["brush_warehouse", "jackyun_flag"])
        self.assertEqual(set(cand["source_order_refs"]), {"JY-BOTH-BRUSH", "JY-BOTH-FLAG"})
        self.assertIn("brush_warehouse", cand["note"])
        self.assertIn("jackyun_flag", cand["note"])

        # Verify sourceChannel="dingtalk" was forwarded to /api/ai/action-drafts!
        self.assertEqual(len(minted_payloads), 1)
        self.assertEqual(minted_payloads[0]["sourceChannel"], "dingtalk")

        # Confirming the combined draft persists the full 300元 deduction without overwrite!
        applied = exclusions.apply_exclusion_confirmed(
            res["drafts"][0]["payload"],
            actor_email=self.principal.email,
        )
        self.assertEqual(len(applied["exclusionIds"]), 1)
        row = NetshopRow.objects.get(source_row_key__startswith="EXCL|", dataset="sku_daily", business_date="2026-09-21")
        self.assertEqual(row.transaction_amount_cents, -30_000)
        self.assertEqual(row.transaction_quantity, -3)

    def test_netshop_consumer_link_check_summary_and_jzt_maturity_skips_redundant_r_infinity(self) -> None:
        from netshop import consumers, jzt_maturity

        # Seed a master batch + active window batch + an EXCL| row
        b_master = NetshopImportBatch.objects.create(
            id="nb-lc-master",
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name=self.shop,
            file_name="m.xlsx",
            file_size_bytes=10,
            file_hash="a" * 64,
            raw_file_hash="b" * 64,
            content_hash="c" * 64,
            scope_key="lc-master",
            status="completed",
            snapshot_date="2026-09-21",
        )
        NetshopRow.objects.create(
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name=self.shop,
            source_row_key="pm-1",
            source_row_number=1,
            last_import_batch_id=b_master.id,
            sku_id="10009991",
            spu_id="SPU-9991",
            product_code="ERP-9991",
            snapshot_date="2026-09-21",
        )
        NetshopRow.objects.create(
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name=self.shop,
            source_row_key="EXCL|fake",
            source_row_number=2,
            last_import_batch_id="excl-batch:fake",
            sku_id="10009992",
            spu_id="SPU-9992",
            product_code="ERP-EXCL",
            snapshot_date="2026-09-21",
        )
        req = consumers.validate_consumer_request(
            {"operation": "link_check_summary", "startDate": "2026-09-20", "endDate": "2026-09-22"}
        )
        res = consumers.execute_consumer_query(self.principal, req)
        self.assertFalse(res["truncated"])
        self.assertEqual(len(res["mappedRows"]), 1)
        self.assertEqual(res["mappedRows"][0]["product_code"], "ERP-9991")
        self.assertTrue(all(r["product_code"] != "ERP-EXCL" for r in res["netshopRows"]))

        # When date_to <= matured_cutoff(as_of), window_maturity_summary MUST NOT call r_infinity at all!
        as_of = date(2026, 10, 15)
        cutoff = jzt_maturity.matured_cutoff(as_of)
        with patch.object(jzt_maturity, "r_infinity", side_effect=AssertionError("should not scan r_infinity")) as m_rinf:
            summary = jzt_maturity.window_maturity_summary(
                self.shop, cutoff - timedelta(days=13), cutoff, as_of=as_of
            )
        m_rinf.assert_not_called()
        self.assertIsNone(summary["rInfinity"])
