import hashlib
import hmac
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import business_evidence as evidence, models as m, report_library as library, reports, tests as fixtures
from .policy import AiError, mutation
from .tests import signed_headers


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ReportDeleteContractTests(TestCase):
    user = fixtures.AiDomainTests.user
    call = fixtures.AiDomainTests.call

    def setUp(self):
        fixtures.AiDomainTests.setUp(self)
        self.admin = self.user("report-delete-owner@example.invalid", "admin", None)
        self.other_admin = self.user("report-delete-other@example.invalid", "admin", None)
        self.report_request = {
            "clientRequestId": "delete-report-client",
            "pipelineId": "weekly-pipeline",
            "expectedVersion": 0,
            "scope": {"platform": "京东", "shop": "合成店铺", "startDate": "2026-09-01", "endDate": "2026-09-07"},
            "dryRun": True,
        }

    def delete_call(self, path, principal, request_id):
        secret = "A-valid-isolated-signing-secret-13579-abcdefghijklmnopqrstuvwxyz"
        with (
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": secret}),
            override_settings(DJANGO_INTERNAL_SECRET=secret),
        ):
            headers = signed_headers(path, {}, principal, request_id)
            headers["X-Teruisi-Content-SHA256"] = hashlib.sha256(b"").hexdigest()
            message = "\n".join(
                [
                    "v1",
                    headers["X-Teruisi-Timestamp"],
                    headers["X-Teruisi-Request-Id"],
                    "DELETE",
                    path,
                    "",
                    headers["X-Teruisi-Content-SHA256"],
                    headers["X-Teruisi-Principal"],
                ]
            )
            headers["X-Teruisi-Signature"] = "v1=" + hmac.new(
                secret.encode(), message.encode(), hashlib.sha256
            ).hexdigest()
            return self.client.delete(path, headers=headers)

    def create_report(self, client_request_id="delete-report-client"):
        body = {**self.report_request, "clientRequestId": client_request_id}
        with patch("ai_assistant.transport.catalog", return_value=fixtures.CATALOG):
            return reports.create(body, self.admin)["item"]

    def test_report_library_remove_reference_guard_and_append_only_versioning(self):
        # Referenced template and skill cannot be removed while a pipeline still references them
        with self.assertRaises(AiError) as tpl_ctx:
            library.remove({"action": "delete", "kind": "templates", "id": "weekly-report", "expectedVersion": 0}, self.admin)
        self.assertEqual(tpl_ctx.exception.status, 409)

        with self.assertRaises(AiError) as skill_ctx:
            library.remove({"action": "delete", "kind": "skills", "id": "shop-diagnosis", "expectedVersion": 0}, self.admin)
        self.assertEqual(skill_ctx.exception.status, 409)

        # Removing the pipeline first succeeds and creates version 1 (append-only)
        removed_pipe = library.remove({"action": "delete", "kind": "pipelines", "id": "weekly-pipeline", "expectedVersion": 0}, self.admin)
        self.assertEqual(removed_pipe["deletedId"], "weekly-pipeline")
        self.assertEqual(removed_pipe["item"]["version"], 1)
        self.assertNotIn("weekly-pipeline", [p["id"] for p in removed_pipe["item"]["config"]["pipelines"]])
        self.assertEqual(m.AiLibraryRevision.objects.count(), 1)
        # Historical version 0 still keeps the removed pipeline
        self.assertIn("weekly-pipeline", [p["id"] for p in library.snapshot(0)["config"]["pipelines"]])

        # Stale expectedVersion rejected
        with self.assertRaises(AiError) as stale_ctx:
            library.remove({"action": "delete", "kind": "templates", "id": "weekly-report", "expectedVersion": 0}, self.admin)
        self.assertEqual(stale_ctx.exception.status, 409)

        # Now template is unreferenced and can be deleted via HTTP route
        res = self.call(
            "/api/ai/report-library",
            {"action": "delete", "kind": "templates", "id": "weekly-report", "expectedVersion": 1},
            self.admin,
            request_id="delete-template-http",
        )
        self.assertEqual(res.status_code, 200, res.content)
        payload = res.json()
        self.assertEqual(payload["deletedId"], "weekly-report")
        self.assertEqual(payload["item"]["version"], 2)
        self.assertNotIn("weekly-report", [t["id"] for t in payload["item"]["config"]["templates"]])

        # Deleting a non-existent item returns 404
        with self.assertRaises(AiError) as missing_ctx:
            library.remove({"action": "delete", "kind": "templates", "id": "weekly-report", "expectedVersion": 2}, self.admin)
        self.assertEqual(missing_ctx.exception.status, 404)

    def test_report_run_delete_protects_active_runs_and_hides_deleted(self):
        created = self.create_report("delete-active-guard")
        report = m.AiReportRun.objects.select_related("workflow").get(pk=created["id"])

        # Active statuses (queued, running, waiting_review) are protected with 409
        for active_status in ("queued", "running", "waiting_review"):
            with mutation(self.admin):
                m.AiWorkflowRuns.objects.filter(pk=report.workflow_id).update(status=active_status)
            with self.assertRaises(AiError) as ctx:
                reports.delete(report.id, self.admin)
            self.assertEqual(ctx.exception.status, 409)

        # Transition to terminal completed state -> owner isolation check first
        with mutation(self.admin):
            m.AiWorkflowRuns.objects.filter(pk=report.workflow_id).update(status="completed")
        with self.assertRaises(AiError) as other_ctx:
            reports.delete(report.id, self.other_admin)
        self.assertEqual(other_ctx.exception.status, 404)

        # Delete via HTTP DELETE endpoint succeeds
        res = self.delete_call(
            f"/api/ai/reports/{report.id}",
            self.admin,
            request_id="delete-report-http",
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.json()["deleted"])
        self.assertEqual(res.json()["id"], report.id)

        # Deleted report is hidden from listing and get() returns 404
        listing = reports.listing({"page": "1", "pageSize": "12"}, self.admin)
        self.assertNotIn(report.id, [item["id"] for item in listing["items"]])
        with self.assertRaises(AiError) as gone_ctx:
            reports.get(report.id, self.admin)
        self.assertEqual(gone_ctx.exception.status, 404)

        # Second delete is idempotent
        self.assertEqual(reports.delete(report.id, self.admin), {"deleted": True, "id": report.id})

    def test_business_evidence_delete_protects_collecting_and_hides_deleted(self):
        query = {
            "platform": "京东",
            "shop": "京东一店",
            "channel": "京东-京东一店",
            "startDate": "2026-08-01",
            "endDate": "2026-08-01",
        }
        created = evidence.create(
            {"clientRequestId": "delete-evidence-client", "sources": [{"key": "sales", "domain": "sales", "query": query}]},
            self.admin,
        )
        run_id = created["item"]["id"]

        # Collecting run is protected with 409
        with self.assertRaises(AiError) as active_ctx:
            evidence.delete(run_id, self.admin)
        self.assertEqual(active_ctx.exception.status, 409)

        # Cancel run so it becomes terminal
        evidence.finish(run_id, {"expectedVersion": 1, "action": "cancel"}, self.admin)

        # Owner isolation: another admin cannot delete it
        with self.assertRaises(AiError) as other_ctx:
            evidence.delete(run_id, self.other_admin)
        self.assertEqual(other_ctx.exception.status, 404)

        # Delete via HTTP DELETE endpoint succeeds
        res = self.delete_call(
            f"/api/ai/business-evidence/{run_id}",
            self.admin,
            request_id="delete-evidence-http",
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.json()["deleted"])
        self.assertEqual(res.json()["id"], run_id)

        # Deleted evidence run is hidden from listing and get_run() raises 404
        listed = evidence.listing({"page": "1", "pageSize": "10"}, self.admin)
        self.assertNotIn(run_id, [item["id"] for item in listed["items"]])
        with self.assertRaises(AiError) as gone_ctx:
            evidence.get_run(run_id, self.admin)
        self.assertEqual(gone_ctx.exception.status, 404)
