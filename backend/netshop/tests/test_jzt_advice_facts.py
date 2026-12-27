from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import urlencode

from django.db.models import F
from django.test import TestCase

from netshop import jzt_advice_facts
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow
from sales.tests.factories import TEST_SECRET, signed_headers

SHOP = "京东-切肉机店"
AS_OF = date(2026, 12, 28)


def batch(batch_id: str, source: str, dataset: str, shop_name: str = SHOP, snapshot_date: str = ""):
    NetshopImportBatch.objects.create(
        id=batch_id, source=source, dataset=dataset, platform="京东", shop_name=shop_name, file_name="t.xlsx",
        file_size_bytes=1, file_hash=batch_id, raw_file_hash="h", content_hash="h", scope_key=batch_id,
        status="completed", snapshot_date=snapshot_date, created_at="2026-12-28T02:00:00.000Z",
        completed_at="2026-12-28T02:00:00.000Z")


def row(key: str, batch_id: str, source: str, dataset: str, shop_name: str = SHOP, **extra):
    NetshopRow.objects.create(
        source_row_key=key, source_row_hash=key, first_import_batch_id=batch_id, last_import_batch_id=batch_id,
        source_row_number=1, source=source, dataset=dataset, platform="京东", shop_name=shop_name,
        created_at="2026-12-28", updated_at="2026-12-28", **extra)


def sku(sku_id: str, spu_id: str, code: str | None, name: str = "", status: str = "上架", price: int | None = None):
    raw = {"商品状态": status}
    if code is not None:
        raw["SKU商家编码"] = code
    row(f"m-{sku_id}", "master", "jd_product_master", "product_master", sku_id=sku_id, spu_id=spu_id,
        product_name=name or sku_id, raw_json=raw, price_cents=price)


def ad(key: str, day: str, sku_id: str, spend: int, amount: int = 0, orders: int = 0, shop_name: str = SHOP):
    row(key, "ad", "jd_promotion", "ad", shop_name, business_date=day, sku_id=sku_id, spend_cents=spend,
        net_transaction_amount_cents=amount, net_orders=orders)


def bump_revision():
    NetshopDataRevision.objects.get_or_create(domain="netshop", defaults={"revision": 0, "source_digest": "0" * 64})
    NetshopDataRevision.objects.filter(domain="netshop").update(revision=F("revision") + 1, source_digest="1" * 64)


class JztAdviceFactsTests(TestCase):
    def setUp(self):
        batch("ad", "jd_promotion", "ad")
        batch("master", "jd_product_master", "product_master", snapshot_date="2026-12-28")

    def read(self) -> dict:
        bump_revision()
        return jzt_advice_facts.read_facts(SHOP, AS_OF)

    def test_rows_are_merged_by_product_inside_the_two_windows(self):
        sku("100", "P1", "A", name="切菜机 小号")
        sku("101", "P1", "B", name="切菜机 大号")
        sku("102", "P1", "--", name="停售款", status="下架")
        sku("200", "P2", "C")
        # 窗口是 11-14 至 12-13；近 7 天是 12-21 至 12-27。
        ad("a0", "2026-11-13", "100", 99_999, 99_999, 9)
        ad("a1", "2026-11-14", "100", 1_000, 5_000, 2)
        ad("a2", "2026-12-13", "101", 3_000, 7_000, 3)
        ad("a3", "2026-12-14", "100", 88_888, 88_888, 8)
        ad("a4", "2026-12-27", "101", 400)
        ad("a5", "2026-12-28", "101", 77_777)
        ad("b1", "2026-12-01", "200", 500, 800, 1)
        ad("other", "2026-12-01", "200", 500, 800, 1, shop_name="别的店")

        facts = self.read()

        self.assertEqual((facts["window"]["start"], facts["window"]["end"]), ("2026-11-14", "2026-12-13"))
        self.assertEqual((facts["recent"]["start"], facts["recent"]["end"]), ("2026-12-21", "2026-12-27"))
        first, second = facts["products"]
        self.assertEqual((first["spuId"], first["spendCents"], first["gmvCents"], first["orders"],
                          first["recentSpendCents"]), ("P1", 4_000, 12_000, 5, 400))
        # 名字取花费最多的规格；停售规格不参与货品编码。
        self.assertEqual((first["productName"], first["skuCount"], first["merchantCodes"], first["codeMissing"],
                          first["onSale"]), ("切菜机 大号", 3, ["A", "B"], False, True))
        self.assertEqual((second["spuId"], second["spendCents"]), ("P2", 500))
        self.assertEqual(facts["masterSnapshotDate"], "2026-12-28")
        self.assertEqual(len(facts["window"]["missingDays"]), 30 - 3)
        self.assertEqual(facts["recent"]["missingDays"][0], "2026-12-21")
        self.assertNotIn("2026-12-27", facts["recent"]["missingDays"])

    def test_spend_days_count_days_of_the_window_not_rows_or_recent_days(self):
        sku("100", "P1", "A")
        sku("101", "P1", "B")
        ad("a1", "2026-12-01", "100", 900)
        ad("a2", "2026-12-01", "101", 900)      # 同一天两个规格算一天。
        ad("a3", "2026-12-02", "101", 900)
        ad("a4", "2026-12-03", "101", 0, 500, 1)  # 没花钱的一天不算。
        ad("a5", "2026-12-27", "100", 900)      # 近 7 天不在汇总窗口里。

        (product,) = self.read()["products"]

        self.assertEqual(product["spendDays"], 2)

    def test_lowest_price_is_taken_from_specs_still_on_sale(self):
        sku("100", "P1", "A", price=209_900)
        sku("101", "P1", "B", price=259_900)
        sku("102", "P1", "C", price=9_900, status="下架")
        sku("200", "P2", "D")
        ad("a1", "2026-12-01", "100", 900)
        ad("a2", "2026-12-01", "200", 800)

        first, second = self.read()["products"]

        self.assertEqual((first["minPriceCents"], second["minPriceCents"]), (209_900, None))

    def test_days_fetched_the_next_day_are_counted_in_beijing_time(self):
        sku("100", "P1", "A")
        for index, (day, completed_at) in enumerate((
                ("2026-12-01", "2026-12-01T18:00:00.000Z"),   # 北京 12-02：第二天。
                ("2026-12-02", "2026-12-09T02:00:00.000Z"),   # 隔一周才取。
                ("2026-12-03", "2026-12-03T16:30:00.000Z"),   # 北京 12-04 凌晨：第二天。
                ("2026-12-04", "2026-12-05T16:30:00.000Z"),   # 北京 12-06：第三天。
                ("2026-12-27", "2026-12-28T02:00:00.000Z"),   # 不在 30 天窗口里。
        )):
            batch(f"d{index}", "jd_promotion", "ad")
            NetshopImportBatch.objects.filter(id=f"d{index}").update(completed_at=completed_at)
            row(f"x{index}", f"d{index}", "jd_promotion", "ad", business_date=day, sku_id="100", spend_cents=100)

        self.assertEqual(self.read()["nextDayDates"], 2)

    def test_unassigned_and_unmapped_spend_is_never_a_product(self):
        sku("100", "P1", "A")
        sku("300", "", "C")
        for number, sku_id in enumerate(("0", "-1", "", "999", "300")):
            ad(f"u{number}", "2026-12-01", sku_id, 100 + number, 1_000, 1)
        ad("u-recent", "2026-12-27", "0", 50)

        facts = self.read()

        self.assertEqual(facts["products"], [])
        self.assertEqual(facts["unassigned"], {
            "spendCents": 510, "gmvCents": 5_000, "orders": 5, "recentSpendCents": 50,
            "unmappedSkuCount": 2, "unmappedSpendCents": 207})

    def test_off_shelf_products_and_missing_codes_are_marked(self):
        sku("100", "P1", "A", status="下架")
        sku("101", "P1", "B", status="下架")
        sku("200", "P2", None)
        sku("201", "P2", "D")
        ad("a1", "2026-12-01", "100", 900)
        ad("a2", "2026-12-01", "200", 800)

        first, second = self.read()["products"]

        self.assertEqual((first["onSale"], first["merchantCodes"], first["codeMissing"]), (False, ["A", "B"], False))
        self.assertEqual((second["merchantCodes"], second["codeMissing"]), (["D"], True))

    def test_without_a_product_master_nothing_is_listed_by_sku(self):
        NetshopImportBatch.objects.filter(id="master").delete()
        ad("a1", "2026-12-01", "100", 900)

        facts = self.read()

        self.assertIsNone(facts["masterSnapshotDate"])
        self.assertEqual(facts["products"], [])
        self.assertEqual(facts["unassigned"]["spendCents"], 900)

    def test_a_changing_revision_is_refused(self):
        revisions = iter(["1", "2", "3", "4"])
        with patch("netshop.jzt_advice_facts._revision", lambda: next(revisions)):
            with self.assertRaises(jzt_advice_facts.NetshopApiError):
                jzt_advice_facts.read_facts(SHOP, AS_OF)

    def test_only_unrestricted_accounts_can_read_it(self):
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}):
            path = "/api/netshop/jzt-advice-facts?" + urlencode({"shopName": SHOP, "asOf": AS_OF.isoformat()})
            self.assertEqual(self.client.get(path).status_code, 401)
            for role, scope, status in (("viewer", None, 200), ("operator", {"warehouses": [], "channels": [], "platforms": ["京东"]}, 403),
                                        ("operator", None, 200)):
                response = self.client.get(path, headers=signed_headers(path, role=role, scope=scope))
                self.assertEqual(response.status_code, status, (role, scope, response.content))
            bad = "/api/netshop/jzt-advice-facts?" + urlencode({"shopName": SHOP})
            self.assertEqual(self.client.get(bad, headers=signed_headers(bad, role="admin")).status_code, 400)

    def test_jd_pop_shangjia_sku_field_is_extracted_and_dash_ignored(self):
        row("m-300", "master", "jd_product_master", "product_master", sku_id="300", spu_id="P3",
            product_name="切菜机", raw_json={"商家SKU": "ZG-GJ-801-005", "商品状态": "上架"}, price_cents=129900)
        row("m-301", "master", "jd_product_master", "product_master", sku_id="301", spu_id="P3",
            product_name="切菜机 未填码", raw_json={"商家SKU": "--", "商品状态": "上架"}, price_cents=139900)
        row("m-302", "master", "jd_product_master", "product_master", sku_id="302", spu_id="P4",
            product_name="净水器", raw_json={"商家SKU": "ZG-TM-RO-008", "SKU商家编码": "OLD-CODE", "商品状态": "上架"}, price_cents=199900)
        ad("a-300", "2026-12-01", "300", 1_000, 5_000, 1)
        ad("a-302", "2026-12-01", "302", 800, 4_000, 1)

        p3, p4 = self.read()["products"]
        self.assertEqual((p3["spuId"], p3["merchantCodes"], p3["codeMissing"]), ("P3", ["ZG-GJ-801-005"], True))
        self.assertEqual((p4["spuId"], p4["merchantCodes"], p4["codeMissing"]), ("P4", ["ZG-TM-RO-008"], False))
