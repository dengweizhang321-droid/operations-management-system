"""Subagent usage summary (B4): batched per-subagent model/tool/token figures.

Covers: correct aggregation across multiple subagents, a query count that does
not grow linearly with the subagent count, and null (not fabricated) figures
when the dispatch ledger has nothing for a subagent yet.
"""
import json
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import pi_native, pi_workspace as workspace, pi_worker as worker
from .pi_models import PiDispatch, PiOperation, PiSession
from .policy import canonical, digest, mutation, uid
from . import test_pi_workspace as fixtures


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class PiSubagentUsageTests(TestCase):
    setUp = fixtures.PiWorkspaceTests.setUp
    user = fixtures.PiWorkspaceTests.user
    session = fixtures.PiWorkspaceTests.session
    prompt = fixtures.PiWorkspaceTests.prompt
    ready = fixtures.PiWorkspaceTests.ready
    send = fixtures.PiWorkspaceTests.send
    runner = fixtures.PiWorkspaceTests.runner
    call = fixtures.PiWorkspaceTests.call

    def spawn(self, op, task, key):
        return self.send(op.session_id, "agent_spawn", {"task": task}, key=key)["control"]["result"]["sessionId"]

    def record_model_dispatch(self, child_id, *, input_tokens, output_tokens, cached=None, tool_calls=0, completed=True):
        child_op = PiOperation.objects.filter(session_id=child_id).order_by("-seq").first()
        usage = {"prompt_tokens": input_tokens, "completion_tokens": output_tokens}
        if cached is not None:
            usage["cache_read_input_tokens"] = cached
        with mutation():
            PiDispatch.objects.create(id=uid("pi-dispatch"), operation=child_op, kind="model", request_id="usage",
                request_digest=digest({"r": child_id}), status="completed" if completed else "sent",
                usage_json=canonical(usage), completed_at=timezone.now() if completed else None)
            for index in range(tool_calls):
                PiDispatch.objects.create(id=uid("pi-dispatch"), operation=child_op, kind="tool", request_id=f"tool-{index}",
                    request_digest=digest({"t": child_id, "i": index}), status="completed")
        return child_op

    def test_multiple_subagents_aggregate_correctly(self):
        op = self.ready()
        from unittest.mock import patch
        with patch.object(workspace.pi_transport, "command", side_effect=self.runner):
            first = self.spawn(op, "第一个子任务：核对库存", "spawn-1")
            second = self.spawn(op, "第二个子任务：核对销售额" * 200, "spawn-2")
        self.record_model_dispatch(first, input_tokens=120, output_tokens=40, cached=30, tool_calls=3)
        self.record_model_dispatch(second, input_tokens=500, output_tokens=200, tool_calls=1)
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        by_id = {a["id"]: a for a in snap["agents"]}
        self.assertEqual(by_id[first]["usage"]["inputTokens"], 120)
        self.assertEqual(by_id[first]["usage"]["outputTokens"], 40)
        self.assertEqual(by_id[first]["usage"]["cachedInputTokens"], 30)
        self.assertEqual(by_id[first]["usage"]["toolCalls"], 3)
        self.assertEqual(by_id[first]["usage"]["taskPreview"], "第一个子任务：核对库存")
        self.assertEqual(by_id[second]["usage"]["inputTokens"], 500)
        self.assertEqual(by_id[second]["usage"]["toolCalls"], 1)
        self.assertEqual(by_id[second]["usage"]["cachedInputTokens"], None)
        self.assertEqual(len(by_id[second]["usage"]["taskPreview"]), 500)

    def test_no_usage_yet_returns_null_not_fabricated(self):
        op = self.ready()
        from unittest.mock import patch
        with patch.object(workspace.pi_transport, "command", side_effect=self.runner):
            child = self.spawn(op, "尚未产生用量", "spawn-empty")
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertIsNone(usage["modelName"])
        self.assertIsNone(usage["inputTokens"])
        self.assertIsNone(usage["outputTokens"])
        self.assertIsNone(usage["cachedInputTokens"])
        # The child's spawn run is still queued/running, so "elapsed since
        # start" is real (not fabricated) even though no dispatch exists yet.
        self.assertIsNotNone(usage["elapsedSeconds"])
        self.assertEqual(usage["toolCalls"], 0)
        self.assertEqual(usage["taskPreview"], "尚未产生用量")

    def test_query_count_does_not_grow_linearly_with_subagent_count(self):
        op = self.ready()
        from unittest.mock import patch
        with patch.object(workspace.pi_transport, "command", side_effect=self.runner):
            few = [self.spawn(op, f"小批子任务{i}", f"spawn-few-{i}") for i in range(2)]
        for child in few:
            self.record_model_dispatch(child, input_tokens=10, output_tokens=5, tool_calls=1)
        root = PiSession.objects.get(pk=op.session_id)
        with CaptureQueriesContext(connection) as few_queries:
            pi_native.snapshot(root)
        with patch.object(workspace.pi_transport, "command", side_effect=self.runner):
            many = [self.spawn(op, f"大批子任务{i}", f"spawn-many-{i}") for i in range(22)]
        for child in many:
            self.record_model_dispatch(child, input_tokens=10, output_tokens=5, tool_calls=1)
        with CaptureQueriesContext(connection) as many_queries:
            pi_native.snapshot(root)
        # 22 extra subagents must not add 22x the query count: a handful of
        # fixed, batched aggregates regardless of how many children exist.
        self.assertLess(len(many_queries), len(few_queries) + 8,
            f"query count grew with subagent count: {len(few_queries)} -> {len(many_queries)}")
        by_id = {a["id"]: a for a in pi_native.snapshot(root)["agents"]}
        for child in many:
            self.assertEqual(by_id[child]["usage"]["toolCalls"], 1)
            self.assertEqual(by_id[child]["usage"]["inputTokens"], 10)

    def test_running_subagent_reports_elapsed_since_active_operation_started(self):
        op = self.ready()
        from unittest.mock import patch
        with patch.object(workspace.pi_transport, "command", side_effect=self.runner):
            child = self.spawn(op, "仍在运行的子任务", "spawn-running")
        # agent_spawn's child run is queued/claimed, not yet completed: the
        # child session's active_operation_id stays set.
        root_session = PiSession.objects.get(pk=op.session_id)
        snap = pi_native.snapshot(root_session)
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertTrue(usage["running"])
        self.assertIsNotNone(usage["elapsedSeconds"])
