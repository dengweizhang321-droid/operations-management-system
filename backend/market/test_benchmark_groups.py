from __future__ import annotations

import base64
from datetime import date, timedelta
from decimal import Decimal
import io
import json
import re
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree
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
    MarketMasterAuditLog,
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

        cand_url = f"{URL}?action=candidates&category=%E5%95%86%E7%94%A8%E5%87%80%E9%A5%AE%E6%B0%B4%E8%AE%BE%E5%A4%87&scope=pop&skus=SKU-DAILY-1,NONE"
        cand_resp = self.client.get(
            cand_url, headers=signed_headers(cand_url, method="GET", role="viewer", request_id="bg-cand-1"))
        self.assertEqual(cand_resp.status_code, 200, cand_resp.content)
        self.assertEqual([(i["skuCode"], i["days21"]) for i in cand_resp.json()["items"]],
                         [("SKU-DAILY-1", 1), ("NONE", 0)])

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


CATEGORY = "商用绞肉机/切肉机/切片机"
TODAY = "2026-12-28"
LAST = date(2026, 12, 27)  # 本期 12-21 至 12-27，上期 12-14 至 12-20。


def _board(sku, offset, rank, gmv=100_000, name="", brand="", category=CATEGORY):
    """``offset``：距榜单最新一天几天（0 = 12-27，13 = 上期第一天）。"""
    day = (LAST - timedelta(days=offset)).isoformat()
    MarketRankingEntry.objects.create(
        natural_key=f"{category}-{sku}-{day}", source_row_number=1, period_start=day, period_end=day,
        category=category, scope="pop", price_band_filter="全部", ranking_dimension="SKU", sku_code=sku,
        product_name=name or f"商品 {sku}", brand=brand, rank=rank, gmv_cents=gmv, last_import_batch_id="b")


def _two_weeks(sku, before, now, **extra):
    """``before`` / ``now``：(名次, 销额[, 天数])。"""
    for base, spec in ((7, before), (0, now)):
        if spec is None:
            continue
        rank, gmv, days = (*spec, 7)[:3]
        for offset in range(days):
            _board(sku, base + offset, rank, gmv, **extra)


def _group(own=("OWN",), competitors=(), category=CATEGORY, name="切肉机", **extra):
    group = MarketBenchmarkGroup.objects.create(
        name=name, category=category, scope="pop", ranking_dimension="SKU", price_band_filter="全部",
        rank_drop_threshold=20, gmv_change_pct_threshold=Decimal("30.00"), **extra)
    for role, codes in (("own", own), ("competitor", competitors)):
        for code in codes:
            MarketBenchmarkMember.objects.create(group=group, sku_code=code, role=role)
    return group


def _run(as_of=TODAY):
    return benchmarks.run_benchmark_anomaly_sentinel(as_of_date=as_of)


class WeeklySentinelTests(TestCase):
    def one(self):
        return _run()["groups"][0]

    def test_rank_and_sales_must_both_move_the_same_way(self):
        _two_weeks("OWN", (31, 100_000), (33, 104_000))
        _two_weeks("RANK-ONLY", (60, 100_000), (35, 110_000))
        _two_weeks("OPPOSITE", (60, 100_000), (35, 40_000))
        _two_weeks("UP", (47, 100_000), (18, 162_000), name="绞切两用机", brand="某某牌")
        _two_weeks("DOWN", (22, 100_000), (51, 55_000))
        _group(competitors=("RANK-ONLY", "OPPOSITE", "UP", "DOWN"))
        group = self.one()
        self.assertEqual([(c["skuCode"], c["kind"], c["rankBefore"], c["rankNow"], c["gmvChangePct"])
                          for c in group["changes"]],
                         [("UP", "up", 47, 18, 62), ("DOWN", "down", 22, 51, -45)])
        self.assertEqual((group["comparable"], group["memberCount"]), (5, 5))
        digest = _run()["digest"]
        for part in ("【竞品周报】12 月 21 日–27 日，和前 7 天比", "切肉机（5 个商品，能比 5 个）",
                     "变强\n· 某某牌 绞切两用机：名次 47→18，销额约 +62%", "变弱\n· 商品 DOWN：名次 22→51，销额约 -45%",
                     "我们自己\n· 商品 OWN：没有明显变化", "价格没比：榜单不带价格。"):
            self.assertIn(part, digest)
        self.assertNotIn("元", digest)

    def test_too_few_days_is_not_read_as_unchanged_and_missing_or_new_is_said(self):
        _two_weeks("OWN", (30, 100_000), (30, 100_000))
        _two_weeks("SHORT", (60, 100_000), (10, 900_000, 4))
        _two_weeks("GONE", (40, 100_000, 5), None)
        _two_weeks("NEW", None, (18, 100_000, 6))
        _two_weeks("ZERO", (60, 0), (10, 900_000))
        _group(competitors=("SHORT", "GONE", "NEW", "ZERO", "NEVER"))
        group = self.one()
        self.assertEqual({item["skuCode"]: item["reason"] for item in group["notComparable"]},
                         {"SHORT": "本期只上榜 4 天", "ZERO": "上期没有销额估算", "NEVER": "两期都没上榜"})
        self.assertEqual({c["skuCode"]: c["kind"] for c in group["changes"]}, {"GONE": "dropped", "NEW": "entered"})
        digest = _run()["digest"]
        for part in ("掉出榜单\n· 商品 GONE：上期上榜 5 天，本期没上榜", "新上榜\n· 商品 NEW：本期上榜 6 天，名次约 18",
                     "没比的 3 个：上榜天数不够或缺名次、销额。"):
            self.assertIn(part, digest)

    def test_newcomers_are_outsiders_not_seen_near_the_top_before(self):
        _two_weeks("OWN", (30, 100_000), (30, 100_000))
        _two_weeks("MEMBER", None, (1, 100_000, 3))
        for n in range(1, 6):
            _two_weeks(f"N{n}", None, (10 + n, 100_000, 3))
        _two_weeks("TWICE", None, (2, 100_000, 2))     # 进前 20 不到 3 天。
        _two_weeks("KNOWN", (50, 100_000, 1), (3, 100_000, 3))  # 上期进过前 50。
        _two_weeks("WAS-LOW", (51, 100_000, 7), (19, 100_000, 3))
        _group(competitors=("MEMBER",))
        group = self.one()
        self.assertEqual([(n["skuCode"], n["bestRank"], n["topDays"]) for n in group["newcomers"]],
                         [("N1", 11, 3), ("N2", 12, 3), ("N3", 13, 3)])
        self.assertIn("新冒出来的\n· 商品 N1：最高第 11 名，进前 20 共 3 天", _run()["digest"])

    def test_a_product_that_changed_category_is_not_an_anomaly(self):
        other = "别的类目"
        _two_weeks("KEEP", (30, 100_000), (30, 100_000))
        # 自己的商品换出本类目；竞品换进本类目；组外商品换进本类目。名次和销额都没变。
        _two_weeks("OWN", (5, 900_000), None)
        _two_weeks("OWN", None, (5, 900_000), category=other)
        for sku, rank in (("RIVAL", 3), ("OUTSIDER", 4)):
            _two_weeks(sku, (rank, 900_000), None, category=other)
            _two_weeks(sku, None, (rank, 900_000))
        _group(competitors=("KEEP", "RIVAL"))
        result = _run()
        group = result["groups"][0]
        self.assertEqual((group["changes"], group["newcomers"], result["anomalyCount"]), ([], [], 0))
        self.assertEqual({item["skuCode"]: item["reason"] for item in group["notComparable"]},
                         {"OWN": "换了类目，没比", "RIVAL": "换了类目，没比"})
        self.assertEqual(sorted(item["skuCode"] for item in group["categoryMoved"]), ["OUTSIDER", "OWN", "RIVAL"])
        for name in ("OWN", "RIVAL", "OUTSIDER"):
            self.assertIn(f"· 商品 {name}：换了类目，没比", result["digest"])
        for word in ("掉出榜单", "新上榜", "新冒出来", "没比的"):
            self.assertNotIn(word, result["digest"])

    def test_a_product_listed_in_two_categories_at_once_still_drops_out(self):
        other = "别的类目"
        _two_weeks("KEEP", (30, 100_000), (30, 100_000))
        # DUAL 两期都在别的类目上榜，本期从本类目掉出去；NEW 和组外的 OUT 反过来刚进本类目。
        _two_weeks("DUAL", (5, 900_000), None)
        for sku in ("NEW", "OUT"):
            _two_weeks(sku, None, (5, 900_000))
        for sku in ("DUAL", "NEW", "OUT"):
            _two_weeks(sku, (5, 900_000), (5, 900_000), category=other)
        # SWITCH 上期中途换过去：没有哪一天两个类目同时在榜，还是换类目。
        for offset in range(14):
            _board("SWITCH", offset, 5, 900_000, category=CATEGORY if offset >= 9 else other)
        _group(competitors=("KEEP", "DUAL", "NEW", "SWITCH"))
        group = _run()["groups"][0]
        self.assertEqual({c["skuCode"]: c["kind"] for c in group["changes"]}, {"DUAL": "dropped", "NEW": "entered"})
        self.assertEqual([item["skuCode"] for item in group["newcomers"]], ["OUT"])
        self.assertEqual([item["skuCode"] for item in group["categoryMoved"]], ["SWITCH"])

    def test_own_products_of_paused_groups_are_reported(self):
        _two_weeks("OWN", (30, 100_000), (30, 100_000))
        _group(own=("OWN",))
        _group(own=("P1", "P2"), competitors=("R",), name="停了的组", sentinel_enabled=False)
        result = _run()
        self.assertEqual((result["groupsScanned"], result["pausedOwnSkus"]), (1, ["P1", "P2"]))

    def test_every_member_price_says_where_it_came_from(self):
        # 没确认的 AI 识别价可能是定金：数值保留，来源必须跟着走。
        cases = {
            "CONFIRMED": ({"confirmed_market_price_cents": 300_000, "ai_image_price_cents": 1_000,
                           "confirmation_status": "confirmed"}, {}, 300_000, "manual_confirmed", "人工确认"),
            "AI": ({"ai_image_price_cents": 9_900, "source_price_cents": 280_000,
                    "confirmation_status": "ai_pending"}, {}, 9_900, "ai_suggestion", "AI 识别，未确认"),
            "SNAP": ({"source_price_cents": 250_000}, {}, 250_000, "source_table", "源表标价"),
            "BOARD": (None, {"price_cents": 240_000}, 240_000, "source_table", "源表标价"),
            "GUESS": (None, {"price_cents": 230_000, "price_estimated": True}, 230_000, "source_estimated",
                      "源表估算价"),
            "RANGE": (None, {"price_low_cents": 100_000, "price_high_cents": 300_000}, 200_000, "price_range",
                      "价格区间中值"),
            "NONE": (None, {}, None, "missing", ""),
        }
        for sku, (snapshot, entry, *_expected) in cases.items():
            _board(sku, 0, 1)
            MarketRankingEntry.objects.filter(sku_code=sku).update(**entry)
            if snapshot is not None:
                MarketPriceSnapshot.objects.create(
                    id=sku, category=CATEGORY, scope="pop", ranking_dimension="SKU", month="2026-12",
                    sku_code=sku, **snapshot)
        group = _group(own=(), competitors=list(cases))

        members = {m["skuCode"]: m for m in benchmarks.get_benchmark_group(group.id)["item"]["members"]}

        for sku, (_snapshot, _entry, cents, source, _label) in cases.items():
            self.assertEqual((members[sku]["marketPriceCents"], members[sku]["marketPriceSource"]), (cents, source), sku)

        exported = benchmarks.export_benchmark_group_xlsx(group.id, image_loader=lambda _m: None)
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(exported["base64"])), "r") as zf:
            sheet = ElementTree.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
        rows = [["".join(cell.itertext()) for cell in row.findall(f"{ns}c")] for row in sheet.iter(f"{ns}row")]
        header = rows[1]
        price, source = header.index("主图定位价(元)"), header.index("定位价来源")
        self.assertEqual(source, price + 1)
        by_sku = {row[header.index("SKU编码")]: row for row in rows[2:]}
        for sku, (*_given, label) in cases.items():
            self.assertEqual(by_sku[sku][source], label or "—", sku)
        self.assertEqual(by_sku["AI"][price], "99.0")

    def test_a_stale_or_thin_board_is_not_judged_and_is_said(self):
        _two_weeks("OWN", (30, 100_000), (10, 900_000))
        _group()
        stale = _run("2026-12-30")
        self.assertEqual((stale["groups"][0]["state"], stale["insufficientCount"], stale["anomalyCount"]),
                         ("insufficient", 1, 0))
        self.assertEqual(stale["digest"], "【竞品周报】这周没比：京东榜单只到 12 月 27 日。榜单补齐后可在“市场分析 → 竞品对比”点“运行哨兵预览”查看。")
        self.assertEqual(_run("2026-12-29")["groups"][0]["state"], "done")
        MarketRankingEntry.objects.filter(period_end__in=["2026-12-15", "2026-12-16", "2026-12-17"]).delete()
        self.assertEqual(self.one()["note"], "上期只有 4 天榜单")
        _group(category="没有榜单的类目", name="空组")
        notes = _run()["digest"]
        self.assertIn("· 切肉机：上期只有 4 天榜单", notes)
        self.assertIn("· 空组：类目“没有榜单的类目”没有单日榜单", notes)

    def test_missing_days_inside_the_week_are_counted_not_guessed(self):
        _two_weeks("OWN", (60, 100_000), (10, 200_000))
        MarketRankingEntry.objects.filter(period_end="2026-12-24").delete()
        _group()
        self.assertIn("本期 6 天有榜单", _run()["digest"])

    def test_quiet_and_no_groups_are_not_errors_and_nothing_is_written(self):
        self.assertEqual((_run()["groupsScanned"], _run()["anomalyCount"], _run()["insufficientCount"]), (0, 0, 0))
        _two_weeks("OWN", (30, 100_000), (30, 100_000))
        _group()
        revision = MarketDataRevision.objects.filter(domain="market").values_list("revision", flat=True).first()
        first, second = _run(), _run()
        self.assertEqual(first, second)
        self.assertEqual((first["anomalyCount"], first["digest"]), (0, "这周没有明显变化。"))
        self.assertEqual(MarketDataRevision.objects.filter(domain="market").values_list("revision", flat=True).first(),
                         revision)
        self.assertFalse(MarketMasterAuditLog.objects.exists())

    def test_a_long_digest_keeps_the_biggest_moves(self):
        for g in range(8):
            category = f"类目{g}"
            codes = [f"C{g}-{n}" for n in range(12)]
            for n, code in enumerate(codes):
                _two_weeks(code, (80, 100_000), (20, 140_000 + n * 1000), name="很长很长的商品名称" * 2, category=category)
            _group(own=(), competitors=codes, category=category, name=f"组{g}")
        result = _run()
        self.assertEqual(result["anomalyCount"], 96)
        self.assertLessEqual(result["digestChars"], benchmarks.MAX_DIGEST_CHARS)
        self.assertLessEqual(result["digestBytes"], benchmarks.MAX_DIGEST_BYTES)
        self.assertRegex(result["digest"], r"还有 \d+ 条，看市场分析页。")
        self.assertIn("销额约 +51%", result["digest"])

    def test_a_digest_too_long_even_without_changes_still_ends_properly(self):
        # 钉钉超过 3000 字会截掉结尾，所以这里必须自己放得下。
        _two_weeks("OWN", (30, 100_000), (30, 100_000))
        _two_weeks("UP", (80, 100_000), (20, 140_000))
        for g in range(120):
            _group(competitors=("UP",), name=f"组{g}")
        digest = _run()["digest"]
        self.assertLessEqual(len(digest), 2800)
        self.assertTrue(digest.endswith("价格没比：榜单不带价格。"), digest[-80:])
        hidden = int(re.search(r"还有 (\d+) 条，看市场分析页。", digest).group(1))
        self.assertEqual(hidden + digest.count("\n· "), 240)  # 每组一条变化、一条自己的商品。

        MarketBenchmarkGroup.objects.all().delete()
        for g in range(150):
            _group(category=f"没有榜单的类目{g}", name=f"组{g}")
        digest = _run()["digest"]
        self.assertLessEqual(len(digest), 2800)
        self.assertTrue(digest.endswith("点“运行哨兵预览”查看。"), digest[-80:])
        hidden = int(re.search(r"还有 (\d+) 条，看市场分析页。", digest).group(1))
        self.assertEqual(hidden + digest.count("\n· "), 150)

    def test_candidates_list_regulars_first_and_answer_for_asked_skus(self):
        _two_weeks("OFTEN", (20, 100_000), (18, 100_000), brand="甲")
        _two_weeks("SOMETIMES", None, (5, 100_000, 3))
        for offset in range(14, 21):
            _board("OLD", offset, 7)
        _board("TOO-OLD", 21, 1)
        result = benchmarks.list_benchmark_candidates(category=CATEGORY)
        self.assertEqual((result["categoryFound"], result["latestDate"]), (True, "2026-12-27"))
        self.assertEqual([(i["skuCode"], i["days21"], i["days7"], i["medianRank"]) for i in result["items"]],
                         [("OFTEN", 14, 7, 18), ("OLD", 7, 0, 7), ("SOMETIMES", 3, 3, 5)])
        asked = benchmarks.list_benchmark_candidates(category=CATEGORY, skus=["SOMETIMES", "NEVER"])
        self.assertEqual([(i["skuCode"], i["days21"], i["medianRank"]) for i in asked["items"]],
                         [("SOMETIMES", 3, 5), ("NEVER", 0, None)])
        missing = benchmarks.list_benchmark_candidates(category="旧类目")
        self.assertEqual((missing["categoryFound"], missing["items"]), (False, []))
        group = _group(competitors=("OFTEN", "NEVER"))
        members = benchmarks.get_benchmark_group(group.id)["item"]["members"]
        self.assertEqual({m["skuCode"]: m["days21"] for m in members}, {"OWN": 0, "OFTEN": 14, "NEVER": 0})

    def test_new_groups_default_to_the_weekly_thresholds(self):
        MarketDataRevision.objects.get_or_create(domain="market", defaults={"revision": 1, "source_digest": "a" * 64})
        item = benchmarks.create_benchmark_group({"name": "新组", "category": CATEGORY}, "a@b.c")["item"]
        self.assertEqual((item["rankDropThreshold"], item["gmvChangePctThreshold"]), (20, 30.0))
        edited = benchmarks.update_benchmark_group({
            "id": item["id"], "name": "改名", "rankDropThreshold": 25, "gmvChangePctThreshold": "40",
            "members": [{"skuCode": "1", "role": "own", "note": "主推"}, {"skuCode": "2", "role": "competitor"}],
        }, "a@b.c")["item"]
        self.assertEqual((edited["name"], edited["rankDropThreshold"], edited["gmvChangePctThreshold"],
                          [(m["skuCode"], m["role"], m["note"]) for m in edited["members"]]),
                         ("改名", 25, 40.0, [("1", "own", "主推"), ("2", "competitor", "")]))
