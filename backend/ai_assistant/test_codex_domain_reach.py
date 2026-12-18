"""Every dataset offered to Codex must be describable and exportable.

The catalog comes from the real TypeScript registry (Node/tsx required, as in
test_pi_export_http), so closing a source tool on pi_agent fails here. Only the
signed transport and the source rows are synthetic.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import codex_domain_datasets, datasets, pi_exports, pi_service as service, pi_worker as worker, tests as domain
from .pi_models import PiExport
from .policy import AiError, canonical

SHOP = {"platform": "京东", "shop": "合成店"}


def registry_catalog(role):
    command = {"mode": "catalog", "surface": "pi_agent",
               "principal": {"email": "reach@example.invalid", "displayName": "reach", "role": role, "scope": None}}
    done = subprocess.run([shutil.which("node"), "--import", os.getenv("PI_EXPORT_TSX_LOADER", "tsx"),
                           "tests/pi-export-http-client.ts"], cwd=Path(__file__).resolve().parents[2],
                          input=json.dumps(command) + "\n", capture_output=True, text=True, encoding="utf-8",
                          timeout=60, check=True)
    return json.loads(done.stdout)["entries"]


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class CodexDomainReachTests(TestCase):
    user = domain.AiDomainTests.user

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.entries = registry_catalog("admin")
        cls.analyst_entries = registry_catalog("analyst")

    def setUp(self):
        domain.AiDomainTests.setUp(self)
        self.model.generation_options_json = canonical({"openaiApiMode": "responses"})
        self.model.save()
        for patcher in (patch.dict(os.environ, {"AI_CODEX_DATASET_ENABLED": "true"}),
                        patch.object(datasets.transport, "catalog", side_effect=self.catalog),
                        patch.object(datasets.transport, "execute_tool", side_effect=self.execute)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def catalog(self, principal, surface):
        self.assertEqual(surface, "pi_agent")
        return self.entries if principal.role == "admin" else self.analyst_entries

    def execute(self, name, args, principal, *, surface, **kwargs):
        self.assertEqual(surface, "pi_agent")
        return {"toolName": name, "ok": True, "data": {"items": [{"id": 1}], "dataCutoffDate": "2026-12-17"}}

    def operation(self, actor, selection=None):
        payload = {"clientRequestId": "reach-session", "engine": "codex", **({"shopSelection": selection} if selection else {})}
        session = service.create_session(payload, actor)["session"]["id"]
        service.prompt(session, {"clientRequestId": "reach-prompt", "message": "合成"}, actor)
        return worker.claim()

    def request(self, op, actor, dataset, query):
        return pi_exports.consumer({"operation": "pi-export-start", "operationId": op.id, "dataset": dataset,
            "queryJson": canonical(query), "collection": "snapshot", "codexReference": True, "surface": "pi_agent"},
            actor, f"reach-{dataset}")

    def test_every_offered_dataset_is_described_and_exported(self):
        actor = self.user("reach@example.invalid", "admin", None)
        op = self.operation(actor)
        tool = next(e for e in self.entries if e["name"] == "request_codex_domain_dataset")
        offered = tool["inputSchema"]["properties"]["dataset"]["enum"]
        self.assertEqual(set(offered), set(codex_domain_datasets.DOMAIN_DATASETS))
        for dataset in offered:
            with self.subTest(dataset=dataset):
                schema = datasets.describe(actor, dataset, surface="pi_agent")["querySchema"]
                query = {key: "fixture" for key in schema["required"]}
                queued = self.request(op, actor, dataset, query)
                pi_exports.perform(pi_exports.claim())
                row = PiExport.objects.get(pk=queued["id"])
                self.assertEqual((row.status, row.error_code), ("succeeded", ""))
                self.assertEqual(json.loads(bytes(row.file.payload))["dataset"], dataset)

    def assert_refused(self, actor, selection=None):
        op = self.operation(actor, selection)
        with self.assertRaises(AiError) as caught:
            self.request(op, actor, "finance_analysis", {})
        self.assertEqual(caught.exception.status, 403)
        self.assertFalse(PiExport.objects.filter(operation=op).exists())

    def test_analyst_cannot_export(self):
        self.assert_refused(self.user("reach-analyst@example.invalid", "analyst", None))

    def test_locked_shop_admin_cannot_export(self):
        self.assert_refused(self.user("reach-shop@example.invalid", "admin", None), SHOP)
