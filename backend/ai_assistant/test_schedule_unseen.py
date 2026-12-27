"""9 点广东仓监控消息：已填到货、库存可能还没加上独立段。"""
import json
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from . import dingtalk_schedules as schedules, dingtalk_settings, schedule_monitor as monitor
from . import test_dingtalk_schedules as fixture, test_schedule_monitor as base

NOTHING = {"total": 0, "dueCount": 0, "items": []}


def _unseen_item(code="DEMO-01", name="切肉机", qty=300, avail=100, note="12-20 填了 300 件，可用还是 100，先核对再补货"):
    return {
        "productCode": code,
        "productName": name,
        "specification": "规格",
        "warehouse": "广东仓",
        "risk": "healthy",
        "autoRisk": "urgent",
        "riskSource": "备货跟进",
        "riskReason": "已填到货、库存可能还没加上",
        "availableQuantity": avail,
        "inTransitQuantity": 0,
        "turnoverDays": 10.0,
        "inventoryAgeDays": 20,
        "leadDays": 30,
        "bufferDays": 7,
        "outbound30dQuantity": 300,
        "statusTag": "跟进",
        "statusTagCode": "followup",
        "replenished": True,
        "unseenArrivalQuantity": qty,
        "unseenArrivalStatus": "overdue",
        "unseenArrivalPlainNote": "12-20 填了到货 300 件，过了 3 天库存仍没加上，已不算在途，先核对再补货",
        "unseenArrivalGroupNote": note,
    }


class UnseenMonitorSectionTests(SimpleTestCase):
    def test_five_item_cap_and_shrink_before_alerts(self):
        fresh, data = base.sample(count=2)
        extra = [_unseen_item(code=f"U-{i}", name=f"货品{i}") for i in range(1, 8)]
        data["items"].extend(extra)
        data["metrics"]["itemCount"] = len(data["items"])
        data["metrics"]["availableQuantity"] = sum(r["availableQuantity"] or 0 for r in data["items"])
        data["pagination"]["total"] = len(data["items"])
        for group in data["distribution"]:
            group["itemCount"] = sum(r["risk"] == group["risk"] for r in data["items"])
        facts = base.MonitorContractTests.collect(self, fresh, data)
        self.assertEqual(len(monitor.unseen_arrivals(facts)), 7)
        section = monitor.render_unseen(facts, 2800)
        lines = section.splitlines()
        self.assertEqual(lines[0], "已填到货、库存可能还没加上：7 个（没算进上面的缺货）")
        self.assertEqual(lines[-1], "还有 2 个，见广东仓监控页")
        self.assertEqual(len([l for l in lines if l[0].isdigit()]), 5)

        # 超长时先缩 unseen 段，绝不挤掉缺货预警
        alerts_text = "警" * 2700
        combined = monitor.with_extras(alerts_text, facts, NOTHING)
        self.assertTrue(combined.startswith(alerts_text))
        self.assertLessEqual(len(combined), monitor.MAX_CONTENT_LENGTH)

    def test_shortage_row_keeps_plain_note_inline(self):
        fresh, data = base.sample(count=1)
        data["items"][0].update(
            unseenArrivalQuantity=10,
            unseenArrivalStatus="overdue",
            unseenArrivalPlainNote="12-20 填的到货里，有 10 件过了 3 天库存仍没加上，已不算在途，先核对再补货",
            unseenArrivalGroupNote="12-20 填的到货里有 10 件，可用还是 0，先核对再补货",
        )
        facts = base.MonitorContractTests.collect(self, fresh, data)
        self.assertEqual(monitor.unseen_arrivals(facts), [])
        rendered = monitor.render(facts, base.analysis(facts))
        self.assertIn("   12-20 填的到货里，有 10 件过了 3 天库存仍没加上，已不算在途，先核对再补货", rendered)


class UnseenScheduleDeliveryTests(TestCase):
    user = fixture.DingTalkScheduleTests.user
    setUp = base.SchedulePilotTests.setUp
    prepare = base.SchedulePilotTests.prepare

    def _run(self, items, late_payload):
        _task, run = self.prepare(modelId=self.model.id, executionMode="guangdong_monitor")
        fresh, data = base.sample(count=0)
        data["items"] = items
        data["metrics"]["itemCount"] = len(items)
        data["metrics"]["availableQuantity"] = sum(r["availableQuantity"] or 0 for r in items)
        data["pagination"]["total"] = len(items)
        data["pagination"]["totalPages"] = 1 if items else 0
        for group in data["distribution"]:
            group["itemCount"] = sum(r["risk"] == group["risk"] for r in items)

        def edge(action, body, principal):
            if action == "authorize_background":
                return fixture.background()
            if action == "catalog":
                return {"entries": [{"name": "get_data_freshness"}, {"name": "get_inventory_page_data"}]}
            return base.bridge(fresh, data)(body["name"], body["arguments"])

        def answer(body, *args, **kw):
            return {"reply": base.analysis(kw["scheduled_analysis"]["facts"])}

        sender = Mock(side_effect=fixture.accepted_delivery)
        with patch("ai_assistant.transport.edge", side_effect=edge), \
                patch.object(schedules.chat, "answer", side_effect=answer) as paid, \
                patch.object(monitor, "collect_late", return_value=late_payload):
            schedules.step(lambda: dingtalk_settings.effective(self.config), sender)
        run.refresh_from_db()
        return run, paid.call_count, sender.call_count

    def test_only_unseen_section_sends_without_calling_model(self):
        run, called, sent = self._run([_unseen_item()], NOTHING)
        self.assertEqual((run.status, run.analysis_status, called, sent), ("sent", "not_required", 0, 1))
        self.assertTrue(run.content_text.startswith("已填到货、库存可能还没加上：1 个\n"))
        self.assertNotIn("没算进上面的缺货", run.content_text)
        self.assertIn("1. DEMO-01 切肉机：12-20 填了 300 件，可用还是 100，先核对再补货", run.content_text)

    def test_none_at_all_sends_nothing(self):
        run, called, sent = self._run([], NOTHING)
        self.assertEqual((run.status, run.error_code, called, sent), ("denied", "schedule_no_alerts", 0, 0))
