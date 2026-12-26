"""广东仓监控消息里的晚到计划段。"""
import json
import re
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase
from sales.auth import Principal

from . import dingtalk_schedules as schedules, dingtalk_settings, schedule_monitor as monitor
from . import test_dingtalk_schedules as fixture, test_schedule_monitor as base
from .policy import AiError

NOTHING = {"total": 0, "dueCount": 0, "items": []}


def item(number=1, **values):
    return {"planId": f"p{number}", "productCode": f"PJ-{number:03d}", "productName": "滤芯",
            "plannedQuantity": 500, "receivedQuantity": 151, "outstandingQuantity": 349,
            "expectedArrivalDate": "2026-12-20", "daysLate": 3, "lastReminder": False, "buyer": "张三",
            "uncertain": False, "doubtNote": "", "coveredThrough": "2026-12-22", **values}


def late(*items, total=None, due=None):
    return {"total": len(items) if total is None else total,
            "dueCount": len(items) if due is None else due, "items": list(items)}


class LateSectionTests(SimpleTestCase):
    def test_the_message_reads_like_the_agreed_sample(self):
        second = item(2, productCode="ZG-XX-01", productName="切肉机", plannedQuantity=40, receivedQuantity=0,
                      outstandingQuantity=40, expectedArrivalDate="2026-12-16", daysLate=7, buyer="",
                      uncertain=True, doubtNote="推算，可能属于另一条计划")
        self.assertEqual(monitor.render_late(late(item(), second, total=5), 2800), "\n".join([
            "晚到计划：共 5 条没到齐，今天列 2 条",
            "1. PJ-001 滤芯：订 500，已到 151，差 349；应到 12-20，晚 3 天；采购 张三",
            "2. ZG-XX-01 切肉机：订 40，已到 0，差 40（推算，可能属于另一条计划）；应到 12-16，晚 7 天；采购没有记录",
            "到货按库存推算，算到 12-22"]))
        self.assertTrue(monitor.render_late(late(item(daysLate=31, lastReminder=True)), 2800).splitlines()[1]
                        .endswith("采购 张三；超期未到，以后不再提醒"))
        self.assertEqual(monitor.render_late(late(total=4), 2800), "")

    def test_many_late_plans_are_cut_between_lines_and_say_how_many_and_where(self):
        many = late(*[item(number, productName="很长的货品名称" * 4) for number in range(1, 81)], total=90, due=80)
        section = monitor.render_late(many, monitor.MAX_CONTENT_LENGTH)
        self.assertLessEqual(len(section), monitor.MAX_CONTENT_LENGTH)
        lines = section.splitlines()
        listed = [line for line in lines if re.match(r"\d+\. ", line)]
        self.assertTrue(all(line.endswith("采购 张三") for line in listed))  # 没有半条
        self.assertEqual(lines[-2], f"还有 {80 - len(listed)} 条没列出，见备货计划页")
        self.assertEqual(lines[-1], "到货按库存推算，算到 12-22")

    def test_the_list_that_is_cut_keeps_the_ones_late_the_longest(self):
        many = late(*[item(number, daysLate=60 - number) for number in range(1, 51)])
        shown = [line.split()[1] for line in monitor.render_late(many, 800).splitlines() if re.match(r"\d+\. ", line)]
        self.assertEqual(shown, [f"PJ-{number:03d}" for number in range(1, len(shown) + 1)])

    def test_nearly_full_alerts_still_leave_a_line_about_late_plans(self):
        many = late(*[item(number) for number in range(1, 11)], total=12, due=10)
        header = "晚到计划：共 12 条没到齐，今天列 10 条"
        short = header + "\n还有 10 条没列出，见备货计划页"
        self.assertEqual(monitor.render_late(many, len(short)), short)
        self.assertEqual(monitor.with_late("预" * (monitor.MAX_CONTENT_LENGTH - len(short) - 1), many)[-len(short):],
                         short)

    def test_a_long_section_is_cut_and_never_pushes_out_the_alerts(self):
        many = late(*[item(number) for number in range(1, 51)], total=60, due=60)
        section = monitor.render_late(many, 2800)
        self.assertLessEqual(len(section), 2800)
        self.assertIn("今天列 60 条", section)
        self.assertRegex(section.splitlines()[-2], r"^还有 \d+ 条没列出，见备货计划页$")
        header = section.splitlines()[0]
        self.assertEqual(monitor.render_late(many, len(header) - 1), "")
        alerts = "预" * 2500
        combined = monitor.with_late(alerts, many)
        self.assertTrue(combined.startswith(alerts + "\n晚到计划："))
        self.assertLessEqual(len(combined), 2800)
        self.assertEqual(monitor.with_late("预" * 2800, many), "预" * 2800)
        self.assertEqual(monitor.with_late("预警", None), "预警\n晚到计划这次没读到")

    def test_alerts_that_only_just_fit_are_shortened_to_keep_the_late_line(self):
        many = late(*[item(number) for number in range(1, 11)])
        for count in range(60, 0, -1):  # 离上限只差几个字：预警本身放得下，晚到一个字都放不下
            facts = base.MonitorContractTests.collect(self, *base.sample(count=count))
            size = len(monitor.render(facts, base.analysis(facts)))
            gap = monitor.MAX_CONTENT_LENGTH - 5 - size - 1
            if "没列出" not in monitor.render(facts, base.analysis(facts)) and 0 < gap <= 500:
                break
        reply = base.analysis(facts, "注" * gap)
        self.assertEqual(len(monitor.render(facts, reply)), monitor.MAX_CONTENT_LENGTH - 5)
        for payload, expected in ((many, "晚到计划：共 10 条没到齐"), (None, monitor.LATE_READ_FAILED)):
            with self.subTest(expected=expected):
                content = monitor.with_late(monitor.render(facts, reply, monitor.late_room(payload)), payload)
                self.assertLessEqual(len(content), monitor.MAX_CONTENT_LENGTH)
                self.assertIn(expected, content)
                self.assertIn("\n来源：", content)

    def test_alerts_just_over_the_line_lose_only_what_the_late_head_needs(self):
        many = late(*[item(number, productName="很长的货品名" * 4) for number in range(1, 31)])
        for count in range(60, 0, -1):
            facts = base.MonitorContractTests.collect(self, *base.sample(count=count))
            gap = monitor.MAX_CONTENT_LENGTH - 58 - len(monitor.render(facts, base.analysis(facts))) - 1
            if "没列出" not in monitor.render(facts, base.analysis(facts)) and 0 < gap <= 500:
                break
        reply = base.analysis(facts, "注" * gap)
        self.assertEqual(len(monitor.render(facts, reply)), monitor.MAX_CONTENT_LENGTH - 58)
        content = monitor.with_late(monitor.render(facts, reply, monitor.late_room(many)), many)
        self.assertLessEqual(len(content), monitor.MAX_CONTENT_LENGTH)
        self.assertGreaterEqual(content.count("规格编码："), count - 2)  # 只差两个字，不能一下少列很多
        self.assertIn("晚到计划：共 30 条没到齐", content)

    def test_reading_uses_the_signed_reader_and_failure_is_not_raised(self):
        principal = Principal("fixture@example.invalid", "Fixture", "analyst", None)
        with patch.object(monitor.system_actions, "_signed_get_json", return_value=late(item())) as read:
            self.assertEqual(monitor.collect_late(principal, "2026-12-23"), late(item()))
        self.assertEqual(read.call_args.args[1:4],
                         ("/api/inventory/replenishment/arrivals", "view=late&date=2026-12-23", principal))
        for failure in ({"side_effect": AiError("x", "y", 503)}, {"return_value": {"error": "bad"}},
                        {"return_value": late({"planId": "p"})}):
            with patch.object(monitor.system_actions, "_signed_get_json", **failure), \
                    self.assertLogs(monitor.logger, "WARNING"):
                self.assertIsNone(monitor.collect_late(principal, "2026-12-23"))


class LateDeliveryTests(TestCase):
    user = fixture.DingTalkScheduleTests.user
    setUp = base.SchedulePilotTests.setUp
    prepare = base.SchedulePilotTests.prepare

    def run_once(self, alerts, payload, count=1):
        _task, run = self.prepare(modelId=self.model.id, executionMode="guangdong_monitor")
        fresh, data = base.sample(count=count)
        if not alerts:
            data["items"][0].update(risk="healthy", riskSource="备货跟进")
            for group in data["distribution"]:
                group["itemCount"] = int(group["risk"] == "healthy")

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
                patch.object(monitor, "collect_late", return_value=payload):
            schedules.step(lambda: dingtalk_settings.effective(self.config), sender)
        run.refresh_from_db()
        return run, paid.call_count, sender.call_count

    def test_alerts_with_and_without_late_plans(self):
        for payload, tail in ((late(item()), "到货按库存推算，算到 12-22"), (NOTHING, None),
                              (None, "晚到计划这次没读到")):
            with self.subTest(payload=payload):
                run, generated, sent = self.run_once(True, payload)
                self.assertEqual((run.status, generated, sent), ("sent", 1, 1))
                lines = run.content_text.splitlines()
                self.assertIn("广东仓库存预警", run.content_text)
                if tail is None:
                    self.assertTrue(lines[-1].startswith("来源："))
                else:
                    self.assertEqual(lines[-1], tail)
                self.assertEqual(json.loads(run.stage_details_json)["data"]["errorCode"],
                                 "schedule_late_unavailable" if payload is None else "")

    def test_a_long_report_is_sent_with_the_late_section_kept(self):
        many = late(*[item(number) for number in range(1, 51)], total=60, due=60)
        for payload, tail in ((many, "到货按库存推算，算到 12-22"), (None, "晚到计划这次没读到")):
            with self.subTest(tail=tail):
                run, _generated, sent = self.run_once(True, payload, count=100)
                self.assertEqual((run.status, sent), ("sent", 1))
                self.assertLessEqual(len(run.content_text), monitor.MAX_CONTENT_LENGTH)
                self.assertRegex(run.content_text, r"还有 \d+ 个没列出（紧急 \d+ 个），见广东仓监控页\n来源：")
                self.assertEqual(run.content_text.splitlines()[-1], tail)
                if payload:
                    self.assertIn("晚到计划：共 60 条没到齐", run.content_text)
                    self.assertRegex(run.content_text, r"还有 \d+ 条没列出，见备货计划页")

    def test_late_plans_alone_are_sent_without_the_model(self):
        run, generated, sent = self.run_once(False, late(item()))
        self.assertEqual((run.status, run.analysis_status, run.delivery_status, generated, sent),
                         ("sent", "not_required", "succeeded", 0, 1))
        self.assertTrue(run.content_text.startswith("晚到计划：共 1 条没到齐，今天列 1 条"))

    def test_nothing_to_say_sends_nothing(self):
        run, generated, sent = self.run_once(False, NOTHING)
        self.assertEqual((run.status, run.error_code, generated, sent),
                         ("denied", "schedule_no_alerts", 0, 0))

    def test_an_unread_late_list_is_never_reported_as_nothing_to_say(self):
        run, generated, sent = self.run_once(False, None)
        self.assertEqual((run.status, run.error_code, run.analysis_status, run.delivery_status, generated, sent),
                         ("sent", "", "not_required", "succeeded", 0, 1))
        self.assertEqual(run.content_text, monitor.NO_ALERTS_LATE_UNREAD)
        self.assertEqual(json.loads(run.stage_details_json)["data"]["errorCode"], "schedule_late_unavailable")
