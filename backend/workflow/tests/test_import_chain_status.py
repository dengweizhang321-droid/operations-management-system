from contextlib import closing
import hashlib
import json
import os
import sqlite3
import tempfile
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from unittest.mock import patch

from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone as django_timezone

from sales.tests.factories import TEST_SECRET, signed_headers
from workflow.automation_models import AutomationAttempt, AutomationLogicalRun, AutomationModuleResult
from workflow.automation_run_query import list_logical_runs, parse_run_list_options
from workflow.import_chain_status import CATALOG, MAX_ROWS, read_today_status
from workflow.import_chain_views import today_status
from workflow.errors import WorkflowApiError


LEGACY_N8N_CATALOG_FIXTURE = {
    "workflowIds": ["JdN8nSilentCopy2026", "TmallLiliDaily2026", "JdLogisticsDaily2026"],
    "autoimportRuleKeys": [],
    "manualCompletion": {
        "JdN8nSilentCopy2026": [
            {"name": "手动运行", "type": "n8n-nodes-base.manualTrigger"},
            {"name": "A·生成京东多店铺计划", "type": "n8n-nodes-base.httpRequest"},
            {"name": "B·四店串行静默下载、导入并回查", "type": "n8n-nodes-base.httpRequest"},
            {"name": "C·核验四店三类数据与批次", "type": "n8n-nodes-base.httpRequest"},
        ],
        "TmallLiliDaily2026": [
            {"name": "手动完整运行（强制 M）", "type": "n8n-nodes-base.manualTrigger"},
            {"name": "A·计划目标日期", "type": "n8n-nodes-base.httpRequest"},
            {"name": "B·逐日下载并验证 XLS", "type": "n8n-nodes-base.httpRequest", "repeatGroup": "tmallDaily", "maximumAttempts": 8},
            {"name": "C·签收、导入并覆盖回查", "type": "n8n-nodes-base.httpRequest", "repeatGroup": "tmallDaily", "maximumAttempts": 8},
            {"name": "P·直连创建商品报表、下载、汇总导入并回查", "type": "n8n-nodes-base.httpRequest", "aliases": ["P·商品报表逐日下载、汇总导入并回查"], "repeatGroup": "tmallDaily", "maximumAttempts": 8},
            {"name": "N·复查缺口并计划下一日", "type": "n8n-nodes-base.httpRequest", "repeatGroup": "tmallDaily", "maximumAttempts": 8, "optional": True},
            {"name": "M·MTOP 分批导出、合并校验并导入", "type": "n8n-nodes-base.httpRequest", "maximumAttempts": 1},
            {"name": "全部缺失日已补齐？", "type": "n8n-nodes-base.if", "optional": True},
        ],
        "JdLogisticsDaily2026": [
            {"name": "手动完整运行", "type": "n8n-nodes-base.manualTrigger"},
            {"name": "领取共享 helper", "type": "n8n-nodes-base.httpRequest", "onError": "continueErrorOutput"},
            {"name": "已领取执行所有权？", "type": "n8n-nodes-base.if"},
            {"name": "A·冻结事业部来源与日期计划", "type": "n8n-nodes-base.httpRequest", "onError": "continueErrorOutput", "maximumAttempts": 1},
            {"name": "B·串行下载全文件校验并导入", "type": "n8n-nodes-base.httpRequest", "onError": "continueErrorOutput", "maximumAttempts": 1},
            {"name": "C·独立核验文件精确批次和当前版本", "type": "n8n-nodes-base.httpRequest", "onError": "continueErrorOutput", "maximumAttempts": 1},
            {"name": "D·缺货提醒与精确投递回查", "type": "n8n-nodes-base.httpRequest", "onError": "continueErrorOutput", "maximumAttempts": 1},
            {"name": "成功后释放 helper", "type": "n8n-nodes-base.httpRequest", "onError": "continueErrorOutput", "maximumAttempts": 1},
        ],
    },
}


class ImportChainStatusTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "n8n.sqlite3"
        self.catalog_path = Path(self.temp.name) / "import_chain_catalog.json"
        self.catalog_path.write_text(json.dumps(LEGACY_N8N_CATALOG_FIXTURE), encoding="utf8")
        cat_patch = patch("workflow.import_chain_status.CATALOG", self.catalog_path)
        cat_patch.start()
        self.addCleanup(cat_patch.stop)
        self.ids = list(LEGACY_N8N_CATALOG_FIXTURE["workflowIds"])
        self.now = datetime(2026, 9, 10, 2, 0, tzinfo=timezone.utc)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('CREATE TABLE workflow_entity(id TEXT, active INTEGER, isArchived INTEGER)')
            conn.execute('CREATE TABLE execution_entity(id INTEGER PRIMARY KEY, workflowId TEXT, status TEXT, startedAt TEXT, stoppedAt TEXT, createdAt TEXT, deletedAt TEXT, mode TEXT)')
            conn.execute('CREATE TABLE execution_data(executionId INTEGER PRIMARY KEY, workflowData TEXT, data TEXT)')
            conn.executemany('INSERT INTO workflow_entity VALUES (?,1,0)', [(i,) for i in self.ids])
        self.setting = override_settings(N8N_STATUS_DATABASE_PATH=str(self.path))
        self.setting.enable()
        self.addCleanup(self.setting.disable)

    def add(self, status="success", start="2026-09-10T00:00:00Z", stop="2026-09-10T01:00:00Z", workflow=None, mode="trigger", deleted=None):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            cursor = conn.execute('INSERT INTO execution_entity(workflowId,status,startedAt,stoppedAt,createdAt,deletedAt,mode) VALUES (?,?,?,?,?,?,?)',
                         [workflow or self.ids[0], status, start, stop, start or "2026-09-10T01:00:00Z", deleted, mode])
            return cursor.lastrowid

    def manual(self, *, mutate=None, workflow=None, **kwargs):
        workflow = workflow or self.ids[0]
        execution_id = self.add(mode="manual", workflow=workflow, **kwargs)
        contract = json.loads(self.catalog_path.read_text(encoding="utf8"))["manualCompletion"][workflow]
        definition = {"id": workflow, "nodes": contract, "pinData": {}}
        stamp = datetime.fromisoformat(kwargs.get("start", "2026-09-10T00:00:00Z").replace("Z", "+00:00")).timestamp() * 1000
        root = {"startData": {}, "resultData": {"pinData": {}, "runData": {
            n["name"]: [{"startTime": stamp + index * 1000, "executionIndex": index,
                         "executionTime": 10, "executionStatus": "success", "data": {"secret": "never-project-this"}}]
            for index, n in enumerate(contract)}}}
        if mutate:
            mutate(root, definition)
        # Real n8n flatted representation, including references for scalar strings.
        values = []
        def encode(value):
            if not isinstance(value, (dict, list, str)):
                return value
            index = len(values)
            values.append(None)
            values[index] = ({k: encode(v) for k, v in value.items()} if isinstance(value, dict)
                             else [encode(v) for v in value] if isinstance(value, list) else value)
            return str(index)
        encode(root)
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('INSERT INTO execution_data VALUES (?,?,?)', [execution_id, json.dumps(definition), json.dumps(values)])
        return execution_id

    def read(self):
        return read_today_status(now=self.now)

    def assertCompletedAt(self, item, expected_utc):
        # summarize_workflow() projects fixed Beijing (+08:00) offsets, never the
        # machine zone, so the contract holds on a server in any host timezone.
        expected = datetime.fromisoformat(expected_utc)
        actual = datetime.fromisoformat(item["completedAt"])
        self.assertEqual(actual, expected)
        self.assertEqual(actual.utcoffset(), timedelta(hours=8))
        self.assertEqual(item["completedAt"], expected.astimezone(ZoneInfo("Asia/Shanghai")).isoformat())

    def test_today_window_is_the_beijing_calendar_day_regardless_of_host_zone(self):
        # self.now is 2026-09-10 10:00 in Beijing (02:00Z), 2026-09-09 19:00 in Los Angeles.
        result = self.read()
        self.assertEqual(result["timezone"], "Asia/Shanghai")
        self.assertEqual(result["date"], "2026-09-10")
        self.assertEqual(result["dayStart"], "2026-09-09T16:00:00+00:00")
        self.assertEqual(result["dayEnd"], "2026-09-10T16:00:00+00:00")
        self.assertEqual(result["checkedAt"], "2026-09-10T10:00:00+08:00")

    def test_clean_native_child_resolves_persisted_config_through_settings_and_reads_metadata(self):
        self.add()
        # A real new Python process has no inherited application configuration.
        # Its registry seam contains only this private synthetic DB path.
        code = '''
import json, sys, types, runpy
from contextlib import nullcontext
sys.modules['winreg'] = types.SimpleNamespace(HKEY_CURRENT_USER=1, KEY_READ=1, REG_SZ=1, REG_EXPAND_SZ=2,
    OpenKey=lambda *args: nullcontext(1), QueryValueEx=lambda key,name: (sys.argv[1], 1))
from teruisi_backend import n8n_status_config
n8n_status_config.sys = types.SimpleNamespace(platform='win32')
resolved = runpy.run_module('teruisi_backend.settings')['N8N_STATUS_DATABASE_PATH']
from django.conf import settings
# The autoimport projection (added 2026-12-05) also reads AutomationLogicalRun
# via the ORM, which needs the app registry; give this otherwise-bare child
# process the minimal in-memory DB/app config that needs, nothing else.
settings.configure(N8N_STATUS_DATABASE_PATH=resolved, INSTALLED_APPS=["django.contrib.contenttypes", "workflow"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}, USE_TZ=True)
import django
django.setup()
from django.core.management import call_command
call_command("migrate", "workflow", verbosity=0)
from pathlib import Path
from workflow import import_chain_status
import_chain_status.CATALOG = Path(sys.argv[2])
from datetime import datetime, timezone
result = import_chain_status.read_today_status(now=datetime(2026,9,10,2,tzinfo=timezone.utc))
print(json.dumps({'source': result['source'], 'completed': result['items'][0]['completedToday']}))
'''
        base = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}}
        base["PYTHONUTF8"] = "1"
        result = subprocess.run([sys.executable, "-c", code, str(self.path), str(self.catalog_path)], cwd=CATALOG.parents[1],
                                env=base, text=True, capture_output=True, timeout=15, check=True)
        self.assertEqual(json.loads(result.stdout), {"source": "n8n_execution_metadata", "completed": True})

    def test_inventory_manual_completion_requires_all_stages_and_successful_release(self):
        # The shared-helper chains are whichever catalog entries carry the
        # acquire/release pair, not a hand-copied name list: a chain that gains
        # or loses the helper must be covered here without editing this test.
        catalog = LEGACY_N8N_CATALOG_FIXTURE["manualCompletion"]
        workflows = tuple(key for key, contract in catalog.items()
                          if {"领取共享 helper", "成功后释放 helper"} <= {node["name"] for node in contract})
        self.assertTrue(workflows)
        for workflow in workflows:
            # A released helper is worthless without the ownership gate that
            # proves this run, and not a rival run, held it.
            self.assertIn("已领取执行所有权？", [node["name"] for node in catalog[workflow]])
        for workflow in workflows:
            with self.subTest(workflow=workflow):
                self.manual(workflow=workflow)
                item = next(x for x in self.read()["items"] if x["workflowId"] == workflow)
                self.assertTrue(item["completedToday"])
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("DELETE FROM execution_entity")
            conn.execute("DELETE FROM execution_data")
        for workflow in workflows:
            mutations = [
                lambda r, d: r["resultData"]["runData"].pop("成功后释放 helper"),
                lambda r, d: r["resultData"]["runData"]["成功后释放 helper"][0].update(executionStatus="error"),
                lambda r, d: next(n for n in d["nodes"] if n["name"].startswith("C·")).update(onError="continueRegularOutput"),
                lambda r, d: r["startData"].update(destinationNode="成功后释放 helper"),
                lambda r, d: r["resultData"]["runData"].pop(next(n["name"] for n in d["nodes"] if n["name"].startswith("C·"))),
            ]
            if any(node["name"].startswith("D·") for node in catalog[workflow]):
                mutations.append(lambda r, d: r["resultData"]["runData"].pop(next(n["name"] for n in d["nodes"] if n["name"].startswith("D·"))))
            for mutate in mutations:
                self.manual(workflow=workflow, mutate=mutate)
            item = next(x for x in self.read()["items"] if x["workflowId"] == workflow)
            self.assertFalse(item["completedToday"])

    def loop_manual(self, *, cycles=7, mutate=None):
        workflow = "TmallLiliDaily2026"
        contract = json.loads(self.catalog_path.read_text(encoding="utf8"))["manualCompletion"][workflow]
        def build(root, definition):
            run = root["resultData"]["runData"]
            template = next(iter(run.values()))[0]
            start = template["startTime"]
            run.clear()
            group = [n for n in contract if n.get("repeatGroup")]
            order = [*contract[:2], *[n for _ in range(cycles) for n in group], *contract[-2:]]
            for index, node in enumerate(order):
                run.setdefault(node["name"], []).append({**template, "startTime": start + index * 1000, "executionIndex": index})
            if mutate:
                mutate(root, definition)
        return self.manual(workflow=workflow, mutate=build)

    def test_complete_seven_date_loop_and_empty_preflight_are_real_manual_completions(self):
        for cycles in (1, 7, 8):
            with self.subTest(cycles=cycles):
                self.loop_manual(cycles=cycles)
                item = next(x for x in self.read()["items"] if x["workflowId"] == "TmallLiliDaily2026")
                self.assertTrue(item["completedToday"])

    def test_loop_rejects_missing_failed_or_reordered_cycles_and_repeated_master(self):
        n = "N·复查缺口并计划下一日"
        m = "M·MTOP 分批导出、合并校验并导入"
        mutations = [
            lambda r, d: r["resultData"]["runData"][n].pop(1),
            lambda r, d: r["resultData"]["runData"][n][0].update(executionStatus="error"),
            lambda r, d: r["resultData"]["runData"][n][0].update(executionIndex=0),
            lambda r, d: r["resultData"]["runData"][m].append(dict(r["resultData"]["runData"][m][0])),
            lambda r, d: d["nodes"].__setitem__(slice(None), [x for x in d["nodes"] if x["name"] != n]),
            lambda r, d: r["resultData"]["runData"]["C·签收、导入并覆盖回查"][0].update(startTime=float("inf")),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                self.loop_manual(mutate=mutate)
        self.loop_manual(cycles=9)
        item = next(x for x in self.read()["items"] if x["workflowId"] == "TmallLiliDaily2026")
        self.assertFalse(item["completedToday"])

    def test_prior_single_date_manual_completion_remains_valid_without_loop_nodes(self):
        optional = {"N·复查缺口并计划下一日", "全部缺失日已补齐？"}
        def prior(root, definition):
            definition["nodes"] = [n for n in definition["nodes"] if n["name"] not in optional]
            for name in optional:
                root["resultData"]["runData"].pop(name)
        self.manual(workflow="TmallLiliDaily2026", mutate=prior)
        item = next(x for x in self.read()["items"] if x["workflowId"] == "TmallLiliDaily2026")
        self.assertTrue(item["completedToday"])

    def test_shanghai_midnight_cross_day_and_read_only_bytes(self):
        self.add(start="2026-09-09T15:00:00Z", stop="2026-09-09T16:00:00Z")
        self.add(stop="2026-09-09T15:59:59Z", workflow=self.ids[1])
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        result = self.read()
        self.assertEqual(result["date"], "2026-09-10")
        self.assertEqual(result["items"][0]["state"], "completed")
        self.assertEqual(result["items"][1]["state"], "no_record")
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_failure_after_success_and_new_run_do_not_hide_later_outcome(self):
        self.add(stop="2026-09-10T00:01:00Z")
        self.add(status="error", stop="2026-09-10T00:02:00Z")
        item = self.read()["items"][0]
        self.assertEqual(item["state"], "failed")
        self.assertTrue(item["completedToday"])
        self.assertEqual(item["completedMode"], "trigger")
        self.assertEqual(item["executionMode"], "trigger")
        self.add(status="running", start="2026-09-10T00:03:00Z", stop=None)
        item = self.read()["items"][0]
        self.assertEqual(item["state"], "running")
        self.assertEqual(item["executionMode"], "trigger")

    def test_manual_deleted_future_and_unregistered_runs_do_not_mark_success(self):
        self.add(mode="manual")
        self.add(deleted="2026-09-10T01:30:00Z")
        self.add(stop="2026-09-11T01:00:00Z")
        self.add(workflow="not-in-catalog")
        self.assertEqual(self.read()["items"][0]["state"], "no_record")

    def test_pending_null_start_and_missing_workflow_are_distinct(self):
        self.add(status="new", start=None, stop=None)
        self.assertEqual(self.read()["items"][0]["state"], "pending")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('DELETE FROM workflow_entity WHERE id=?', [self.ids[1]])
        self.assertEqual(self.read()["items"][1]["state"], "unavailable")

    def test_disabled_workflow_can_still_have_today_completion(self):
        self.add(stop="2026-09-10 01:00:00.123")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE workflow_entity SET active=0 WHERE id=?', [self.ids[0]])
        item = self.read()["items"][0]
        self.assertFalse(item["active"])
        self.assertTrue(item["completedToday"])
        self.assertCompletedAt(item, "2026-09-10T01:00:00.123000+00:00")
        self.assertEqual(item["completedMode"], "trigger")

    def test_webhook_completion_is_identified_as_automatic_retry(self):
        self.add(status="error", stop="2026-09-10T00:01:00Z", mode="trigger")
        self.add(start="2026-09-10T01:00:00Z", stop="2026-09-10T01:07:00Z", mode="webhook")
        item = self.read()["items"][0]
        self.assertEqual(item["state"], "completed")
        self.assertTrue(item["completedToday"])
        self.assertCompletedAt(item, "2026-09-10T01:07:00+00:00")
        self.assertEqual(item["completedMode"], "webhook")
        self.assertEqual(item["executionMode"], "webhook")

    def test_complete_manual_success_supersedes_automatic_failure_for_all_workflows(self):
        for workflow in self.ids:
            self.add(status="error", stop="2026-09-10T00:00:00Z", workflow=workflow)
            self.manual(workflow=workflow)
        before = hashlib.sha256(self.path.read_bytes()).hexdigest()
        response = self.read()
        for item in response["items"]:
            if item["workflowId"] not in self.ids:
                continue  # autoimport items have no n8n execution to complete here
            self.assertEqual(item["state"], "completed")
            self.assertEqual(item["completedMode"], "manual")
            self.assertEqual(item["executionMode"], "manual")
        self.assertNotIn("never-project-this", json.dumps(response))
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).hexdigest(), before)

    def test_old_tmall_complete_manual_runs_survive_node_renaming(self):
        catalog = json.loads(self.catalog_path.read_text(encoding="utf8"))
        for workflow, contract in catalog["manualCompletion"].items():
            if not any(node.get("aliases") for node in contract):
                continue

            def legacy(root, definition):
                run = root["resultData"]["runData"]
                for node in definition["nodes"]:
                    if node.get("aliases"):
                        original = node["name"]
                        node["name"] = node["aliases"][0]
                        run[node["name"]] = run.pop(original)

            self.manual(workflow=workflow, mutate=legacy)
            item = next(item for item in self.read()["items"] if item["workflowId"] == workflow)
            self.assertTrue(item["completedToday"])
            self.assertEqual(item["completedMode"], "manual")

    def test_both_old_and_new_stage_nodes_or_unknown_names_cannot_mark_manual_success(self):
        catalog = json.loads(self.catalog_path.read_text(encoding="utf8"))
        workflow = next(key for key, contract in catalog["manualCompletion"].items()
                        if any(node.get("aliases") for node in contract))

        def ambiguous(root, definition):
            node = next(node for node in definition["nodes"] if node.get("aliases"))
            definition["nodes"].append({"name": node["aliases"][0], "type": node["type"]})

        self.manual(workflow=workflow, mutate=ambiguous)
        item = next(item for item in self.read()["items"] if item["workflowId"] == workflow)
        self.assertFalse(item["completedToday"])

        def unknown(root, definition):
            node = next(node for node in definition["nodes"] if node.get("aliases"))
            run = root["resultData"]["runData"]
            run["unknown-stage"] = run.pop(node["name"])
            node["name"] = "unknown-stage"

        self.manual(workflow=workflow, mutate=unknown)
        item = next(item for item in self.read()["items"] if item["workflowId"] == workflow)
        self.assertFalse(item["completedToday"])

    def test_partial_pinned_cached_wrong_identity_and_failed_stage_are_excluded(self):
        def stage(root):
            return list(root["resultData"]["runData"].values())[-1][0]
        mutations = [
            lambda r, d: r["resultData"]["runData"].pop(next(iter(r["resultData"]["runData"]))),
            lambda r, d: r["startData"].update(destinationNode="test"),
            lambda r, d: r["startData"].update(runNodeFilter=["test"]),
            lambda r, d: r["resultData"]["pinData"].update(test=[{}]),
            lambda r, d: d["pinData"].update(test=[{}]),
            lambda r, d: d.update(id="wrong-workflow"),
            lambda r, d: d["nodes"][-1].update(disabled=True),
            lambda r, d: d["nodes"][-1].update(continueOnFail=True),
            lambda r, d: d["nodes"][-1].update(type="n8n-nodes-base.code"),
            lambda r, d: stage(r).update(executionStatus="error"),
            lambda r, d: stage(r).update(startTime=1),
            lambda r, d: stage(r).update(executionIndex=0),
            lambda r, d: stage(r).update(executionTime=100000000),
            lambda r, d: stage(r).update(executionTime=float("nan")),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                self.manual(mutate=mutate)
                self.assertEqual(self.read()["items"][0]["state"], "no_record")

    def test_manual_failure_inflight_and_test_after_success_do_not_replace_completion(self):
        accepted = self.manual()
        self.add(mode="manual", status="error", stop="2026-09-10T01:10:00Z")
        self.add(mode="manual", status="running", stop=None)
        self.add(mode="manual", stop="2026-09-10T01:20:00Z")  # no full-run evidence
        item = self.read()["items"][0]
        self.assertEqual(item["executionId"], str(accepted))
        self.assertEqual(item["state"], "completed")
        self.add(status="error", stop="2026-09-10T01:30:00Z")
        item = self.read()["items"][0]
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["completedMode"], "manual")

    def test_manual_completion_uses_shanghai_finish_day_and_excludes_deleted_future(self):
        self.manual(start="2026-09-09T15:00:00Z", stop="2026-09-09T16:00:00Z")
        self.manual(start="2026-09-09T14:00:00Z", stop="2026-09-09T15:59:59Z", workflow=self.ids[1])
        self.manual(workflow=self.ids[1], deleted="2026-09-10T01:30:00Z")
        self.manual(workflow=self.ids[1], stop="2026-09-11T01:00:00Z")
        self.assertEqual(self.read()["items"][0]["completedMode"], "manual")
        self.assertEqual(self.read()["items"][1]["state"], "no_record")

    def test_manual_evidence_bounds_and_malformed_data(self):
        execution_id = self.manual()
        with patch("workflow.import_chain_status.MAX_MANUAL_RUNS", 0):
            with self.assertRaises(WorkflowApiError):
                self.read()
        with patch("workflow.import_chain_status.MAX_TOTAL_EVIDENCE_BYTES", 0):
            with self.assertRaises(WorkflowApiError):
                self.read()
        with patch("workflow.import_chain_status.MAX_EVIDENCE_BYTES", 1):
            self.assertEqual(self.read()["items"][0]["state"], "no_record")
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute('UPDATE execution_data SET data=? WHERE executionId=?', ['["0"]', execution_id])
        self.assertEqual(self.read()["items"][0]["state"], "no_record")

    def test_truncation_and_missing_database_fail_closed_without_creating_files(self):
        self.add()
        with patch("workflow.import_chain_status.MAX_ROWS", 0):
            with self.assertRaises(WorkflowApiError):
                self.read()
        missing = self.path.with_name("missing.sqlite3")
        with override_settings(N8N_STATUS_DATABASE_PATH=str(missing)):
            with self.assertRaises(WorkflowApiError):
                self.read()
        self.assertFalse(missing.exists())
        with override_settings(N8N_STATUS_DATABASE_PATH=""):
            with self.assertRaises(WorkflowApiError):
                self.read()

    def test_real_principal_scope_and_method_checked_before_source_access(self):
        route = "/api/workflow/import-chain-status"
        factory = RequestFactory()
        with patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}), patch("workflow.import_chain_views.read_today_status") as reader:
            self.assertEqual(today_status(factory.get(route)).status_code, 401)
            request = factory.get(route, headers=signed_headers(route, scope={"brands": ["test"]}))
            self.assertEqual(today_status(request).status_code, 403)
            self.assertEqual(today_status(factory.post(route)).status_code, 405)
            self.assertEqual(today_status(factory.get(route + "?path=arbitrary", headers=signed_headers(route + "?path=arbitrary"))).status_code, 400)
            reader.assert_not_called()
            reader.return_value = {"date": "2026-09-10", "items": []}
            with patch("workflow.import_chain_views.revision_value", return_value="1:abcdef123456"):
                response = today_status(factory.get(route, headers=signed_headers(route)))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Cache-Control"], "no-store")


CUSTOMER_SERVICE_EQUIPMENT_RULE = {
    "ruleKey": "jd-cs-equipment-daily",
    "chain": "jd_customer_service",
    "accountKey": "jd-yiyong-director",
    "sources": ["rolling_window"],
    "schedule": {"kind": "daily", "at": "09:05"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
}
# The real catalog's autoimportRuleKeys has all 4 stores plus jackyun-daily
# (docs/jackyun-daily-task-queue-20261206/方案.md §4 "监控方案甲");
# load_rules() must resolve every one of them or _autoimport_today_items
# raises _unavailable().
_OTHER_CUSTOMER_SERVICE_RULES = [
    {"ruleKey": "jd-cs-cutmeat-daily", "chain": "jd_customer_service", "accountKey": "jd-maidehao-operator1",
     "sources": ["rolling_window"], "schedule": {"kind": "daily", "at": "10:05"},
     "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6}, "enabled": True},
    {"ruleKey": "jd-cs-chudian-daily", "chain": "jd_customer_service", "accountKey": "jd-chudian-weizhang",
     "sources": ["rolling_window"], "schedule": {"kind": "daily", "at": "09:25"},
     "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6}, "enabled": True},
    {"ruleKey": "jd-cs-dishwasher-daily", "chain": "jd_customer_service", "accountKey": "jd-cuizhiwang-dengweizhang",
     "sources": ["rolling_window"], "schedule": {"kind": "daily", "at": "09:45"},
     "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6}, "enabled": True},
    {"ruleKey": "jackyun-daily", "chain": "jackyun_daily", "accountKey": "jackyun-main", "browserGroup": "jackyun",
     "sources": ["products", "inventory", "inventory_age", "sales", "combos"], "schedule": {"kind": "daily", "at": "00:10"},
     "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 23}, "enabled": True},
]


class AutoimportTodayStatusTests(TestCase):
    """All 19 production rules now live on the backend task queue:
    read_today_status works with N8N_STATUS_DATABASE_PATH empty and returns
    per-rule retry/group/sourceResults projections directly from the ORM."""

    def setUp(self):
        self.setting = override_settings(N8N_STATUS_DATABASE_PATH="")
        self.setting.enable()
        self.addCleanup(self.setting.disable)
        self.now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)  # 2026-12-07 10:00 Beijing

    def item(self, rule_key="jd-cs-equipment-daily"):
        result = read_today_status(now=self.now)
        return next(i for i in result["items"] if i["workflowId"] == f"autoimport-{rule_key}")

    def make_run(self, *, chain_key="jd_customer_service", subject_key="jd-yiyong-director",
                 rule_key="jd-cs-equipment-daily", overall_status="pending_claim", plan_summary=None, plan_date=None):
        plan_date = plan_date or self.now.astimezone(ZoneInfo("Asia/Shanghai")).date()
        return AutomationLogicalRun.objects.create(
            chain_key=chain_key, subject_key=subject_key, plan_date=plan_date,
            business_range={}, trigger_source="schedule", overall_status=overall_status,
            plan_summary={"ruleKey": rule_key, **(plan_summary or {})},
        )

    def make_attempt(self, run, *, started_at=None, finished_at=None, error_class=""):
        return AutomationAttempt.objects.create(
            logical_run=run, stage="claim", error_class=error_class,
            started_at=started_at or django_timezone.now(), finished_at=finished_at,
        )

    def test_works_without_n8n_database_and_projects_all_rules(self):
        result = read_today_status(now=self.now)
        self.assertEqual(result["source"], "autoimport_task_queue")
        self.assertEqual(len(result["items"]), 21)
        self.assertIn("jd-self-operated-daily", {i["ruleKey"] for i in result["items"]})
        self.assertTrue(all(i["origin"] == "autoimport" for i in result["items"]))

    def test_no_run_today_is_no_record(self):
        item = self.item()
        self.assertEqual(item["state"], "no_record")
        self.assertFalse(item["completedToday"])
        self.assertEqual(item["origin"], "autoimport")
        self.assertTrue(item["active"])
        self.assertEqual(item["browserGroup"], "jd")
        self.assertEqual(item["attemptCount"], 0)
        self.assertIsNone(item["maxAttempts"])  # JD rules have no daily retry limit
        self.assertNotIn("partial", item)
        self.assertNotIn("needsHuman", item)

    def test_run_for_a_different_rule_key_is_no_record(self):
        self.make_run(plan_summary={"ruleKey": "some-other-rule"})
        self.assertEqual(self.item()["state"], "no_record")

    def test_pending_claim_and_running_states(self):
        run = self.make_run(overall_status="pending_claim")
        self.assertEqual(self.item()["state"], "pending")
        run.overall_status = "running"
        run.save(update_fields=["overall_status"])
        item = self.item()
        self.assertEqual(item["state"], "running")
        self.assertFalse(item["completedToday"])

    def test_queued_task_reports_a_start_time_only_while_it_lies_ahead(self):
        run = self.make_run(plan_summary={"notBeforeAt": "2999-01-01T00:00:00+00:00"})
        self.assertEqual(self.item()["notBeforeAt"], "2999-01-01T08:00:00+08:00")
        listed = list_logical_runs(parse_run_list_options({"overallStatus": "pending_claim"}, page=1, page_size=20))
        self.assertEqual(listed["items"][0]["notBeforeAt"], "2999-01-01T08:00:00+08:00")
        for value in ("2026-12-01T00:00:00+08:00", "not a time", None):
            run.plan_summary = {**run.plan_summary, "notBeforeAt": value}
            run.save(update_fields=["plan_summary"])
            self.assertIsNone(self.item()["notBeforeAt"])

    def test_finished_fully_succeeded_is_completed_and_excludes_abandoned_from_attempt_count(self):
        run = self.make_run(overall_status="finished", plan_summary={"finalOutcome": "finished"})
        self.make_attempt(run, started_at=datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc),
                          finished_at=datetime(2026, 12, 7, 1, 1, tzinfo=timezone.utc),
                          error_class="ABANDONED_HELPER_BUSY")
        self.make_attempt(run, started_at=datetime(2026, 12, 7, 1, 10, tzinfo=timezone.utc),
                          finished_at=datetime(2026, 12, 7, 1, 30, tzinfo=timezone.utc))
        AutomationModuleResult.objects.create(
            logical_run=run, module_key="jd_customer_service.rolling_window", subject_key="jd-yiyong-director",
            dataset="rolling_window", date_range="2026-12-07",
            download_status="succeeded", validate_status="succeeded", import_status="succeeded",
            business_state="verified", netshop_import_batch_id="cs-batch-1",
        )
        item = self.item()
        self.assertEqual(item["state"], "completed")
        self.assertTrue(item["completedToday"])
        self.assertEqual(item["completedAt"], "2026-12-07T09:30:00+08:00")
        self.assertEqual(item["executionId"], str(run.logical_run_id))
        self.assertEqual(item["attemptCount"], 1)
        self.assertEqual(item["sourceResults"][0]["businessState"], "verified")
        self.assertEqual(item["sourceResults"][0]["batchId"], "cs-batch-1")
        self.assertNotIn("partial", item)

    def test_finished_partial_exposes_next_retry_at_and_source_errors(self):
        run = self.make_run(
            chain_key="jd_logistics", subject_key="jd-yiyong-director", rule_key="jd-logistics-daily",
            overall_status="finished",
            plan_summary={"finalOutcome": "partial", "sourceErrors": {"inventory_snapshot": "JD_LOGISTICS_TIMEOUT"}},
        )
        self.make_attempt(run, started_at=datetime(2026, 12, 7, 0, 50, tzinfo=timezone.utc),
                          finished_at=datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc))
        for src in ("flow", "shop_products", "realtime_inventory"):
            AutomationModuleResult.objects.create(
                logical_run=run, module_key=f"jd_logistics.{src}", subject_key="jd-yiyong-director",
                dataset=src, date_range="2026-12-07",
                download_status="succeeded", validate_status="succeeded", import_status="succeeded",
                business_state="verified",
            )
        AutomationModuleResult.objects.create(
            logical_run=run, module_key="jd_logistics.inventory_snapshot", subject_key="jd-yiyong-director",
            dataset="inventory_snapshot", date_range="2026-12-07",
            import_status="failed", business_state="gap_remaining",
        )
        item = self.item("jd-logistics-daily")
        self.assertEqual(item["state"], "partial")
        self.assertFalse(item["completedToday"])
        self.assertIsNone(item["completedAt"])
        self.assertTrue(item["partial"])
        self.assertEqual(item["completionTier"], "partial")
        self.assertEqual(item["finalOutcome"], "partial")
        self.assertEqual(item["nextRetryAt"], "2026-12-07T10:00:00+08:00")
        self.assertEqual(item["sourceSummary"], {
            "total": 4,
            "succeeded": 3,
            "missing": ["inventory_snapshot"],
            "auxEmptyStopped": [],
            "failed": ["inventory_snapshot"],
            "pending": [],
        })
        snap = next(s for s in item["sourceResults"] if s["source"] == "inventory_snapshot")
        self.assertEqual(snap["errorClass"], "JD_LOGISTICS_TIMEOUT")

    def test_finished_partial_aux_empty_and_top_level_summary(self):
        run = self.make_run(
            chain_key="jd_products", subject_key="jd-yiyong-director", rule_key="jd-products-equipment-daily",
            overall_status="finished",
            plan_summary={
                "finalOutcome": "partial_aux_empty",
                "auxEmptyStoppedSources": ["search_words"],
                "auxEmptyStopReason": "主表已入库，辅助子源连续 2 次平台无数据，已停止当日自动重试以保护登录态",
                "sourceErrors": {"search_words": "JD_PRODUCTS_SEARCH_WORDS_EMPTY"},
            },
        )
        self.make_attempt(run, started_at=datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc),
                          finished_at=datetime(2026, 12, 7, 1, 10, tzinfo=timezone.utc))
        for src in ("product_master", "sku_assets", "sku_daily", "spu_daily", "trade_overview", "traffic_source", "cs_manager", "rank_locate"):
            AutomationModuleResult.objects.create(
                logical_run=run, module_key=f"jd_products.{src}", subject_key="jd-yiyong-director",
                dataset=src, date_range="2026-12-07",
                download_status="succeeded", validate_status="succeeded", import_status="succeeded",
                business_state="verified",
            )
        AutomationModuleResult.objects.create(
            logical_run=run, module_key="jd_products.search_words", subject_key="jd-yiyong-director",
            dataset="search_words", date_range="2026-12-07",
            import_status="failed", business_state="gap_remaining", evidence_source="aux_empty_stopped",
        )
        payload = read_today_status(now=self.now)
        item = next(i for i in payload["items"] if i["ruleKey"] == "jd-products-equipment-daily")
        self.assertEqual(item["state"], "partial")
        self.assertFalse(item["completedToday"])
        self.assertIsNone(item["completedAt"])
        self.assertTrue(item["partial"])
        self.assertTrue(item["auxEmptyStopped"])
        self.assertIn("主表已入库", item["auxEmptyStopReason"])
        self.assertEqual(item["completionTier"], "partial_aux_empty")
        self.assertEqual(item["finalOutcome"], "partial_aux_empty")
        self.assertIsNone(item["nextRetryAt"])
        self.assertEqual(item["sourceSummary"], {
            "total": 9,
            "succeeded": 8,
            "missing": ["search_words"],
            "auxEmptyStopped": ["search_words"],
            "failed": [],
            "pending": [],
        })
        disabled_item = next(i for i in payload["items"] if i["ruleKey"] == "tmall-warehouse-daily")
        self.assertEqual(disabled_item["completionTier"], "disabled")
        self.assertEqual(disabled_item["sourceSummary"]["total"], 1)
        not_due_item = next(i for i in payload["items"] if i["ruleKey"] == "jd-cs-equipment-daily")
        self.assertEqual(not_due_item["completionTier"], "not_due")
        self.assertEqual(not_due_item["sourceSummary"]["pending"], ["rolling_window"])
        summary = payload["summary"]
        self.assertEqual(summary["partialAuxEmpty"], 1)
        self.assertEqual(summary["partial"], 0)
        self.assertEqual(summary["disabled"], 1)
        self.assertEqual(summary["succeededSources"], 8)
        self.assertEqual(summary["auxEmptyStoppedSources"], 1)
        self.assertEqual(summary["totalSources"], summary["succeededSources"] + summary["missingSources"])

    def test_no_auto_retry_and_trial_paused_suppress_next_retry_at(self):
        run = self.make_run(
            chain_key="jd_logistics", subject_key="jd-yiyong-director", rule_key="jd-logistics-daily",
            overall_status="failed",
            plan_summary={"finalOutcome": "failed", "noAutoRetry": True},
        )
        self.make_attempt(run, started_at=datetime(2026, 12, 7, 0, 50, tzinfo=timezone.utc),
                          finished_at=datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc))
        self.assertIsNone(self.item("jd-logistics-daily")["nextRetryAt"])
        run.plan_summary = {"ruleKey": "jd-logistics-daily", "finalOutcome": "partial", "trialPausedToday": True}
        run.overall_status = "finished"
        run.save(update_fields=["overall_status", "plan_summary"])
        self.assertIsNone(self.item("jd-logistics-daily")["nextRetryAt"])

    def test_failed_is_failed(self):
        self.make_run(overall_status="failed", plan_summary={"finalOutcome": "failed", "lastErrorClass": "NET_TIMEOUT"})
        item = self.item()
        self.assertEqual(item["state"], "failed")
        self.assertEqual(item["lastErrorClass"], "NET_TIMEOUT")
        self.assertFalse(item["completedToday"])
        self.assertNotIn("needsHuman", item)

    def test_needs_human_is_failed_with_needs_human_flag_and_no_auto_retry(self):
        self.make_run(overall_status="needs_human", plan_summary={
            "needsHumanReason": "JD_CUSTOMER_SERVICE_LOGIN_MANUAL_ACTION", "noAutoRetry": True,
        })
        item = self.item()
        self.assertEqual(item["state"], "failed")
        self.assertTrue(item["needsHuman"])
        self.assertTrue(item["noAutoRetry"])
        self.assertEqual(item["lastErrorClass"], "JD_CUSTOMER_SERVICE_LOGIN_MANUAL_ACTION")
        self.assertFalse(item["completedToday"])

    def test_missing_rule_definition_for_a_monitored_key_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            rules_path = Path(tmp) / "autoimport_rules.json"
            rules_path.write_text(json.dumps({"rules": []}), encoding="utf-8")
            with patch("workflow.autoimport._rules_path", return_value=rules_path):
                with self.assertRaises(WorkflowApiError):
                    read_today_status(now=self.now)
