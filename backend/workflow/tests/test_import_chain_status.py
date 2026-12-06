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
from workflow.automation_models import AutomationAttempt, AutomationLogicalRun
from workflow.import_chain_status import CATALOG, MAX_ROWS, read_today_status
from workflow.import_chain_views import today_status
from workflow.errors import WorkflowApiError


class ImportChainStatusTests(TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "n8n.sqlite3"
        self.ids = json.loads(CATALOG.read_text(encoding="utf8"))["workflowIds"]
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
        contract = json.loads(CATALOG.read_text(encoding="utf8"))["manualCompletion"][workflow]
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
from workflow.import_chain_status import read_today_status
from datetime import datetime, timezone
result = read_today_status(now=datetime(2026,9,10,2,tzinfo=timezone.utc))
print(json.dumps({'source': result['source'], 'completed': result['items'][0]['completedToday']}))
'''
        base = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}}
        base["PYTHONUTF8"] = "1"
        result = subprocess.run([sys.executable, "-c", code, str(self.path)], cwd=CATALOG.parents[1],
                                env=base, text=True, capture_output=True, timeout=15, check=True)
        self.assertEqual(json.loads(result.stdout), {"source": "n8n_execution_metadata", "completed": True})

    def test_inventory_manual_completion_requires_all_stages_and_successful_release(self):
        # The shared-helper chains are whichever catalog entries carry the
        # acquire/release pair, not a hand-copied name list: a chain that gains
        # or loses the helper must be covered here without editing this test.
        catalog = json.loads(CATALOG.read_text(encoding="utf8"))["manualCompletion"]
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
        contract = json.loads(CATALOG.read_text(encoding="utf8"))["manualCompletion"][workflow]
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
        catalog = json.loads(CATALOG.read_text(encoding="utf8"))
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
        catalog = json.loads(CATALOG.read_text(encoding="utf8"))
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
    """read_today_status's additional task-queue projection (方案第4阶段清理清单
    §1 item 2): reads AutomationLogicalRun/AutomationAttempt only (no n8n
    tables) for every ruleKey in import_chain_catalog.json's
    autoimportRuleKeys, independent of the n8n execution_entity read above."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.n8n_path = Path(self.temp.name) / "n8n.sqlite3"
        self.ids = json.loads(CATALOG.read_text(encoding="utf8"))["workflowIds"]
        with closing(sqlite3.connect(self.n8n_path)) as conn, conn:
            conn.execute('CREATE TABLE workflow_entity(id TEXT, active INTEGER, isArchived INTEGER)')
            conn.execute('CREATE TABLE execution_entity(id INTEGER PRIMARY KEY, workflowId TEXT, status TEXT, startedAt TEXT, stoppedAt TEXT, createdAt TEXT, deletedAt TEXT, mode TEXT)')
            conn.execute('CREATE TABLE execution_data(executionId INTEGER PRIMARY KEY, workflowData TEXT, data TEXT)')
            conn.executemany('INSERT INTO workflow_entity VALUES (?,1,0)', [(i,) for i in self.ids])
        self.setting = override_settings(N8N_STATUS_DATABASE_PATH=str(self.n8n_path))
        self.setting.enable()
        self.addCleanup(self.setting.disable)
        self.rules_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.rules_dir.cleanup)
        rules_path = Path(self.rules_dir.name) / "autoimport_rules.json"
        rules_path.write_text(json.dumps({"rules": [CUSTOMER_SERVICE_EQUIPMENT_RULE, *_OTHER_CUSTOMER_SERVICE_RULES]}), encoding="utf-8")
        patcher = patch("workflow.autoimport._rules_path", return_value=rules_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)  # 2026-12-05 10:00 Beijing

    def item(self, rule_key="jd-cs-equipment-daily"):
        result = read_today_status(now=self.now)
        return next(i for i in result["items"] if i["workflowId"] == f"autoimport-{rule_key}")

    def make_run(self, *, overall_status="pending_claim", plan_summary=None, plan_date=None):
        plan_date = plan_date or self.now.astimezone(ZoneInfo("Asia/Shanghai")).date()
        return AutomationLogicalRun.objects.create(
            chain_key="jd_customer_service", subject_key="jd-yiyong-director", plan_date=plan_date,
            business_range={}, trigger_source="schedule", overall_status=overall_status,
            plan_summary={"ruleKey": "jd-cs-equipment-daily", **(plan_summary or {})},
        )

    def make_attempt(self, run, *, started_at=None, finished_at=None):
        return AutomationAttempt.objects.create(
            logical_run=run, stage="claim",
            started_at=started_at or django_timezone.now(), finished_at=finished_at,
        )

    def test_no_run_today_is_no_record(self):
        item = self.item()
        self.assertEqual(item["state"], "no_record")
        self.assertFalse(item["completedToday"])
        self.assertEqual(item["origin"], "autoimport")
        self.assertTrue(item["active"])
        self.assertNotIn("partial", item)
        self.assertNotIn("needsHuman", item)

    def test_run_for_a_different_rule_key_is_no_record(self):
        # Same chain/subject/day, but plan_summary.ruleKey does not match --
        # must not be mistaken for this rule's own run.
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

    def test_finished_fully_succeeded_is_completed(self):
        run = self.make_run(overall_status="finished", plan_summary={"finalOutcome": "finished"})
        self.make_attempt(run, started_at=datetime(2026, 12, 5, 1, 0, tzinfo=timezone.utc),
                          finished_at=datetime(2026, 12, 5, 1, 30, tzinfo=timezone.utc))
        item = self.item()
        self.assertEqual(item["state"], "completed")
        self.assertTrue(item["completedToday"])
        self.assertEqual(item["completedAt"], "2026-12-05T09:30:00+08:00")
        self.assertEqual(item["executionId"], str(run.logical_run_id))
        self.assertNotIn("partial", item)

    def test_finished_partial_is_completed_with_partial_flag(self):
        run = self.make_run(overall_status="finished", plan_summary={"finalOutcome": "partial"})
        self.make_attempt(run, finished_at=django_timezone.now())
        item = self.item()
        self.assertEqual(item["state"], "completed")
        self.assertTrue(item["completedToday"])
        self.assertTrue(item["partial"])

    def test_failed_is_failed(self):
        self.make_run(overall_status="failed", plan_summary={"finalOutcome": "failed"})
        item = self.item()
        self.assertEqual(item["state"], "failed")
        self.assertFalse(item["completedToday"])
        self.assertNotIn("needsHuman", item)

    def test_needs_human_is_failed_with_needs_human_flag(self):
        self.make_run(overall_status="needs_human", plan_summary={"needsHumanReason": "JD_CUSTOMER_SERVICE_LOGIN_MANUAL_ACTION"})
        item = self.item()
        self.assertEqual(item["state"], "failed")
        self.assertTrue(item["needsHuman"])
        self.assertFalse(item["completedToday"])

    def test_disabled_rule_reports_active_false(self):
        rules_path = Path(self.rules_dir.name) / "autoimport_rules.json"
        rules_path.write_text(json.dumps({"rules": [{**CUSTOMER_SERVICE_EQUIPMENT_RULE, "enabled": False}, *_OTHER_CUSTOMER_SERVICE_RULES]}), encoding="utf-8")
        self.assertFalse(self.item()["active"])

    def test_n8n_items_and_autoimport_items_coexist_in_one_response(self):
        self.make_run(overall_status="finished", plan_summary={"finalOutcome": "finished"})
        result = read_today_status(now=self.now)
        workflow_ids = {i["workflowId"] for i in result["items"]}
        self.assertTrue(set(self.ids).issubset(workflow_ids))
        self.assertIn("autoimport-jd-cs-equipment-daily", workflow_ids)
        n8n_item = next(i for i in result["items"] if i["workflowId"] == self.ids[0])
        self.assertNotIn("origin", n8n_item)

    def test_n8n_failure_still_raises_without_touching_autoimport_read(self):
        # Spec says keep the simplest behaviour: an n8n-side failure still
        # raises before the autoimport projection is even attempted.
        with override_settings(N8N_STATUS_DATABASE_PATH=""):
            with self.assertRaises(WorkflowApiError):
                read_today_status(now=self.now)

    def test_missing_rule_definition_for_a_monitored_key_is_unavailable(self):
        rules_path = Path(self.rules_dir.name) / "autoimport_rules.json"
        rules_path.write_text(json.dumps({"rules": []}), encoding="utf-8")
        with self.assertRaises(WorkflowApiError):
            read_today_status(now=self.now)
