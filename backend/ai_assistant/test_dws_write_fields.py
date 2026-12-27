"""What a confirmed DingTalk write was asked to contain reaches the command that writes it."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from . import action_drafts, action_outcomes
from .policy import AiError

_PATH = Path(__file__).resolve().parents[2] / "tools/mac/dws_local_bridge.py"
_SPEC = importlib.util.spec_from_file_location("dws_local_bridge_write_fields", _PATH)
bridge = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bridge)


def build(command, params):
    return bridge.build_command_invocation(command, params)[0]


def flag(args, name):
    return args[args.index(name) + 1]


class WriteFieldTests(SimpleTestCase):
    def test_an_online_sheet_is_written_from_its_headers_and_rows(self):
        payload = action_drafts._validate_kind_payload("dingtalk_sheet_draft", {
            "title": "库存核对", "headers": ["货品", "数量"], "rows": [["直饮机", 3], ["滤芯", None]]})
        args = build("sheet.create", payload)
        self.assertEqual(json.loads(flag(args, "--values")), [["货品", "数量"], ["直饮机", "3"], ["滤芯", ""]])

    def test_a_sheet_without_data_or_beyond_the_limits_is_refused_not_cut(self):
        for payload in ({"title": "空表"}, {"title": "大表", "rows": [["x"]] * 501},
                        {"title": "宽表", "headers": ["h"] * 61}, {"title": "长格", "rows": [["x" * 501]]}):
            with self.subTest(title=payload["title"]), self.assertRaises(AiError):
                action_drafts._validate_kind_payload("dingtalk_sheet_draft", payload)
        given = action_drafts._validate_kind_payload("dingtalk_sheet_draft", {"title": "t", "values": [["a"]]})
        self.assertEqual(given["rows"], [["a"]])

    def test_an_assigned_todo_keeps_its_deadline_and_whole_description(self):
        args = build("todo.create", {"title": "核对", "assignTo": "张三", "dueAt": "2026-12-28T18:00:00+08:00",
                                     "description": "细" * 1000})
        self.assertEqual(flag(args, "--due"), "2026-12-28T18:00:00+08:00")
        self.assertIn("细" * 1000, flag(args, "--task"))

    def test_a_long_mail_is_sent_whole(self):
        body = "正" * 19999 + "尾"
        args = build("mail.send", {"to": "a@example.com", "subject": "s", "content": body})
        self.assertEqual(flag(args, "--content"), body)

    def calendar(self, outputs, **extra):
        params = {"title": "复盘", "start": "2026-12-28T10:00:00+08:00", "end": "2026-12-28T11:00:00+08:00", **extra}
        calls = []

        def run(args, **kwargs):
            calls.append(args)
            return outputs[len(calls) - 1]

        with patch.object(bridge, "_run_dws", run):
            status, body = bridge.execute_command("calendar.create", params)
        return status, body, calls

    def test_an_event_with_attendees_keeps_its_place_and_notes(self):
        booked = (0, {"ok": True, "result": {"eventId": "evt-1"}}, "")
        status, body, calls = self.calendar([booked, (0, {"ok": True}, "")], **{
            "with": "张三", "location": "三楼会议室", "description": "带上报表"})
        self.assertEqual((status, calls[0][1], calls[1][1]), (200, "+book", "+update"))
        self.assertEqual((flag(calls[1], "--event"), flag(calls[1], "--location"), flag(calls[1], "--desc")),
                         ("evt-1", "三楼会议室", "带上报表"))
        self.assertNotIn("missed", body)

        _status, body, _calls = self.calendar([booked, (1, {}, "boom")], **{"with": "张三", "location": "三楼"})
        self.assertIn("地点没有写上", body["missed"])
        self.assertIn("地点没有写上", action_outcomes.shortfall({"bridgeResult": body}))

        _status, body, calls = self.calendar([(0, {"ok": True}, "")], **{"with": "张三", "description": "d"})
        self.assertEqual(len(calls), 1)
        self.assertIn("说明没有写上", body["missed"])

        # Nothing to add, or no attendees to book: one command as before.
        for extra in ({"with": "张三"}, {"location": "三楼"}):
            with self.subTest(extra=extra):
                self.assertEqual(len(self.calendar([booked], **extra)[2]), 1)
