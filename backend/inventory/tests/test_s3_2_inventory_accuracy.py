"""S3-2 后端与 API 契约单元测试：
1. BI 晨会舱广东仓异常移除前 20 条硬截断，使用安全上限 GD_ABNORMAL_LIMIT = 500；
2. 库龄分析将缺库龄（available > 0 且 inventory_age_days=None）独立归类为 missing_age（待补库龄），不再混入 healthy；
3. 京东自营趋势 trend(filters) 将 shopName / networkType 下推至 DB 层，固定日期上界与稳定排序，显式披露 truncated，且同日多批次不重复累加。
"""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
import json
import uuid
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from inventory import bi_projection, jd_self_operated
from inventory.import_service import import_inventory_payload
from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact
from inventory.models import InventoryStockLine, InventoryWriteAuthority
from inventory.query import AGE_STATUSES, inventory_age_analysis
from inventory.tests.test_imports import stock_payload, stock_row
from sales.auth import Principal
from sales.tests.factories import TEST_SECRET, signed_headers

PRINCIPAL = Principal("admin@example.test", "Admin", "admin", None)


class BiProjectionGuangdongLimitTests(TestCase):
    def _make_gd_rows(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        risk_specs = [
            ("no_stock", "无库存", 6),
            ("urgent", "紧急补货", 6),
            ("warning", "补货预警", 6),
            ("unknown", "积压风险", 6),
            ("stale", "低周转", 6),
            ("healthy", "库存健康", 4),
        ]
        idx = 1
        for risk, label, count in risk_specs:
            for _ in range(count):
                rows.append(
                    {
                        "productCode": f"GD-{idx:03d}",
                        "productName": f"广东仓测试货品{idx:03d}",
                        "availableQuantity": 0 if risk == "no_stock" else 10,
                        "turnoverDays": None if risk in {"no_stock", "unknown"} else 25.0,
                        "leadDays": 15,
                        "bufferDays": 7,
                        "risk": risk,
                        "riskLabel": label,
                        "riskReasons": [label],
                        "unseenArrivalPlainNote": None,
                    }
                )
                idx += 1
        return rows

    def test_projection_returns_all_guangdong_anomalies_above_20_without_false_truncation(self) -> None:
        gd_rows = self._make_gd_rows()
        watched = [type("W", (), {"active": True})() for _ in gd_rows]
        latest = type("Batch", (), {"snapshot_date": date(2026, 9, 10)})()
        settings = {"autoReplenishment": True, "inventoryAlert": True}

        with (
            patch.object(bi_projection, "_overview_items", return_value=(latest, [], settings, date(2026, 8, 12), date(2026, 9, 10), "sales:1/erp:2")),
            patch.object(bi_projection, "_sales_revision", return_value="sales:1/erp:2"),
            patch.object(bi_projection, "_bounded_items", return_value=watched),
            patch.object(bi_projection, "_project_items", return_value=(list(gd_rows), latest)),
        ):
            payload = bi_projection.projection(PRINCIPAL)

        gd = payload["guangdong"]
        self.assertEqual(bi_projection.GD_ABNORMAL_LIMIT, 500)
        self.assertEqual(gd["total"], 34)
        self.assertEqual(gd["anomalyCount"], 30)
        self.assertEqual(gd["returned"], 30)
        self.assertEqual(len(gd["items"]), 30)
        self.assertFalse(gd["truncated"])
        self.assertEqual(gd["watchCount"], 34)
        self.assertEqual(gd["snapshotDate"], "2026-09-10")

        by_risk = Counter(item["risk"] for item in gd["items"])
        for risk in ("no_stock", "urgent", "warning", "unknown", "stale"):
            self.assertEqual(gd["counts"][risk], 6)
            self.assertEqual(by_risk[risk], gd["counts"][risk])
        self.assertEqual(gd["counts"]["healthy"], 4)
        self.assertEqual(by_risk["healthy"], 0)

    def test_projection_bounds_risk_reasons_length_and_count(self) -> None:
        long_reason = "原" * 200
        row = {
            "productCode": "GD-LONG",
            "productName": "超长原因测试",
            "availableQuantity": 0,
            "turnoverDays": None,
            "leadDays": 15,
            "bufferDays": 7,
            "risk": "no_stock",
            "riskLabel": "无库存",
            "riskReasons": [long_reason, "原因2", "原因3", "原因4", "原因5"],
            "unseenArrivalPlainNote": None,
        }
        watched = [type("W", (), {"active": True})()]
        latest = type("Batch", (), {"snapshot_date": date(2026, 9, 10)})()
        settings = {"autoReplenishment": True, "inventoryAlert": True}
        with (
            patch.object(bi_projection, "_overview_items", return_value=(latest, [], settings, date(2026, 8, 12), date(2026, 9, 10), "sales:1/erp:2")),
            patch.object(bi_projection, "_sales_revision", return_value="sales:1/erp:2"),
            patch.object(bi_projection, "_bounded_items", return_value=watched),
            patch.object(bi_projection, "_project_items", return_value=([row], latest)),
        ):
            payload = bi_projection.projection(PRINCIPAL)
        reasons = payload["guangdong"]["items"][0]["riskReasons"]
        self.assertEqual(len(reasons), 3)
        self.assertEqual(len(reasons[0]), 120)
        self.assertEqual(reasons[1:], ["原因2", "原因3"])

    def test_projection_marks_truncated_when_exceeding_gd_abnormal_limit(self) -> None:
        gd_rows = self._make_gd_rows()
        watched = [type("W", (), {"active": True})() for _ in gd_rows]
        latest = type("Batch", (), {"snapshot_date": date(2026, 9, 10)})()
        settings = {"autoReplenishment": True, "inventoryAlert": True}

        with (
            patch.object(bi_projection, "GD_ABNORMAL_LIMIT", 10),
            patch.object(bi_projection, "_overview_items", return_value=(latest, [], settings, date(2026, 8, 12), date(2026, 9, 10), "sales:1/erp:2")),
            patch.object(bi_projection, "_sales_revision", return_value="sales:1/erp:2"),
            patch.object(bi_projection, "_bounded_items", return_value=watched),
            patch.object(bi_projection, "_project_items", return_value=(list(gd_rows), latest)),
        ):
            payload = bi_projection.projection(PRINCIPAL)

        gd = payload["guangdong"]
        self.assertEqual(gd["total"], 34)
        self.assertEqual(gd["anomalyCount"], 30)
        self.assertEqual(gd["returned"], 10)
        self.assertEqual(len(gd["items"]), 10)
        self.assertTrue(gd["truncated"])
        # counts 仍为全量统计
        self.assertEqual(gd["counts"]["no_stock"], 6)
        self.assertEqual(gd["counts"]["stale"], 6)
        # 排序靠前的风险优先返回（6 条 no_stock + 4 条 urgent）
        returned_counts = Counter(item["risk"] for item in gd["items"])
        self.assertEqual(returned_counts["no_stock"], 6)
        self.assertEqual(returned_counts["urgent"], 4)


class InventoryAgeMissingAgeStatusTests(TestCase):
    def setUp(self) -> None:
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.uuid4(),
            cutover_id="s3-2-age",
            migration_verify_run_id="inventory-apply-" + "2" * 32,
            activated_at=timezone.now(),
        )
        rows = []
        specs = [
            ("AGE-STAGNANT", 100, 0, 10),
            ("AGE-SLOW", 70, 2, 10),
            ("AGE-AGED", 100, 10, 10),
            ("AGE-MISSING", None, None, 15),
            ("AGE-HEALTHY", 25, 12, 10),
            ("AGE-NOSTOCK", None, None, 0),
        ]
        for idx, (code, age, sales, available) in enumerate(specs, start=2):
            row = stock_row(code, idx, available=available)
            row.update(inventoryAgeDays=age, sales30dQuantity=sales or 0)
            rows.append(row)
        import_inventory_payload(stock_payload(*rows), "admin@example.test")
        # 确认数据库中确实写入了 NULL 库龄
        InventoryStockLine.objects.filter(product_code__in=["AGE-MISSING", "AGE-NOSTOCK"]).update(
            inventory_age_days=None,
            sales_30d_quantity=None,
        )

    def test_missing_age_is_distinct_from_healthy_and_excluded_from_cleanup(self) -> None:
        self.assertEqual(AGE_STATUSES, ("healthy", "missing_age", "aged", "slow", "stagnant", "no_stock"))
        full = inventory_age_analysis({"page": 1, "pageSize": 50})
        self.assertEqual(full["filters"]["statuses"], ["healthy", "missing_age", "aged", "slow", "stagnant", "no_stock"])

        # 验证排序顺序：stagnant -> slow -> aged -> missing_age -> healthy -> no_stock
        self.assertEqual(
            [(item["productCode"], item["status"], item["statusLabel"]) for item in full["items"]],
            [
                ("AGE-STAGNANT", "stagnant", "滞销清理"),
                ("AGE-SLOW", "slow", "低动销"),
                ("AGE-AGED", "aged", "高库龄"),
                ("AGE-MISSING", "missing_age", "待补库龄"),
                ("AGE-HEALTHY", "healthy", "库龄健康"),
                ("AGE-NOSTOCK", "no_stock", "无可用库存"),
            ],
        )
        missing_item = next(item for item in full["items"] if item["productCode"] == "AGE-MISSING")
        self.assertEqual(missing_item["recommendation"], "当前报表未提供库龄，暂不参与库龄预警。")

        # cleanupCount 仅统计 stagnant/slow/aged，不计入 missing_age
        self.assertEqual(full["metrics"]["cleanupCount"], 3)
        self.assertEqual(full["coverage"]["unagedStockCount"], 1)
        self.assertEqual(full["coverage"]["unagedQuantity"], 15)

        # 按 healthy 筛选绝不包含缺库龄记录
        only_healthy = inventory_age_analysis({"page": 1, "pageSize": 50, "statuses": ["healthy"]})
        self.assertEqual([item["productCode"] for item in only_healthy["items"]], ["AGE-HEALTHY"])
        self.assertEqual(only_healthy["coverage"]["unagedStockCount"], 0)

        # 按 missing_age 筛选精确返回待补库龄记录，且 cleanupCount 为 0
        only_missing = inventory_age_analysis({"page": 1, "pageSize": 50, "statuses": ["missing_age"]})
        self.assertEqual([item["productCode"] for item in only_missing["items"]], ["AGE-MISSING"])
        self.assertEqual(only_missing["metrics"]["cleanupCount"], 0)
        self.assertEqual(only_missing["coverage"]["unagedStockCount"], 1)
        self.assertEqual(only_missing["coverage"]["unagedQuantity"], 15)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_age_analysis_view_accepts_missing_age_and_all_six_statuses(self) -> None:
        url_healthy = "/api/inventory/age-analysis?status=healthy"
        resp_healthy = self.client.get(url_healthy, headers=signed_headers(url_healthy))
        self.assertEqual(resp_healthy.status_code, 200, resp_healthy.content)
        data_healthy = json.loads(resp_healthy.content)
        self.assertEqual([row["productCode"] for row in data_healthy["items"]], ["AGE-HEALTHY"])

        url_missing = "/api/inventory/age-analysis?status=missing_age"
        resp_missing = self.client.get(url_missing, headers=signed_headers(url_missing))
        self.assertEqual(resp_missing.status_code, 200, resp_missing.content)
        data_missing = json.loads(resp_missing.content)
        self.assertEqual([row["productCode"] for row in data_missing["items"]], ["AGE-MISSING"])

        url_all_six = "/api/inventory/age-analysis?status=healthy&status=missing_age&status=aged&status=slow&status=stagnant&status=no_stock"
        resp_all_six = self.client.get(url_all_six, headers=signed_headers(url_all_six))
        self.assertEqual(resp_all_six.status_code, 200, resp_all_six.content)
        self.assertEqual(json.loads(resp_all_six.content)["pagination"]["total"], 6)

        url_bad = "/api/inventory/age-analysis?status=invalid_status"
        resp_bad = self.client.get(url_bad, headers=signed_headers(url_bad))
        self.assertEqual(resp_bad.status_code, 400)


class JdSelfOperatedTrendFilterPushdownTests(TestCase):
    def setUp(self) -> None:
        self.dept = JdLogisticsDepartment.objects.create(
            id=jd_self_operated.department_id("sup-trend"),
            name="测试自营供应商",
            business_unit_code=jd_self_operated.department_id("sup-trend"),
            updated_by="admin@example.test",
        )
        self.day1 = date(2026, 9, 1)
        self.day2 = date(2026, 9, 2)
        self.day3 = date(2026, 9, 3)

        # day1 有两批：旧批 scope_revision=1（模拟同日遗留旧批），新批 scope_revision=2
        self.batch_day1_old = self._make_batch(self.day1, scope_revision=1, avail=999, out1d=99)
        self.batch_day1 = self._make_batch(self.day1, scope_revision=2, avail=500, out1d=50)
        self.batch_day2 = self._make_batch(self.day2, scope_revision=3, avail=600, out1d=60)
        self.batch_day3 = self._make_batch(self.day3, scope_revision=4, avail=700, out1d=70)
        # 未来日期孤立事实（其对应批次不是 imported，确保 business_date__lte=latest 与 batch_id__in 过滤掉）
        self.batch_future_dup = self._make_batch(
            self.day3 + timedelta(days=5), scope_revision=5, avail=888, out1d=88, status="duplicate"
        )

        # 同日旧批次遗留一行目标店事实（若未按最新 batch 过滤会重复累加）
        self._make_fact(
            self.batch_day1_old,
            self.day1,
            fact_id="0000-old-batch-target",
            shop_name="目标自营店",
            network_type="自营大件",
            warehouse_name="广州",
            goods_code="SKU-T1",
            available=999,
            outbound_1d=99,
        )

        # 先写入 12 行其他店铺（id 字典序更靠前），用于在 TREND_ROW_LIMIT=5 时验证不会被挤出截断窗口
        for idx in range(12):
            day = [self.day1, self.day2, self.day3][idx % 3]
            batch = {self.day1: self.batch_day1, self.day2: self.batch_day2, self.day3: self.batch_day3}[day]
            self._make_fact(
                batch,
                day,
                fact_id=f"0001-other-{idx:02d}",
                shop_name="其他店铺A",
                network_type="自营中小件",
                warehouse_name="北京",
                goods_code=f"SKU-O{idx}",
                available=100,
                outbound_1d=10,
            )

        # 再写入目标店（id 字典序靠后）：
        # day1: 目标自营店 + 自营大件 (avail=20, out1d=3) & 目标自营店 + 自营中小件 (avail=5, out1d=1)
        # day2: 目标自营店 + 自营大件 (avail=30, out1d=4)
        # day3: 目标自营店 + 自营大件 (avail=40, out1d=5)
        self._make_fact(
            self.batch_day1,
            self.day1,
            fact_id="9999-target-d1-large",
            shop_name="目标自营店",
            network_type="自营大件",
            warehouse_name="广州",
            goods_code="SKU-T1",
            available=20,
            outbound_1d=3,
        )
        self._make_fact(
            self.batch_day1,
            self.day1,
            fact_id="9999-target-d1-small",
            shop_name="目标自营店",
            network_type="自营中小件",
            warehouse_name="上海",
            goods_code="SKU-T2",
            available=5,
            outbound_1d=1,
        )
        self._make_fact(
            self.batch_day2,
            self.day2,
            fact_id="9999-target-d2-large",
            shop_name="目标自营店",
            network_type="自营大件",
            warehouse_name="广州",
            goods_code="SKU-T1",
            available=30,
            outbound_1d=4,
        )
        self._make_fact(
            self.batch_day3,
            self.day3,
            fact_id="9999-target-d3-large",
            shop_name="目标自营店",
            network_type="自营大件",
            warehouse_name="广州",
            goods_code="SKU-T1",
            available=40,
            outbound_1d=5,
        )
        # 未来日期脏数据行
        self._make_fact(
            self.batch_future_dup,
            self.day3 + timedelta(days=5),
            fact_id="9999-target-future",
            shop_name="目标自营店",
            network_type="自营大件",
            warehouse_name="广州",
            goods_code="SKU-T1",
            available=888,
            outbound_1d=88,
        )

    def _make_batch(self, day: date, *, scope_revision: int, avail: int, out1d: int, status: str = "imported") -> JdLogisticsBatch:
        return JdLogisticsBatch.objects.create(
            id=uuid.uuid4().hex,
            department=self.dept,
            source_kind=jd_self_operated.KIND,
            range_start=day,
            range_end=day + timedelta(days=1),
            raw_file_hash=f"{scope_revision:064d}",
            content_hash=f"{scope_revision:064x}",
            file_name=f"selfop-{day.isoformat()}-{scope_revision}.xlsx",
            row_count=1,
            status=status,
            scope_revision=scope_revision,
            origin="manual",
            identity_evidence={"totals": {"availableQuantity": avail, "outbound1dQuantity": out1d}},
            source_as_of=day.isoformat(),
            actor="admin@example.test",
        )

    def _make_fact(
        self,
        batch: JdLogisticsBatch,
        day: date,
        *,
        fact_id: str,
        shop_name: str,
        network_type: str,
        warehouse_name: str,
        goods_code: str,
        available: int | None,
        outbound_1d: int | None,
        omit_keys: bool = False,
    ) -> JdLogisticsFact:
        data: dict[str, object] = {
            "shopName": shop_name,
            "networkType": network_type,
            "warehouseName": warehouse_name,
            "goodsCode": goods_code,
        }
        if not omit_keys:
            data["availableQuantity"] = available
            data["outbound1dQuantity"] = outbound_1d
        return JdLogisticsFact.objects.create(
            id=fact_id,
            department=self.dept,
            batch=batch,
            source_kind=jd_self_operated.KIND,
            business_date=day,
            warehouse_key="name:" + warehouse_name,
            goods_code=goods_code,
            goods_code_kind="jd_sku",
            row_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            occurrence=1,
            data=data,
        )

    def test_shop_and_network_filters_aggregate_in_db_without_truncation(self) -> None:
        by_shop = jd_self_operated.trend({"departmentId": self.dept.id, "shopName": "目标自营店"})
        by_shop_and_net = jd_self_operated.trend(
            {"departmentId": self.dept.id, "shopName": "目标自营店", "networkType": "自营大件"}
        )

        self.assertFalse(by_shop["truncated"])
        self.assertEqual(
            by_shop["points"],
            [
                {"date": "2026-09-01", "availableQuantity": 25, "outbound1dQuantity": 4},
                {"date": "2026-09-02", "availableQuantity": 30, "outbound1dQuantity": 4},
                {"date": "2026-09-03", "availableQuantity": 40, "outbound1dQuantity": 5},
            ],
        )

        self.assertFalse(by_shop_and_net["truncated"])
        self.assertEqual(
            by_shop_and_net["points"],
            [
                {"date": "2026-09-01", "availableQuantity": 20, "outbound1dQuantity": 3},
                {"date": "2026-09-02", "availableQuantity": 30, "outbound1dQuantity": 4},
                {"date": "2026-09-03", "availableQuantity": 40, "outbound1dQuantity": 5},
            ],
        )

    def test_db_group_by_preserves_none_zero_negative_and_missing_key_semantics(self) -> None:
        # day4: 全 None -> 返回 None（绝不伪零）
        day4 = date(2026, 9, 4)
        b4 = self._make_batch(day4, scope_revision=10, avail=0, out1d=0)
        self._make_fact(b4, day4, fact_id="edge-d4-1", shop_name="边缘店", network_type="自营大件", warehouse_name="广州", goods_code="SKU-E1", available=None, outbound_1d=None)
        self._make_fact(b4, day4, fact_id="edge-d4-2", shop_name="边缘店", network_type="自营大件", warehouse_name="北京", goods_code="SKU-E2", available=None, outbound_1d=None)

        # day5: 缺键 -> 返回 None（绝不伪零）
        day5 = date(2026, 9, 5)
        b5 = self._make_batch(day5, scope_revision=11, avail=0, out1d=0)
        self._make_fact(b5, day5, fact_id="edge-d5-1", shop_name="边缘店", network_type="自营大件", warehouse_name="广州", goods_code="SKU-E1", available=None, outbound_1d=None, omit_keys=True)

        # day6: 真实 0 + None 混合 -> 返回 0（绝不丢失真实 0）
        day6 = date(2026, 9, 6)
        b6 = self._make_batch(day6, scope_revision=12, avail=0, out1d=0)
        self._make_fact(b6, day6, fact_id="edge-d6-1", shop_name="边缘店", network_type="自营大件", warehouse_name="广州", goods_code="SKU-E1", available=0, outbound_1d=0)
        self._make_fact(b6, day6, fact_id="edge-d6-2", shop_name="边缘店", network_type="自营大件", warehouse_name="北京", goods_code="SKU-E2", available=None, outbound_1d=None)

        # day7: 正数 + 负数 + None 混合 -> 20 + (-5) = 15；outbound 仅 -2 + None = -2
        day7 = date(2026, 9, 7)
        b7 = self._make_batch(day7, scope_revision=13, avail=15, out1d=-2)
        self._make_fact(b7, day7, fact_id="edge-d7-1", shop_name="边缘店", network_type="自营大件", warehouse_name="广州", goods_code="SKU-E1", available=20, outbound_1d=-2)
        self._make_fact(b7, day7, fact_id="edge-d7-2", shop_name="边缘店", network_type="自营大件", warehouse_name="北京", goods_code="SKU-E2", available=-5, outbound_1d=None)
        self._make_fact(b7, day7, fact_id="edge-d7-3", shop_name="边缘店", network_type="自营大件", warehouse_name="上海", goods_code="SKU-E3", available=None, outbound_1d=None)

        result = jd_self_operated.trend({"departmentId": self.dept.id, "shopName": "边缘店", "networkType": "自营大件"})
        self.assertFalse(result["truncated"])
        self.assertEqual(
            result["points"],
            [
                {"date": "2026-09-04", "availableQuantity": None, "outbound1dQuantity": None},
                {"date": "2026-09-05", "availableQuantity": None, "outbound1dQuantity": None},
                {"date": "2026-09-06", "availableQuantity": 0, "outbound1dQuantity": 0},
                {"date": "2026-09-07", "availableQuantity": 15, "outbound1dQuantity": -2},
            ],
        )

    def test_unfiltered_trend_returns_latest_batch_totals_and_not_truncated(self) -> None:
        result = jd_self_operated.trend({"departmentId": self.dept.id})
        self.assertFalse(result["truncated"])
        self.assertEqual(
            result["points"],
            [
                {"date": "2026-09-01", "availableQuantity": 500, "outbound1dQuantity": 50},
                {"date": "2026-09-02", "availableQuantity": 600, "outbound1dQuantity": 60},
                {"date": "2026-09-03", "availableQuantity": 700, "outbound1dQuantity": 70},
            ],
        )
