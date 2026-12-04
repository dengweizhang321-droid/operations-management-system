"""Subagent usage summary (B4): batched per-subagent model/tool/token figures.

Covers: cumulative token aggregation across multiple completed dispatches,
old-generation dispatches excluded, a query count that does not grow
linearly with the subagent count, null (not fabricated) figures when the
dispatch ledger has nothing for a subagent yet, and that a subagent viewer
cannot see a sibling's task text.
"""
from unittest.mock import patch

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from . import pi_native, pi_workspace as workspace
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
        return self.spawn_from(op.session_id, task, key)

    def spawn_from(self, session_id, task, key):
        with patch.object(workspace.pi_transport, "command", side_effect=self.runner):
            return self.send(session_id, "agent_spawn", {"task": task}, key=key)["control"]["result"]["sessionId"]

    def record_model_dispatch(self, child_id, *, input_tokens, output_tokens, cached=None, tool_calls=0, completed=True, generation=None):
        child_op = PiOperation.objects.filter(session_id=child_id).order_by("-seq").first()
        usage = {"prompt_tokens": input_tokens, "completion_tokens": output_tokens}
        if cached is not None:
            usage["cache_read_input_tokens"] = cached
        with mutation():
            if generation is not None:
                PiOperation.objects.filter(pk=child_op.pk).update(generation=generation)
                child_op.refresh_from_db()
            PiDispatch.objects.create(id=uid("pi-dispatch"), operation=child_op, kind="model", request_id=uid("usage"),
                request_digest=digest({"r": uid("digest")}), status="completed" if completed else "sent",
                usage_json=canonical(usage))
            for index in range(tool_calls):
                PiDispatch.objects.create(id=uid("pi-dispatch"), operation=child_op, kind="tool", request_id=f"tool-{uid('t')}-{index}",
                    request_digest=digest({"t": uid("digest")}), status="completed")
        return child_op

    def test_multiple_subagents_aggregate_correctly(self):
        op = self.ready()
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

    def test_multiple_completed_dispatches_accumulate_cumulatively(self):
        op = self.ready()
        child = self.spawn(op, "多轮累计子任务", "spawn-cumulative")
        self.record_model_dispatch(child, input_tokens=100, output_tokens=20, cached=10)
        self.record_model_dispatch(child, input_tokens=50, output_tokens=5)
        self.record_model_dispatch(child, input_tokens=30, output_tokens=5, cached=4, completed=False)  # not completed: excluded
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertEqual(usage["inputTokens"], 150)
        self.assertEqual(usage["outputTokens"], 25)
        self.assertEqual(usage["cachedInputTokens"], 10)

    def test_old_generation_dispatch_is_excluded_from_totals(self):
        op = self.ready()
        child = self.spawn(op, "跨代际子任务", "spawn-old-gen")
        stale_generation = PiSession.objects.get(pk=child).generation + 1
        self.record_model_dispatch(child, input_tokens=999, output_tokens=999, generation=stale_generation)
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertIsNone(usage["inputTokens"])
        self.assertIsNone(usage["outputTokens"])

    def test_no_usage_yet_returns_null_not_fabricated(self):
        op = self.ready()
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
        few = [self.spawn(op, f"小批子任务{i}", f"spawn-few-{i}") for i in range(2)]
        for child in few:
            self.record_model_dispatch(child, input_tokens=10, output_tokens=5, tool_calls=1)
        root = PiSession.objects.get(pk=op.session_id)
        with CaptureQueriesContext(connection) as few_queries:
            pi_native.snapshot(root)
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
        child = self.spawn(op, "仍在运行的子任务", "spawn-running")
        # agent_spawn's child run is queued/claimed, not yet completed: the
        # child session's active_operation_id stays set.
        root_session = PiSession.objects.get(pk=op.session_id)
        snap = pi_native.snapshot(root_session)
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertTrue(usage["running"])
        self.assertIsNotNone(usage["elapsedSeconds"])

    def test_settled_subagent_falls_back_to_operation_updated_at_without_dispatch(self):
        op = self.ready()
        child = self.spawn(op, "已结束但无派发的子任务", "spawn-settled-no-dispatch")
        first_op = PiOperation.objects.filter(session_id=child).order_by("seq").first()
        with mutation():
            PiOperation.objects.filter(pk=first_op.pk).update(
                created_at=timezone.now() - timezone.timedelta(seconds=90),
                updated_at=timezone.now() - timezone.timedelta(seconds=5), status="succeeded")
            PiSession.objects.filter(pk=child).update(active_operation_id="", status="idle")
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertFalse(usage["running"])
        self.assertGreaterEqual(usage["elapsedSeconds"], 84)

    def test_elapsed_uses_dispatch_completed_at_not_stale_operation_updated_at(self):
        # Regression for the terminal-status write paths (pi_worker.py
        # 493/554/780/799, pi_workspace.py 575) that call .save() without
        # auto_now on updated_at, so it can still read close to created_at
        # even long after the subagent actually finished. completed_at on
        # the last dispatch is the reliable end time.
        op = self.ready()
        child = self.spawn(op, "用时取自派发完成时间", "spawn-settled-dispatch-end")
        first_op = PiOperation.objects.filter(session_id=child).order_by("seq").first()
        started = timezone.now() - timezone.timedelta(seconds=120)
        with mutation():
            PiOperation.objects.filter(pk=first_op.pk).update(
                created_at=started, updated_at=started, status="succeeded")  # updated_at never refreshed, as in production
            PiSession.objects.filter(pk=child).update(active_operation_id="", status="idle")
            PiDispatch.objects.create(id=uid("pi-dispatch"), operation_id=first_op.pk, kind="tool", request_id="final-tool",
                request_digest=digest({"d": uid("digest")}), status="completed",
                completed_at=started + timezone.timedelta(seconds=100))
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertFalse(usage["running"])
        # If this read the stale updated_at (== created_at), elapsed would be
        # ~0; reading the dispatch's completed_at gives ~100 seconds.
        self.assertGreaterEqual(usage["elapsedSeconds"], 95)

    def test_unknown_status_elapsed_is_null(self):
        op = self.ready()
        child = self.spawn(op, "结果待核实的子任务", "spawn-unknown")
        with mutation():
            PiSession.objects.filter(pk=child).update(active_operation_id="", status="unknown")
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertFalse(usage["running"])
        self.assertIsNone(usage["elapsedSeconds"])

    def test_dispatch_cap_sets_truncated_flag_and_only_sums_recent_window(self):
        op = self.ready()
        child = self.spawn(op, "超过累计上限的子任务", "spawn-over-cap")
        child_op = PiOperation.objects.filter(session_id=child).order_by("-seq").first()
        base = timezone.now() - timezone.timedelta(hours=1)
        rows = [PiDispatch(id=uid("pi-dispatch"), operation=child_op, kind="model", request_id=f"bulk-{i}",
            request_digest=digest({"bulk": i}), status="completed",
            usage_json=canonical({"prompt_tokens": 1, "completion_tokens": 1}),
            created_at=base + timezone.timedelta(seconds=i)) for i in range(205)]
        with mutation():
            PiDispatch.objects.bulk_create(rows)
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertTrue(usage["tokensTruncated"])
        self.assertEqual(usage["inputTokens"], 200)
        self.assertEqual(usage["outputTokens"], 200)

    def test_dispatch_under_cap_is_not_truncated(self):
        op = self.ready()
        child = self.spawn(op, "未超过累计上限的子任务", "spawn-under-cap")
        for _ in range(3):
            self.record_model_dispatch(child, input_tokens=1, output_tokens=1)
        snap = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        usage = next(a["usage"] for a in snap["agents"] if a["id"] == child)
        self.assertFalse(usage["tokensTruncated"])
        self.assertEqual(usage["inputTokens"], 3)

    def test_sibling_subagent_task_text_is_null_for_non_root_viewer(self):
        op = self.ready()
        first = self.spawn(op, "第一个任务原文", "spawn-sibling-1")
        second = self.spawn(op, "第二个任务原文", "spawn-sibling-2")
        # Root sees both.
        root_view = pi_native.snapshot(PiSession.objects.get(pk=op.session_id))
        by_id = {a["id"]: a for a in root_view["agents"]}
        self.assertEqual(by_id[first]["usage"]["taskPreview"], "第一个任务原文")
        self.assertEqual(by_id[second]["usage"]["taskPreview"], "第二个任务原文")
        # A subagent viewer sees its own task but not its sibling's.
        first_view = pi_native.snapshot(PiSession.objects.get(pk=first))
        by_id_from_first = {a["id"]: a for a in first_view["agents"]}
        self.assertEqual(by_id_from_first[first]["usage"]["taskPreview"], "第一个任务原文")
        self.assertIsNone(by_id_from_first[second]["usage"]["taskPreview"])

    def test_subagent_viewer_sees_its_own_descendants_task_text(self):
        op = self.ready()
        first = self.spawn(op, "父子代理任务", "spawn-parent")
        grandchild = self.spawn_from(first, "孙子代理任务", "spawn-grandchild")
        view_from_parent = pi_native.snapshot(PiSession.objects.get(pk=first))
        by_id = {a["id"]: a for a in view_from_parent["agents"]}
        self.assertEqual(by_id[grandchild]["usage"]["taskPreview"], "孙子代理任务")
