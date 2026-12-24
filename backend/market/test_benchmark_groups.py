from __future__ import annotations

import base64
from decimal import Decimal
import io
import json
from unittest.mock import MagicMock, patch
import zipfile

from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from market import benchmarks
from market.migrations import __name__ as _mig_pkg  # noqa: F401
from market.models import (
    MarketBenchmarkGroup,
    MarketBenchmarkMember,
    MarketDataRevision,
    MarketPriceSnapshot,
    MarketRankingEntry,
    MarketWriteAuthority,
)
from sales.tests.factories import TEST_SECRET, signed_headers
import importlib


AUTHORITY_EPOCH = "11111111-1111-4111-8111-111111111111"
CUTOVER_ID = "market-bench-test"
URL = "/api/market/benchmark-groups"

mig_0008 = importlib.import_module("market.migrations.0008_market_benchmark_groups")


@override_settings(
    MARKET_WRITE_AUTHORITY_EPOCH=AUTHORITY_EPOCH,
    MARKET_WRITE_CUTOVER_ID=CUTOVER_ID,
    DJANGO_PROCESS_ROLE="development",
)
class BenchmarkGroupsTests(TestCase):
    def setUp(self):
        MarketDataRevision.objects.get_or_create(
            domain="market",
            defaults={"revision": 1, "source_digest": "a" * 64},
        )
        MarketWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": AUTHORITY_EPOCH,
                "cutover_id": CUTOVER_ID,
                "migration_verify_run_id": "bench-verify",
                "activated_at": timezone.now(),
            },
        )

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_crud_and_role_permissions(self):
        create_body = json.dumps(
            {
                "name": "直饮机主力对标",
                "category": "商用净饮水设备",
                "scope": "pop",
                "rankingDimension": "SKU",
                "rankDropThreshold": 5,
                "priceChangePctThreshold": "8.00",
                "gmvChangePctThreshold": "20.00",
                "members": [
                    {"skuCode": "OWN-100", "role": "own", "note": "主力自有"},
                    {"skuCode": "COMP-200", "role": "competitor", "note": "头号竞品"},
                ],
            }
        ).encode("utf-8")

        # viewer cannot write
        viewer_resp = self.client.post(
            URL,
            data=create_body,
            content_type="application/json",
            headers=signed_headers(URL, method="POST", body=create_body, role="viewer", request_id="bg-viewer-deny"),
        )
        self.assertEqual(viewer_resp.status_code, 403)

        # operator can create
        op_resp = self.client.post(
            URL,
            data=create_body,
            content_type="application/json",
            headers=signed_headers(URL, method="POST", body=create_body, role="operator", request_id="bg-create-1"),
        )
        self.assertEqual(op_resp.status_code, 201, op_resp.content)
        group_id = op_resp.json()["item"]["id"]
        self.assertEqual(op_resp.json()["item"]["ownCount"], 1)
        self.assertEqual(op_resp.json()["item"]["competitorCount"], 1)

        # viewer can read list & detail
        list_resp = self.client.get(
            URL,
            headers=signed_headers(URL, method="GET", role="viewer", request_id="bg-list-1"),
        )
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()["total"], 1)

        # PATCH updates threshold and members (owner allowed; different operator forbidden with 403)
        patch_body = json.dumps(
            {
                "id": group_id,
                "sentinelEnabled": False,
                "rankDropThreshold": 12,
                "members": [
                    {"skuCode": "OWN-100", "role": "own", "note": "更新备注"},
                    {"skuCode": "COMP-201", "role": "competitor", "note": "新增竞品"},
                ],
            }
        ).encode("utf-8")
        other_op_patch = self.client.patch(
            URL,
            data=patch_body,
            content_type="application/json",
            headers=signed_headers(
                URL,
                method="PATCH",
                body=patch_body,
                role="operator",
                email="other-operator@example.test",
                request_id="bg-patch-other-deny",
            ),
        )
        self.assertEqual(other_op_patch.status_code, 403)
        patch_resp = self.client.patch(
            URL,
            data=patch_body,
            content_type="application/json",
            headers=signed_headers(URL, method="PATCH", body=patch_body, role="operator", request_id="bg-patch-1"),
        )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.content)
        self.assertFalse(patch_resp.json()["item"]["sentinelEnabled"])
        self.assertEqual(patch_resp.json()["item"]["rankDropThreshold"], 12)
        self.assertEqual(
            [m["skuCode"] for m in patch_resp.json()["item"]["members"]],
            ["OWN-100", "COMP-201"],
        )

        # DELETE removes group & cascades members (non-owner operator denied with 403; admin allowed)
        del_url = f"{URL}?groupId={group_id}"
        other_op_del = self.client.delete(
            del_url,
            headers=signed_headers(
                del_url,
                method="DELETE",
                role="operator",
                email="other-operator@example.test",
                request_id="bg-del-other-deny",
            ),
        )
        self.assertEqual(other_op_del.status_code, 403)
        del_resp = self.client.delete(
            del_url,
            headers=signed_headers(del_url, method="DELETE", role="admin", request_id="bg-del-1"),
        )
        self.assertEqual(del_resp.status_code, 200, del_resp.content)
        self.assertEqual(MarketBenchmarkGroup.objects.count(), 0)
        self.assertEqual(MarketBenchmarkMember.objects.count(), 0)

    def test_anomaly_sentinel_detects_price_rank_gmv_and_dark_horse(self):
        group = MarketBenchmarkGroup.objects.create(
            name="哨兵测试组",
            category="商用净饮水设备",
            scope="pop",
            ranking_dimension="SKU",
            price_band_filter="全部",
            sentinel_enabled=True,
            rank_drop_threshold=10,
            price_change_pct_threshold=Decimal("10.00"),
            gmv_change_pct_threshold=Decimal("25.00"),
        )
        MarketBenchmarkMember.objects.create(group=group, sku_code="OWN-1", role="own")
        MarketBenchmarkMember.objects.create(group=group, sku_code="COMP-1", role="competitor")

        # Previous period (2026-12-20)
        MarketRankingEntry.objects.create(
            natural_key="prev-own-1",
            source_row_number=1,
            period_start="2026-12-20",
            period_end="2026-12-20",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="OWN-1",
            product_name="自有主力机",
            rank=5,
            price_cents=200000,
            gmv_cents=1000000,
            last_import_batch_id="b-prev",
        )
        MarketRankingEntry.objects.create(
            natural_key="prev-comp-1",
            source_row_number=2,
            period_start="2026-12-20",
            period_end="2026-12-20",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="COMP-1",
            product_name="竞品A",
            rank=8,
            price_cents=200000,
            gmv_cents=800000,
            last_import_batch_id="b-prev",
        )

        # Current period (2026-12-21):
        # - OWN-1 rank dropped 5 -> 20 (delta -15 >= 10), GMV spiked 10000 -> 15000 (+50% >= 25%)
        # - COMP-1 price dropped 2000 -> 1500 (-25% >= 10%)
        # - DARK-9 new entrant at rank #4 (not in previous Top 50)
        MarketRankingEntry.objects.create(
            natural_key="curr-own-1",
            source_row_number=1,
            period_start="2026-12-21",
            period_end="2026-12-21",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="OWN-1",
            product_name="自有主力机",
            rank=20,
            price_cents=200000,
            gmv_cents=1500000,
            last_import_batch_id="b-curr",
        )
        MarketRankingEntry.objects.create(
            natural_key="curr-comp-1",
            source_row_number=2,
            period_start="2026-12-21",
            period_end="2026-12-21",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="COMP-1",
            product_name="竞品A",
            rank=9,
            price_cents=150000,
            gmv_cents=850000,
            last_import_batch_id="b-curr",
        )
        MarketRankingEntry.objects.create(
            natural_key="curr-dark-9",
            source_row_number=3,
            period_start="2026-12-21",
            period_end="2026-12-21",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="DARK-9",
            product_name="黑马新机",
            rank=4,
            price_cents=180000,
            gmv_cents=1900000,
            last_import_batch_id="b-curr",
        )

        # Also verify price snapshot override is honored
        MarketPriceSnapshot.objects.create(
            id="snap-comp-1",
            category="商用净饮水设备",
            scope="pop",
            sku_code="COMP-1",
            ranking_dimension="SKU",
            month="2026-12",
            confirmed_market_price_cents=150000,
            confirmation_status="confirmed",
        )

        # Multi-day/monthly board rows sharing the same period_end must NOT pollute single-day benchmark periods
        MarketRankingEntry.objects.create(
            natural_key="month-pollute-own-1",
            source_row_number=1,
            period_start="2026-12-01",
            period_end="2026-12-21",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="OWN-1",
            product_name="自有主力机",
            rank=1,
            price_cents=200000,
            gmv_cents=99_000_000,
            last_import_batch_id="b-month",
        )
        detail = benchmarks.get_benchmark_group(group.id)["item"]
        self.assertEqual(detail["latestPeriod"], {"start": "2026-12-21", "end": "2026-12-21"})
        self.assertEqual(detail["previousPeriod"], {"start": "2026-12-20", "end": "2026-12-20"})

        res = benchmarks.run_benchmark_anomaly_sentinel(as_of_date="2026-12-21")
        self.assertEqual(res["groupsScanned"], 1)
        kinds = {a["kind"] for a in res["anomalies"]}
        self.assertEqual(kinds, {"price_change", "rank_move", "gmv_spike", "dark_horse"})
        self.assertLessEqual(res["digestChars"], benchmarks.MAX_DIGEST_CHARS)
        self.assertLessEqual(res["digestBytes"], benchmarks.MAX_DIGEST_BYTES)
        self.assertIn("DARK-9", res["digest"])

    def test_embedded_thumbnail_xlsx_export(self):
        group = MarketBenchmarkGroup.objects.create(
            name="导出测试组",
            category="商用净饮水设备",
            scope="pop",
            ranking_dimension="SKU",
        )
        MarketBenchmarkMember.objects.create(group=group, sku_code="SKU-X", role="own", note="=cmd|'/c calc'!A0")
        MarketRankingEntry.objects.create(
            natural_key="exp-sku-x",
            source_row_number=1,
            period_start="2026-12-21",
            period_end="2026-12-21",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="SKU-X",
            product_name="测试带图机",
            rank=2,
            price_cents=120000,
            gmv_cents=500000,
            last_import_batch_id="b-exp",
        )
        # Minimal valid 1x1 PNG bytes
        png_bytes = (
            b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
            b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N"
            b"\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        exported = benchmarks.export_benchmark_group_xlsx(group.id, image_loader=lambda _m: png_bytes)
        self.assertEqual(exported["embeddedImageCount"], 1)
        raw_xlsx = base64.b64decode(exported["base64"])
        with zipfile.ZipFile(io.BytesIO(raw_xlsx), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("xl/media/image1.png", names)
            self.assertIn("xl/drawings/drawing1.xml", names)
            sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            self.assertIn("'=cmd", sheet_xml)

        # WebP image must never be embedded raw as WebP into xl/media/; skip cleanly when PIL transcode unavailable
        webp_bytes = b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        with patch.dict("sys.modules", {"PIL": None}):
            webp_exported = benchmarks.export_benchmark_group_xlsx(group.id, image_loader=lambda _m: webp_bytes)
        self.assertEqual(webp_exported["embeddedImageCount"], 0)
        self.assertEqual(webp_exported["skippedWebpCount"], 1)
        self.assertEqual(webp_exported["skippedImages"], [{"skuCode": "SKU-X", "reason": "webp_transcode_unavailable"}])
        webp_xlsx = base64.b64decode(webp_exported["base64"])
        with zipfile.ZipFile(io.BytesIO(webp_xlsx), "r") as zf:
            self.assertFalse(any(name.endswith(".webp") for name in zf.namelist()))

    def test_0008_migration_postgres_grant_sql_guard_and_execution(self):
        # Guard: on sqlite, _apply_grants returns immediately without error
        mig_0008.grant_reader_select(None, connection.schema_editor())

        # On postgresql with role present, executes GRANT SELECT on both tables
        fake_cursor = MagicMock()
        fake_cursor.fetchone.return_value = (1,)
        fake_cm = MagicMock()
        fake_cm.__enter__.return_value = fake_cursor
        fake_cm.__exit__.return_value = False
        fake_editor = MagicMock()
        fake_editor.connection.vendor = "postgresql"
        fake_editor.connection.cursor.return_value = fake_cm

        mig_0008.grant_reader_select(None, fake_editor)
        executed = [str(call.args[0]) for call in fake_cursor.execute.call_args_list]
        self.assertTrue(any("pg_roles" in stmt for stmt in executed))
        self.assertTrue(any("market_benchmark_groups" in stmt and "GRANT SELECT" in stmt for stmt in executed))
        self.assertTrue(any("market_benchmark_members" in stmt and "GRANT SELECT" in stmt for stmt in executed))

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_monthly_coverage_endpoint_and_sentinel_http_and_blank_price_band_fallback(self):
        # Daily rows for 2026-11-01..2026-11-30 must NOT shadow whole-month 2026-11-01..2026-11-30
        MarketRankingEntry.objects.create(
            natural_key="daily-nov-1",
            source_row_number=1,
            period_start="2026-11-01",
            period_end="2026-11-01",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="SKU-DAILY-1",
            rank=1,
            gmv_cents=10000,
            last_import_batch_id="b-d1",
        )
        cov_url = (
            "/api/market/monthly-coverage?category=%E5%95%86%E7%94%A8%E5%87%80%E9%A5%AE%E6%B0%B4%E8%AE%BE%E5%A4%87"
            "&scope=pop&rankingDimension=SKU&priceBandFilter=%E5%85%A8%E9%83%A8"
            "&startDate=2026-11-01&endDate=2026-11-30"
        )
        resp_absent = self.client.get(
            cov_url,
            headers=signed_headers(cov_url, method="GET", role="viewer", request_id="mcov-1"),
        )
        self.assertEqual(resp_absent.status_code, 200, resp_absent.content)
        self.assertFalse(resp_absent.json()["present"])
        self.assertEqual(resp_absent.json()["rowCount"], 0)

        # Insert whole-month board row
        MarketRankingEntry.objects.create(
            natural_key="month-nov-1",
            source_row_number=1,
            period_start="2026-11-01",
            period_end="2026-11-30",
            category="商用净饮水设备",
            scope="pop",
            price_band_filter="全部",
            ranking_dimension="SKU",
            sku_code="SKU-MONTH-1",
            rank=1,
            gmv_cents=900000,
            last_import_batch_id="b-m1",
        )
        resp_present = self.client.get(
            cov_url,
            headers=signed_headers(cov_url, method="GET", role="viewer", request_id="mcov-2"),
        )
        self.assertEqual(resp_present.status_code, 200, resp_present.content)
        self.assertTrue(resp_present.json()["present"])
        self.assertEqual(resp_present.json()["rowCount"], 1)

        # Verify GET /api/market/benchmark-groups?action=sentinel works via market_reader
        sent_url = f"{URL}?action=sentinel"
        sent_resp = self.client.get(
            sent_url,
            headers=signed_headers(sent_url, method="GET", role="viewer", request_id="sentinel-http-1"),
        )
        self.assertEqual(sent_resp.status_code, 200, sent_resp.content)
        self.assertEqual(sent_resp.json()["status"], "ok")

        # Verify price_band_filter="全部" group falls back cleanly when entries store ""
        grp = MarketBenchmarkGroup.objects.create(
            name="空价格带回落组",
            category="商用开水器",
            scope="pop",
            ranking_dimension="SKU",
            price_band_filter="全部",
        )
        MarketBenchmarkMember.objects.create(group=grp, sku_code="SKU-BLANK-PB", role="own")
        MarketRankingEntry.objects.create(
            natural_key="blank-pb-1",
            source_row_number=1,
            period_start="2026-12-20",
            period_end="2026-12-20",
            category="商用开水器",
            scope="pop",
            price_band_filter="",
            ranking_dimension="SKU",
            sku_code="SKU-BLANK-PB",
            rank=3,
            gmv_cents=250000,
            last_import_batch_id="b-blank",
        )
        detail = benchmarks.get_benchmark_group(grp.id)["item"]
        self.assertEqual(detail["latestPeriod"], {"start": "2026-12-20", "end": "2026-12-20"})
        self.assertEqual(detail["members"][0]["rank"], 3)

        # Verify GET /api/market/benchmark-groups honors optional asOfDate and rejects invalid dates
        MarketRankingEntry.objects.create(
            natural_key="blank-pb-2",
            source_row_number=1,
            period_start="2026-12-22",
            period_end="2026-12-22",
            category="商用开水器",
            scope="pop",
            price_band_filter="",
            ranking_dimension="SKU",
            sku_code="SKU-BLANK-PB",
            rank=1,
            gmv_cents=400000,
            last_import_batch_id="b-blank-2",
        )
        as_of_url = f"{URL}?groupId={grp.id}&asOfDate=2026-12-20"
        as_of_resp = self.client.get(
            as_of_url,
            headers=signed_headers(as_of_url, method="GET", role="viewer", request_id="bg-asof-1"),
        )
        self.assertEqual(as_of_resp.status_code, 200, as_of_resp.content)
        self.assertEqual(as_of_resp.json()["item"]["latestPeriod"], {"start": "2026-12-20", "end": "2026-12-20"})
        self.assertEqual(as_of_resp.json()["item"]["members"][0]["rank"], 3)

        sent_asof_url = f"{URL}?action=sentinel&asOfDate=2026-12-20"
        sent_asof_resp = self.client.get(
            sent_asof_url,
            headers=signed_headers(sent_asof_url, method="GET", role="viewer", request_id="bg-asof-sent-1"),
        )
        self.assertEqual(sent_asof_resp.status_code, 200, sent_asof_resp.content)
        self.assertEqual(sent_asof_resp.json()["asOfDate"], "2026-12-20")

        bad_asof_url = f"{URL}?groupId={grp.id}&asOfDate=2026-02-30"
        bad_asof_resp = self.client.get(
            bad_asof_url,
            headers=signed_headers(bad_asof_url, method="GET", role="viewer", request_id="bg-asof-bad-1"),
        )
        self.assertEqual(bad_asof_resp.status_code, 400)
