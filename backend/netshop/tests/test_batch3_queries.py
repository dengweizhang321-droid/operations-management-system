"""Batch 3 read paths: customer-service manager, hot keywords, keyword ranks.

Rows are synthetic `NetshopRow` fixtures in the exact shape the collectors
import (see the source table in the batch 3 plan).
"""
from __future__ import annotations

from datetime import date, timedelta
import hashlib
from unittest.mock import patch

from django.db.models import F
from django.http import QueryDict
from django.test import TestCase

from netshop import cs_manager, hot_keywords, keyword_ranks, store_panorama
from netshop.errors import NetshopApiError
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow

SHOP = "测试京东店"
OTHER_SHOP = "另一家京东店"
_REVISION_SEQ = 0


def _bump_netshop_revision(seed: str) -> None:
    global _REVISION_SEQ
    _REVISION_SEQ += 1
    NetshopDataRevision.objects.get_or_create(
        domain="netshop",
        defaults={"revision": 0, "source_digest": "0" * 64},
    )
    NetshopDataRevision.objects.filter(domain="netshop").update(
        revision=F("revision") + 1,
        source_digest=hashlib.sha256(f"{seed}:{_REVISION_SEQ}".encode("utf-8")).hexdigest(),
    )


class Fixture(TestCase):
    counter = 0

    def tearDown(self):
        _bump_netshop_revision(f"{self.id()}:teardown")

    def batch(self, source, dataset, shop=SHOP):
        self.counter += 1
        batch = NetshopImportBatch.objects.create(
            id=f"b3-{self.counter}", source=source, dataset=dataset, platform="京东", shop_name=shop,
            file_name="synthetic", file_size_bytes=1, file_hash=f"{self.counter:064x}", raw_file_hash="a" * 64,
            content_hash="b" * 64, scope_key="c" * 64, status="completed", row_count=1,
            created_at="2026-12-20T00:00:00Z", completed_at="2026-12-20T00:00:00Z",
        )
        _bump_netshop_revision(batch.id)
        return batch

    def row(self, source, dataset, day, *, shop=SHOP, code="", sku="", name="", wtype="", spu="", metrics=None, raw=None, **typed):
        batch = self.batch(source, dataset, shop)
        self.counter += 1
        row = NetshopRow.objects.create(
            source_row_key=f"k-{self.counter}", source_row_hash="d" * 64, first_import_batch_id=batch.id,
            last_import_batch_id=batch.id, source_row_number=2, source=source, dataset=dataset, platform="京东",
            shop_name=shop, business_date=day, product_code=code, sku_id=sku, spu_id=spu, product_name=name,
            warehouse_type=wtype, metrics_json=metrics or {}, raw_json=raw or {}, **typed,
        )
        _bump_netshop_revision(f"{batch.id}:row-{self.counter}")
        return row

    # reception helpers ---------------------------------------------------
    def total_row(self, day, shop=SHOP, **metrics):
        return self.row("jd_cs_reception", "cs_reception_daily", day, shop=shop, code="店铺合计", name="店铺合计",
                        wtype="店铺合计", metrics=metrics)

    def waiter_row(self, day, waiter, shop=SHOP, **metrics):
        return self.row("jd_cs_reception", "cs_reception_daily", day, shop=shop, code=waiter, name=waiter,
                        wtype="客服", metrics=metrics)

    def promoted(self, day, order, sku, amount, waiter="客服甲", shop=SHOP, qty=1):
        return self.row("jd_cs_promoted_orders", "cs_promoted_order_daily", day, shop=shop, code=order, sku=sku,
                        name="商品" + sku, wtype="已下单", metrics={"quantity": qty, "unitPriceCents": amount, "amountCents": amount},
                        raw={"客服账号": waiter, "客服组": "售前组", "咨询时间": day + " 09:00:00", "下单时间": day + " 10:00:00"})

    def recommended(self, day, order, sku, amount, waiter="客服甲", shop=SHOP):
        return self.row("jd_cs_recommended_orders", "cs_recommended_order_daily", day, shop=shop, code=order, sku=sku,
                        name="商品" + sku, wtype="1", metrics={"quantity": 1, "amountCents": amount, "paidAmountCents": amount - 100},
                        raw={"客服账号": waiter, "客服组": "售前组", "推荐时间": day + " 08:00:00",
                             "下单时间": day + " 10:30:00", "支付时间": day + " 10:40:00"})


class CsManagerTests(Fixture):
    def spec(self, **extra):
        query = QueryDict(mutable=True)
        query.update({"startDate": "2026-12-14", "endDate": "2026-12-20", **extra})
        return cs_manager.validate_cs_manager_query(query)

    def test_kpis_use_weighted_averages_and_pooled_conversion(self):
        # day 1: 100 reception at 10s, 10/50 converted; day 2: 300 reception at 20s, 60/100 converted
        self.total_row("2026-12-19", consultCount=120, receptionCount=100, responseAvgSeconds=10, firstResponseAvgSeconds=4,
                       response30sRate=0.9, satisfiedRate=0.5, evaluationCount=10, badEvaluationCount=1,
                       preSaleCustomers=50, promotedCustomers=10, promotedOrders=12, promotedAmountCents=100_000)
        self.total_row("2026-12-20", consultCount=320, receptionCount=300, responseAvgSeconds=20, firstResponseAvgSeconds=8,
                       response30sRate=0.7, satisfiedRate=1.0, evaluationCount=30, badEvaluationCount=0,
                       preSaleCustomers=100, promotedCustomers=60, promotedOrders=70, promotedAmountCents=500_000)
        # previous period (2026-12-07..13) to prove the comparison block
        self.total_row("2026-12-10", consultCount=100, receptionCount=100, promotedAmountCents=300_000)
        with patch("netshop.cs_manager._expected_cs_manager_stores", return_value=[SHOP]):
            data = cs_manager.read_cs_manager(self.spec())
        kpis = data["kpis"]
        self.assertEqual(kpis["consultCount"]["value"], 440)
        self.assertEqual(kpis["receptionCount"]["value"], 400)
        self.assertAlmostEqual(kpis["responseAvgSeconds"]["value"], (10 * 100 + 20 * 300) / 400)
        self.assertAlmostEqual(kpis["firstResponseAvgSeconds"]["value"], (4 * 100 + 8 * 300) / 400)
        self.assertAlmostEqual(kpis["response30sRate"]["value"], (0.9 * 100 + 0.7 * 300) / 400)
        # satisfaction is weighted by evaluation count, not reception count
        self.assertAlmostEqual(kpis["satisfiedRate"]["value"], (0.5 * 10 + 1.0 * 30) / 40)
        # conversion = sum(promoted customers) / sum(pre-sale customers), not the mean of daily rates
        self.assertAlmostEqual(kpis["preSaleConversionRate"]["value"], 70 / 150)
        self.assertEqual(kpis["promotedAmountCents"]["value"], 600_000)
        self.assertEqual(kpis["promotedAmountCents"]["previous"], 300_000)
        self.assertAlmostEqual(kpis["promotedAmountCents"]["changeRatio"], 1.0)
        self.assertEqual(data["coverage"], {
            "coveredDays": 2,
            "requestedDays": 7,
            "latestDate": "2026-12-20",
            "storeCoverage": {
                SHOP: {"coveredDays": 2, "requestedDays": 7, "missingDays": 5, "latestDate": "2026-12-20"},
            },
        })
        self.assertEqual(data["storeCoverage"], data["coverage"]["storeCoverage"])
        self.assertEqual(len(data["daily"]), 7)
        self.assertTrue(next(d for d in data["daily"] if d["date"] == "2026-12-20")["covered"])
        self.assertFalse(next(d for d in data["daily"] if d["date"] == "2026-12-18")["covered"])

    def test_empty_data_returns_empty_structure(self):
        data = cs_manager.read_cs_manager(self.spec())
        self.assertEqual(data["stores"], [])
        self.assertEqual(data["coverage"]["coveredDays"], 0)
        self.assertIsNone(data["kpis"]["consultCount"]["value"])
        self.assertEqual(data["orders"]["total"], 0)
        self.assertEqual(data["waiters"]["items"], [])

    def test_overlap_is_reported_but_never_summed(self):
        self.promoted("2026-12-19", "O1", "S1", 10_000)
        self.promoted("2026-12-19", "O2", "S1", 20_000)
        self.recommended("2026-12-19", "O2", "S1", 20_000)
        self.recommended("2026-12-20", "O3", "S2", 5_000)
        data = cs_manager.read_cs_manager(self.spec())
        both = data["promotedVsRecommended"]
        self.assertEqual(both["overlapOrders"], 1)
        self.assertEqual(both["promoted"]["orderCount"], 2)
        self.assertEqual(both["promoted"]["amountCents"], 30_000)
        self.assertEqual(both["recommended"]["orderCount"], 2)
        self.assertEqual(both["recommended"]["amountCents"], 25_000)
        self.assertEqual(both["recommended"]["paidAmountCents"], 24_800)
        self.assertNotIn("combined", both)
        self.assertNotIn("totalAmountCents", both)
        flagged = {item["orderId"]: item["alsoInOther"] for item in data["orders"]["items"]}
        self.assertEqual(flagged, {"O1": False, "O2": True})

    def test_paid_amount_is_withheld_when_any_recommended_row_lacks_it(self):
        self.recommended("2026-12-19", "O1", "S1", 10_000)
        self.row("jd_cs_recommended_orders", "cs_recommended_order_daily", "2026-12-20", code="O2", sku="S1",
                 metrics={"quantity": 1, "amountCents": 5_000, "paidAmountCents": None}, raw={"客服账号": "客服甲"})
        recommended = cs_manager.read_cs_manager(self.spec())["promotedVsRecommended"]["recommended"]
        self.assertEqual(recommended["amountCents"], 15_000)
        self.assertIsNone(recommended["paidAmountCents"])

    def test_recommended_ratio_uses_summary_row_customers(self):
        self.total_row("2026-12-20", recommendCustomers=40, recommendOrderCustomers=10, recommendOrders=11, recommendAmountCents=9_000)
        data = cs_manager.read_cs_manager(self.spec())
        recommended = data["promotedVsRecommended"]["recommended"]
        self.assertAlmostEqual(recommended["conversionRate"], 0.25)
        self.assertEqual(recommended["summaryOrders"], 11)

    def test_waiters_merge_reception_and_recommended_orders(self):
        self.waiter_row("2026-12-19", "客服甲", receptionCount=100, preSaleCustomers=40, promotedCustomers=10,
                        promotedOrders=10, promotedAmountCents=50_000, satisfiedRate=1.0, evaluationCount=2)
        self.waiter_row("2026-12-20", "客服甲", receptionCount=100, preSaleCustomers=60, promotedCustomers=20,
                        promotedOrders=20, promotedAmountCents=70_000, satisfiedRate=0.5, evaluationCount=2)
        self.waiter_row("2026-12-20", "客服乙", receptionCount=10, promotedAmountCents=1_000)
        self.recommended("2026-12-20", "R1", "S1", 8_000, waiter="客服甲")
        self.recommended("2026-12-20", "R2", "S1", 2_000, waiter="客服丙")
        waiters = cs_manager.read_cs_manager(self.spec())["waiters"]
        by_name = {row["waiter"]: row for row in waiters["items"]}
        self.assertEqual([row["waiter"] for row in waiters["items"]][:2], ["客服甲", "客服乙"])
        self.assertEqual(by_name["客服甲"]["promotedAmountCents"], 120_000)
        self.assertAlmostEqual(by_name["客服甲"]["preSaleConversionRate"], 30 / 100)
        self.assertAlmostEqual(by_name["客服甲"]["satisfiedRate"], 0.75)
        self.assertEqual(by_name["客服甲"]["recommendOrders"], 1)
        self.assertEqual(by_name["客服甲"]["recommendAmountCents"], 8_000)
        self.assertEqual(by_name["客服丙"]["recommendAmountCents"], 2_000)
        self.assertIsNone(by_name["客服丙"]["receptionCount"])
        self.assertFalse(waiters["truncated"])

    def test_orders_paginate_and_keep_buyer_out(self):
        for index in range(5):
            self.promoted("2026-12-20", f"P{index}", "S1", 1_000 + index)
        data = cs_manager.read_cs_manager(self.spec(orderPageSize="2", orderPage="2"))
        self.assertEqual(data["orders"]["total"], 5)
        self.assertEqual(data["orders"]["returned"], 2)
        self.assertNotIn("customer", " ".join(data["orders"]["items"][0]))
        filtered = cs_manager.read_cs_manager(self.spec(orderKeyword="P3"))
        self.assertEqual([item["orderId"] for item in filtered["orders"]["items"]], ["P3"])

    def test_shop_filter_and_limits(self):
        self.total_row("2026-12-20", consultCount=10)
        self.total_row("2026-12-20", shop=OTHER_SHOP, consultCount=90)
        self.assertEqual(cs_manager.read_cs_manager(self.spec())["kpis"]["consultCount"]["value"], 100)
        self.assertEqual(cs_manager.read_cs_manager(self.spec(shop=SHOP))["kpis"]["consultCount"]["value"], 10)
        self.assertEqual(cs_manager.read_cs_manager(self.spec())["stores"], sorted([SHOP, OTHER_SHOP]))
        with self.assertRaises(NetshopApiError):
            self.spec(startDate="2026-01-01")
        with self.assertRaises(NetshopApiError):
            self.spec(orderPageSize="51")
        with self.assertRaises(NetshopApiError):
            self.spec(orderType="all")


class HotKeywordsTests(Fixture):
    def word(self, day, keyword, rank, list_name="热搜榜", category="commercial-dishwasher", soar=None, **metrics):
        values = {"rank": rank, "searchVisitorsIndex": 3000, "clickRate": 0.2, "conversionRate": 0.05, "bidPriceCents": 123, **metrics}
        if soar is not None:
            values["soarValue"] = soar
        return self.row("jd_hot_keywords", "hot_keywords_daily", day, shop="市场账号店", code=keyword, name=keyword,
                        wtype=list_name, spu=category, metrics=values,
                        raw={"搜索人气区间": "2,000~4,000", "点击率区间": "10%~30%", "排名": str(rank)})

    def spec(self, **extra):
        query = QueryDict(mutable=True)
        query.update({"category": "商用洗碗机", "list": "hot", **extra})
        return hot_keywords.validate_hot_keywords_query(query)

    def test_category_resolves_by_key_system_name_or_label(self):
        for value in ("commercial-dishwasher", "商用洗碗机"):
            self.assertEqual(hot_keywords.resolve_category(value)["key"], "commercial-dishwasher")
        with self.assertRaises(NetshopApiError):
            hot_keywords.resolve_category("不存在的类目")

    def test_latest_day_ordering_and_own_side_flags(self):
        self.word("2026-12-18", "旧词", 1)
        self.word("2026-12-20", "洗碗机", 2)
        self.word("2026-12-20", "商用洗碗机", 1)
        self.word("2026-12-20", "洗碗机推广词", 3)
        self.word("2026-12-20", "没覆盖词", 4)
        self.word("2026-12-20", "飙升词", 1, list_name="飙升榜", soar=800)
        # our side: deal in a shop's search-word report, active ad keyword, plus two non-qualifying rows
        self.row("jd_search_words", "search_words_daily", "2026-12-19", code="商用洗碗机", name="商用洗碗机",
                 metrics={"transactionAmountCents": 5_000})
        self.row("jd_search_words", "search_words_daily", "2026-12-19", shop=OTHER_SHOP, code="洗碗机", name="洗碗机",
                 metrics={"transactionAmountCents": 0})
        self.row("jd_promotion", "ad", "2026-12-19", raw={"关键词": "洗碗机推广词"}, spend_cents=300)
        self.row("jd_promotion", "ad", "2026-12-19", raw={"关键词": "没覆盖词"}, spend_cents=0)
        data = hot_keywords.read_hot_keywords(self.spec())
        self.assertEqual(data["latestDate"], "2026-12-20")
        self.assertEqual([item["keyword"] for item in data["items"]], ["商用洗碗机", "洗碗机", "洗碗机推广词", "没覆盖词"])
        flags = {item["keyword"]: (item["shopSearchDeal"], item["promotionActive"]) for item in data["items"]}
        self.assertEqual(flags, {"商用洗碗机": (True, False), "洗碗机": (False, False),
                                 "洗碗机推广词": (False, True), "没覆盖词": (False, False)})
        first = data["items"][0]
        self.assertEqual(first["searchRange"], "2,000~4,000")
        self.assertEqual(first["clickRateRange"], "10%~30%")
        self.assertEqual(first["bidPriceCents"], 123)
        soar = hot_keywords.read_hot_keywords(self.spec(list="soar"))
        self.assertEqual([item["keyword"] for item in soar["items"]], ["飙升词"])
        self.assertEqual(soar["items"][0]["soarValue"], 800)

    def test_end_date_picks_latest_not_after_and_empty_is_structured(self):
        self.word("2026-12-18", "旧词", 1)
        self.word("2026-12-20", "新词", 1)
        self.assertEqual(hot_keywords.read_hot_keywords(self.spec(endDate="2026-12-19"))["latestDate"], "2026-12-18")
        empty = hot_keywords.read_hot_keywords(self.spec(category="commercial-cooking-machine"))
        self.assertEqual((empty["latestDate"], empty["items"], empty["total"]), (None, [], 0))
        self.assertEqual(len(empty["categories"]), 7)


class KeywordRankTests(Fixture):
    def sku_sales(self, day, sku, amount, shop=SHOP):
        return self.row("jd_sku_daily", "sku_daily", day, shop=shop, sku=sku, name="商品" + sku,
                        metrics={"transactionAmountCents": amount}, transaction_amount_cents=amount)

    def rank(self, day, sku, keyword, rank, amount=0, impressions=100, shop=SHOP):
        return self.row("jd_rank_locate", "rank_locate_daily", day, shop=shop, sku=sku, code=keyword, name="商品" + sku,
                        metrics={"rank": rank, "impressions": impressions, "clicks": 5, "transactionAmountCents": amount,
                                 "transactionQuantity": 1 if amount else 0},
                        raw={"商品主图": "//img.example.com/" + sku + ".jpg"})

    def test_featured_picks_follow_seven_day_sales_with_fallback(self):
        days = [(date(2026, 12, 14) + timedelta(days=i)).isoformat() for i in range(7)]
        # S1 outsells S2; S3 has the most sales but no rank rows at all (skipped, next SKU fills in)
        for day in days:
            self.sku_sales(day, "S3", 9_000)
            self.sku_sales(day, "S1", 5_000)
            self.sku_sales(day, "S2", 1_000)
        # an old sale of S2 outside the seven-day window must not matter
        self.sku_sales("2026-12-01", "S2", 99_999_999)
        for day in days:
            self.rank(day, "S1", "词甲", 12, amount=300, impressions=100)
            self.rank(day, "S1", "词乙", 30, amount=100, impressions=900)
            self.rank(day, "S1", "词丙", 40, amount=0, impressions=500)
            self.rank(day, "S1", "词丁", 50, amount=0, impressions=10)
        self.rank("2026-12-19", "S2", "词戊", 8, amount=10)
        self.rank("2026-12-20", "S2", "词戊", 5, amount=10)
        data = keyword_ranks.read_shop_keyword_ranks(SHOP, "2026-12-20")
        self.assertEqual(data["latestDate"], "2026-12-20")
        self.assertEqual(data["summary"]["skuCount"], 2)
        picked = [(g["skuId"], g["keyword"]) for g in data["items"]]
        # S1 keeps three words: by deal amount, then impressions (词丁 loses)
        self.assertEqual(picked, [("S1", "词甲"), ("S1", "词乙"), ("S1", "词丙"), ("S2", "词戊")])
        s2 = data["items"][3]
        # previous rank 8 -> latest rank 5 is an improvement of +3 (positive = up)
        self.assertEqual((s2["previousRank"], s2["latestRank"], s2["changeVsYesterday"]), (8, 5, 3))
        self.assertEqual(s2["series"], [None, None, None, None, None, 8, 5])
        self.assertEqual(s2["imageUrl"], "https://img.example.com/S2.jpg")
        self.assertEqual(data["summary"]["inTopLatest"], 2)  # 词甲 12 and 词戊 5 are within the top 20
        self.assertEqual(data["summary"]["inTopPrevious"], 2)
        # flat ranks give a change of 0, which is neither improved nor dropped
        self.assertEqual(data["items"][0]["changeVsYesterday"], 0)
        self.assertEqual(data["summary"]["improvedCount"], 1)

    def test_drop_of_ten_or_more_and_missing_previous_day(self):
        self.sku_sales("2026-12-20", "S1", 100)
        self.rank("2026-12-19", "S1", "掉榜词", 5, amount=10)
        self.rank("2026-12-20", "S1", "掉榜词", 15, amount=10)
        self.rank("2026-12-20", "S1", "新词", 3, amount=5)
        data = keyword_ranks.read_shop_keyword_ranks(SHOP, "2026-12-20")
        by_word = {g["keyword"]: g for g in data["items"]}
        self.assertEqual(by_word["掉榜词"]["changeVsYesterday"], -10)
        self.assertIsNone(by_word["新词"]["changeVsYesterday"])
        self.assertEqual(data["summary"]["droppedCount"], 1)
        self.assertEqual(data["summary"]["inTopPrevious"], 1)

    def test_latest_date_follows_data_and_empty_returns_none(self):
        self.assertIsNone(keyword_ranks.read_shop_keyword_ranks(SHOP, "2026-12-20"))
        self.sku_sales("2026-12-18", "S1", 100)
        self.rank("2026-12-18", "S1", "词", 9, amount=1)
        data = keyword_ranks.read_shop_keyword_ranks(SHOP, "2026-12-20")
        self.assertEqual(data["latestDate"], "2026-12-18")
        self.assertIsNone(keyword_ranks.read_shop_keyword_ranks("别的店", "2026-12-20"))

    def test_sku_keywords_with_seven_day_comparison(self):
        for day, rank in (("2026-12-13", 40), ("2026-12-19", 22), ("2026-12-20", 18)):
            self.rank(day, "S1", "词甲", rank, amount=100, impressions=1000)
        self.rank("2026-12-20", "S1", "词乙", 60, amount=500, impressions=10)
        self.rank("2026-12-19", "S1", "只在昨天", 3, amount=9_999)
        data = keyword_ranks.read_sku_keyword_ranks(SHOP, "S1", "2026-12-20")
        self.assertEqual([item["keyword"] for item in data["items"]], ["词乙", "词甲"])
        first = {item["keyword"]: item for item in data["items"]}["词甲"]
        self.assertEqual((first["rank"], first["changeVsYesterday"], first["changeVs7Days"]), (18, 4, 22))
        self.assertEqual((first["impressions"], first["clicks"]), (1000, 5))
        self.assertEqual(first["amountCents7d"], 200)  # 12-13 is outside the 7-day window
        self.assertIsNone(keyword_ranks.read_sku_keyword_ranks(SHOP, "NOPE", "2026-12-20"))

    def test_panorama_shop_insights_carry_keyword_ranks_without_touching_sources(self):
        self.sku_sales("2026-12-20", "S1", 100)
        self.rank("2026-12-20", "S1", "词", 9, amount=1)
        periods = {"current": {"startDate": "2026-12-14", "endDate": "2026-12-20", "days": 7},
                   "previous": {"startDate": "2026-12-07", "endDate": "2026-12-13", "days": 7}}
        insights = store_panorama._read_shop_insights("京东", SHOP, periods)
        self.assertEqual(insights["keywordRanks"]["items"][0]["keyword"], "词")
        self.assertEqual(set(insights) - {"keywordRanks"}, {"tradeOverview", "trafficSources", "searchWords", "b2bSummary"})
        self.assertIsNone(store_panorama._read_shop_insights("京东", "别的店", periods))


class KeywordRankImageUrlTests(TestCase):
    def test_http_image_links_are_served_over_https(self):
        # 商智 returns http:// links (probed 2026-12-21); they used to be dropped, leaving every SKU without a picture.
        self.assertEqual(
            keyword_ranks._image_url({"商品主图": "http://img10.360buyimg.com/n3/jfs/a.png"}),
            "https://img10.360buyimg.com/n3/jfs/a.png",
        )
        self.assertEqual(keyword_ranks._image_url({"商品主图": "//img10.360buyimg.com/n3/b.png"}), "https://img10.360buyimg.com/n3/b.png")
        self.assertEqual(keyword_ranks._image_url({"商品主图": "ftp://x/y.png"}), "")
        self.assertEqual(keyword_ranks._image_url({}), "")
