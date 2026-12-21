from __future__ import annotations

from django.test import SimpleTestCase

from netshop.errors import NetshopApiError
from netshop.import_service import (
    NETSHOP_SCHEMA_VERSION,
    SOURCE_DATASETS,
    SUPPORTED_SOURCES,
    validate_import_payload,
)

# source -> (dataset, row overrides) for the five third-batch daily sources.
BATCH3 = {
    "jd_cs_reception": ("cs_reception_daily", {"productCode": "店铺合计", "productName": "店铺合计", "warehouseType": "店铺合计"}),
    "jd_cs_promoted_orders": ("cs_promoted_order_daily", {"productCode": "3718440010061276", "skuId": "10128148518128", "warehouseType": "已出库"}),
    "jd_cs_recommended_orders": ("cs_recommended_order_daily", {"productCode": "3718407006069994", "skuId": "10032142914989", "warehouseType": "2"}),
    "jd_rank_locate": ("rank_locate_daily", {"productCode": "切片机", "skuId": "10205027335550"}),
    "jd_hot_keywords": ("hot_keywords_daily", {"productCode": "洗碗机", "spuId": "commercial-dishwasher", "warehouseType": "热搜榜"}),
}


def _row(source: str, dataset: str, business_date: str, key: str, overrides: dict[str, str]) -> dict[str, object]:
    row: dict[str, object] = {
        "sourceRowNumber": 2,
        "sourceRowKey": key,
        "sourceRowHash": "a" * 64,
        "source": source,
        "dataset": dataset,
        "platform": "京东",
        "shopName": "志高商用设备旗舰店",
        "businessDate": business_date,
        "snapshotDate": "",
        "productCode": "",
        "productName": "",
        "skuId": "",
        "spuId": "",
        "warehouseType": "",
        "metrics": {"quantity": 1},
        "raw": {"日期": business_date},
    }
    row.update(overrides)
    return row


def _payload(source: str, rows: list[dict[str, object]], start: str = "2026-12-20", end: str = "2026-12-20") -> dict[str, object]:
    dataset = BATCH3[source][0]
    return {
        "schemaVersion": NETSHOP_SCHEMA_VERSION,
        "disposition": "prepared",
        "fileName": f"{source}.csv",
        "fileSizeBytes": 100,
        "rawFileHash": "b" * 64,
        "source": source,
        "dataset": dataset,
        "platform": "京东",
        "shopName": "志高商用设备旗舰店",
        "sheetName": "csv",
        "note": "",
        "snapshotDate": "",
        "startDate": start,
        "endDate": end,
        "rows": rows,
        "warnings": [],
        "parserTotals": {},
        "imagePersistence": {},
    }


class Batch3ImportSourceTests(SimpleTestCase):
    def test_sources_and_datasets_are_registered_one_to_one(self) -> None:
        for source, (dataset, _overrides) in BATCH3.items():
            self.assertIn(source, SUPPORTED_SOURCES)
            self.assertEqual(SOURCE_DATASETS[source], frozenset({dataset}))

    def test_each_new_source_accepts_a_daily_prepared_payload(self) -> None:
        for source, (dataset, overrides) in BATCH3.items():
            with self.subTest(source=source):
                payload = _payload(source, [_row(source, dataset, "2026-12-20", '["k"]', overrides)])
                result = validate_import_payload(payload)
                self.assertEqual(result["source"], source)
                self.assertEqual(result["dataset"], dataset)
                self.assertEqual(result["rows"][0]["businessDate"], "2026-12-20")  # type: ignore[index]

    def test_daily_rows_need_a_business_date_and_must_stay_inside_the_target_range(self) -> None:
        for source, (dataset, overrides) in BATCH3.items():
            with self.subTest(source=source):
                with self.assertRaises(NetshopApiError):
                    validate_import_payload(_payload(source, [_row(source, dataset, "", '["k"]', overrides)]))
                with self.assertRaises(NetshopApiError):
                    validate_import_payload(_payload(source, [_row(source, dataset, "2026-12-21", '["k"]', overrides)]))

    def test_a_dataset_that_belongs_to_another_source_is_rejected(self) -> None:
        payload = _payload("jd_rank_locate", [_row("jd_rank_locate", "rank_locate_daily", "2026-12-20", '["k"]', {})])
        payload["dataset"] = "hot_keywords_daily"
        with self.assertRaises(NetshopApiError):
            validate_import_payload(payload)

    def test_duplicate_row_identity_is_rejected(self) -> None:
        source = "jd_cs_promoted_orders"
        dataset, overrides = BATCH3[source]
        rows = [_row(source, dataset, "2026-12-20", '["same"]', overrides) for _ in range(2)]
        with self.assertRaises(NetshopApiError):
            validate_import_payload(_payload(source, rows))
