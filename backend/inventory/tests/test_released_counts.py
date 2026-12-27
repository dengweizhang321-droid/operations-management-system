"""监控页放出几个、9 点消息一共报几个、对比命令说一共几个，三处对得上。"""
from __future__ import annotations

import copy
from io import StringIO
from pathlib import Path
import re
import tempfile
from unittest.mock import Mock, patch
import uuid

from django.core.management import call_command

from ai_assistant import schedule_monitor
from ai_assistant.test_schedule_monitor import bridge, sample
from inventory import arrivals, guangdong
from inventory.import_service import import_inventory_payload
from inventory.models import GuangdongMonitorItem, InventoryOperatingSettings
from inventory.tests.test_imports import stock_payload, stock_row
from inventory.warehouse_mapping import classify_warehouse
from sales.auth import Principal

from . import test_arrivals as flow
from .test_plan_supply import SupplyFixtures


def page_tool_fields():
    """9 点消息取数经过网页层，那里只带出清单里的字段。直接读那份清单。"""
    source = (Path(__file__).parents[3] / "lib/ai/page-data-tools.ts").read_text(encoding="utf-8")
    lists = [match for match in re.findall(r"items: boundedRecords\(result\.items, pageInput\.pageSize, \[(.*?)\]", source)
             if '"replenishmentRemainingQuantity"' in match]
    assert len(lists) == 1
    return re.findall(r'"(\w+)"', lists[0])


class ReleasedCountsAgreeTests(SupplyFixtures):
    CODES = ("OPEN", "OVERDUE", "ARRIVED", "DONE", "TODAY")

    def setUp(self):
        super().setUp()
        InventoryOperatingSettings.objects.filter(id=1).update(auto_replenishment=True)
        for code in self.CODES:
            for offset in range(-30, 0):
                self.ship(offset, 2, code=code)
            GuangdongMonitorItem.objects.create(
                product_code=code, lead_days_override=45, buffer_days_override=5, updated_by="x")
        # ARRIVED 到货当天也发了 3 件：库存只净增 37，监控算出还剩 3，到货核销认到 40。
        self.ship(-10, 3, code="ARRIVED")
        for offset in range(-10, 1):
            self.publish_all(offset, {"ARRIVED": 14 - 2 * offset if offset > -10 else 0})
        active = {"guangdong_health": {"active": True}}
        self.plan("open", 40, -5, code="OPEN", **active)
        self.plan("overdue", 40, -76, code="OVERDUE", **active)
        self.plan("arrived", 37, -10, code="ARRIVED", **active)
        self.plan("done", 40, -5, code="DONE", status="completed", **active)
        self.plan("today", 40, -76, code="TODAY", **active)
        arrivals.recalculate(flow.OPERATOR, start=True)
        arrivals.set_received(flow.OPERATOR, "today", 40, self.today, "到了", None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)

    def publish_all(self, offset, quantities):
        """五个货品同一份库存；没点名的按“发多少少多少”算，今天剩 5 件。"""
        snapshot = self.at(offset).isoformat()
        mapping = classify_warehouse("广东仓")
        rows = []
        for number, code in enumerate(self.CODES, 2):
            available = quantities.get(code, 5 - 2 * offset)
            row = stock_row(code, number, warehouse="广东仓", available=available)
            row.update(warehouseType=mapping.warehouse_type, warehouseCategory=mapping.category,
                       includeInInventory=mapping.include_in_inventory, onHandQuantity=available,
                       lockedQuantity=0, snapshotDate=snapshot)
            rows.append(row)
        payload = stock_payload(*rows, raw_seed=uuid.uuid4().hex)
        payload["snapshotDate"] = snapshot
        payload["totals"]["sourceExportedAt"] = f"{snapshot}T00:30:00+08:00"
        import_inventory_payload(payload, "arrival@example.invalid")

    def message_alerts(self, items):
        """监控页的行按网页层清单裁过之后，走 9 点消息的取数和筛选。"""
        fields = page_tool_fields()
        rows = [{key: row[key] for key in fields if key in row} for row in copy.deepcopy(items)]
        fresh, data = sample(count=len(rows))
        data["items"] = rows
        data["distribution"] = [{"risk": risk, "itemCount": sum(row["risk"] == risk for row in rows)}
                                for risk in sorted(schedule_monitor.RISKS)]
        names = [{"name": "get_data_freshness"}, {"name": "get_inventory_page_data"}]
        with patch.object(schedule_monitor.transport, "catalog", return_value=names), \
                patch.object(schedule_monitor.transport, "execute_tool", side_effect=bridge(fresh, data)):
            facts = schedule_monitor.collect(
                Principal("fixture@example.invalid", "Fixture", "analyst", None), "run",
                fresh["currentBusinessDate"], Mock())
        return {row["productCode"] for row in schedule_monitor.alerts(facts)}

    def test_the_page_the_message_and_the_compare_command_count_the_same(self):
        items = guangdong.monitor(flow.OPERATOR, {})["items"]
        released = {row["productCode"] for row in items if row["replenishmentReleased"]}
        # 三个都缺货。用户不同意“货到齐也放出”而撤掉那个提交时，ARRIVED 不在里面。
        self.assertLessEqual({"OVERDUE", "DONE"}, released)
        self.assertLessEqual(released, {"OVERDUE", "DONE", "ARRIVED"})
        alerts = self.message_alerts(items)
        self.assertEqual(alerts, released)
        output = StringIO()
        call_command("compare_plan_supply", out=str(self.out), stdout=output)
        self.assertIn(f"改后每天 9 点的消息一共会报 {len(alerts)} 个", output.getvalue())
