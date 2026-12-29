"""备货自动提交审批网页开关的持久化、鉴权、乐观锁、幂等重放与 fail-closed 测试。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from inventory import replenishment_table as table_module
from inventory.models import InventoryDataRevision, InventoryWriteAuthority


TEST_SECRET = "s" * 40
URL = "/api/inventory/replenishment/approval-settings"
ADMIN_EMAIL = "admin@example.test"


def signed_headers(
    path: str,
    *,
    method: str = "GET",
    body: bytes = b"",
    request_id: str | None = None,
    email: str = ADMIN_EMAIL,
    role: str = "admin",
    scope: object = None,
) -> dict[str, str]:
    principal = {"email": email, "displayName": "测试用户", "role": role, "scope": scope}
    encoded = base64.urlsafe_b64encode(json.dumps(principal, ensure_ascii=False).encode()).decode().rstrip("=")
    path_only, _, query = path.partition("?")
    stamp = str(int(time.time()))
    req_id = request_id or f"approval-settings-{uuid.uuid4().hex}"
    digest = hashlib.sha256(body).hexdigest()
    canonical = "\n".join(["v1", stamp, req_id, method, path_only, query, digest, encoded])
    signature = "v1=" + hmac.new(TEST_SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "X-Teruisi-Principal": encoded,
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": digest,
        "X-Teruisi-Signature": signature,
    }


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class ReplenishmentApprovalSettingsTests(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("11111111-1111-4111-8111-111111111111"),
            cutover_id="inventory-approval-settings-test",
            migration_verify_run_id="inventory-apply-" + "1" * 32,
            activated_at=timezone.now(),
        )
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.override_path = Path(self._tmp.name) / "dingtalk-replenishment.local.json"
        env_patch = patch.dict(
            os.environ,
            {"TERUISI_DINGTALK_REPLENISHMENT_SWITCHES_PATH": str(self.override_path)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def get_settings(self, query: str = "", **auth):
        path = f"{URL}?{query}" if query else URL
        return self.client.get(path, headers=signed_headers(path, method="GET", **auth))

    def patch_settings(self, payload: object, *, query: str = "", request_id: str | None = None, **auth):
        path = f"{URL}?{query}" if query else URL
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.client.patch(
            path,
            data=body,
            content_type="application/json",
            headers=signed_headers(path, method="PATCH", body=body, request_id=request_id, **auth),
        )

    def test_reads_base_config_when_no_override_file_exists(self):
        self.assertFalse(self.override_path.exists())
        response = self.get_settings()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertRegex(response["X-Inventory-Data-Revision"], r"^\d+:[a-f0-9]{12}$")
        self.assertEqual(
            response.json(),
            {
                "config": {
                    "enabled": True,
                    "systemLaunch": False,
                    "version": 0,
                    "updatedAt": None,
                    "updatedBy": None,
                    "source": "default",
                    "workflowId": "G-FLOW-1039BC3A7DD3212C7D5D000Z",
                    "baseName": "备货计划进销存表",
                    "tableName": "备货管理",
                    "canWrite": True,
                }
            },
        )
        self.assertEqual(table_module.switches(), {"enabled": True, "systemLaunch": False})

    def test_admin_patch_persists_and_updates_switches_in_real_time(self):
        before_rev = InventoryDataRevision.objects.get(domain="inventory").revision

        # 1) 默认开启(半自动) -> 关闭
        r1 = self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 0})
        self.assertEqual(r1.status_code, 200, r1.content)
        c1 = r1.json()["config"]
        self.assertEqual((c1["enabled"], c1["systemLaunch"], c1["version"], c1["source"]), (False, False, 1, "override"))
        self.assertEqual(c1["updatedBy"], ADMIN_EMAIL)
        self.assertIsInstance(c1["updatedAt"], str)
        self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
        self.assertEqual(self.override_path.stat().st_mode & 0o777, 0o600)

        # 2) 关 -> 开(半自动)
        r2 = self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 1})
        self.assertEqual(r2.status_code, 200, r2.content)
        c2 = r2.json()["config"]
        self.assertEqual((c2["enabled"], c2["systemLaunch"], c2["version"]), (True, False, 2))
        self.assertEqual(table_module.switches(), {"enabled": True, "systemLaunch": False})

        # 3) 半自动 -> 全自动
        r3 = self.patch_settings({"enabled": True, "systemLaunch": True, "expectedVersion": 2})
        self.assertEqual(r3.status_code, 200, r3.content)
        c3 = r3.json()["config"]
        self.assertEqual((c3["enabled"], c3["systemLaunch"], c3["version"]), (True, True, 3))
        self.assertEqual(table_module.switches(), {"enabled": True, "systemLaunch": True})

        # 4) 再关闭
        r4 = self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 3})
        self.assertEqual(r4.status_code, 200, r4.content)
        c4 = r4.json()["config"]
        self.assertEqual((c4["enabled"], c4["systemLaunch"], c4["version"]), (False, False, 4))
        self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})

        after_rev = InventoryDataRevision.objects.get(domain="inventory").revision
        self.assertEqual(after_rev, before_rev + 4)

        # GET 读回一致
        get_resp = self.get_settings()
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.json()["config"], c4)

    def test_system_launch_without_enabled_and_invalid_payloads_return_400(self):
        response = self.patch_settings({"enabled": False, "systemLaunch": True, "expectedVersion": 0})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("总开关", response.json()["error"])
        self.assertFalse(self.override_path.exists())

        invalid_payloads = [
            {},
            {"enabled": True, "systemLaunch": False},
            {"enabled": True, "systemLaunch": False, "expectedVersion": 0, "extra": 1},
            {"enabled": "true", "systemLaunch": False, "expectedVersion": 0},
            {"enabled": True, "systemLaunch": 1, "expectedVersion": 0},
            {"enabled": True, "systemLaunch": False, "expectedVersion": -1},
            {"enabled": True, "systemLaunch": False, "expectedVersion": True},
            {"enabled": True, "systemLaunch": False, "expectedVersion": "0"},
        ]
        for bad in invalid_payloads:
            with self.subTest(bad=bad):
                res = self.patch_settings(bad)
                self.assertEqual(res.status_code, 400, res.content)

        # GET and PATCH with unknown query params
        res = self.get_settings(query="foo=1")
        self.assertEqual(res.status_code, 400, res.content)
        res_patch = self.patch_settings(
            {"enabled": True, "systemLaunch": False, "expectedVersion": 0},
            query="foo=1",
        )
        self.assertEqual(res_patch.status_code, 400, res_patch.content)
        self.assertFalse(self.override_path.exists())

    def test_version_conflict_returns_409(self):
        first = self.patch_settings({"enabled": True, "systemLaunch": True, "expectedVersion": 0})
        self.assertEqual(first.status_code, 200, first.content)

        stale = self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 0})
        self.assertEqual(stale.status_code, 409, stale.content)
        self.assertEqual(stale.json()["code"], "version_conflict")
        self.assertEqual(table_module.switches(), {"enabled": True, "systemLaunch": True})
        self.assertEqual(self.get_settings().json()["config"]["version"], 1)

    def test_same_request_id_replays_idempotently_without_bumping_version(self):
        req_id = "approval-settings-idempotent-1"
        payload = {"enabled": True, "systemLaunch": True, "expectedVersion": 0}
        first = self.patch_settings(payload, request_id=req_id)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertNotIn("X-Teruisi-Write-Replay", first)
        rev_after_first = InventoryDataRevision.objects.get(domain="inventory").revision

        second = self.patch_settings(payload, request_id=req_id)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second["X-Teruisi-Write-Replay"], "1")
        self.assertEqual(second.json(), first.json())
        self.assertEqual(second.json()["config"]["version"], 1)
        self.assertEqual(InventoryDataRevision.objects.get(domain="inventory").revision, rev_after_first)

    def test_corrupted_override_fails_closed_for_switches_and_returns_503_for_api(self):
        corrupted_cases = [
            "",
            "{not-valid-json",
            "[]",
            json.dumps({"enabled": True, "systemLaunch": False}),
            json.dumps({"enabled": True, "systemLaunch": False, "version": 1, "extra": 1}),
            json.dumps({"enabled": False, "systemLaunch": True, "version": 1}),
            json.dumps({"enabled": "yes", "systemLaunch": False, "version": 1}),
            json.dumps({"enabled": True, "systemLaunch": 1, "version": 1}),
            json.dumps({"enabled": True, "systemLaunch": False, "version": 0}),
            json.dumps({"enabled": True, "systemLaunch": False, "version": True}),
            json.dumps({"enabled": True, "systemLaunch": False, "version": "1"}),
            json.dumps({"enabled": True, "systemLaunch": False, "version": 1, "updatedAt": 12345}),
            json.dumps({"enabled": True, "systemLaunch": False, "version": 1, "updatedBy": ["a"]}),
        ]
        for content in corrupted_cases:
            with self.subTest(content=content):
                self.override_path.write_text(content, encoding="utf-8")
                with self.assertLogs("inventory.replenishment_table", level="WARNING"):
                    self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
                get_resp = self.get_settings()
                self.assertEqual(get_resp.status_code, 503, get_resp.content)
                self.assertEqual(get_resp.json()["code"], "service_unavailable")
                patch_resp = self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 1})
                self.assertEqual(patch_resp.status_code, 503, patch_resp.content)
                self.assertEqual(patch_resp.json()["code"], "service_unavailable")

        # 超大文件（> 65536 字节）拒绝
        oversized = json.dumps({
            "version": 1,
            "enabled": True,
            "systemLaunch": False,
            "updatedBy": "x" * 70_000,
        })
        self.override_path.write_text(oversized, encoding="utf-8")
        with self.assertLogs("inventory.replenishment_table", level="WARNING"):
            self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
        self.assertEqual(self.get_settings().status_code, 503)
        self.assertEqual(self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 1}).status_code, 503)

        # 活软链拒绝
        real_file = Path(self._tmp.name) / "real-target.json"
        real_file.write_text(
            json.dumps({"version": 1, "enabled": True, "systemLaunch": True}),
            encoding="utf-8",
        )
        self.override_path.unlink()
        self.override_path.symlink_to(real_file)
        with self.assertLogs("inventory.replenishment_table", level="WARNING"):
            self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
        self.assertEqual(self.get_settings().status_code, 503)
        self.assertEqual(self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 1}).status_code, 503)

        # 悬空软链拒绝
        self.override_path.unlink()
        self.override_path.symlink_to(Path(self._tmp.name) / "does-not-exist.json")
        with self.assertLogs("inventory.replenishment_table", level="WARNING"):
            self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
        self.assertEqual(self.get_settings().status_code, 503)
        self.assertEqual(self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 0}).status_code, 503)

        # 目录覆盖同名路径导致不可读：switches fail-closed，API 返回 503
        self.override_path.unlink()
        self.override_path.mkdir()
        with self.assertLogs("inventory.replenishment_table", level="WARNING"):
            self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
        self.assertEqual(self.get_settings().status_code, 503)
        self.assertEqual(self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 0}).status_code, 503)

    def test_relative_switches_path_env_fails_closed_for_switches_and_503_for_api(self):
        with patch.dict(os.environ, {"TERUISI_DINGTALK_REPLENISHMENT_SWITCHES_PATH": "relative/path.json"}):
            with self.assertLogs("inventory.replenishment_table", level="WARNING"):
                self.assertEqual(table_module.switches(), {"enabled": False, "systemLaunch": False})
            self.assertEqual(self.get_settings().status_code, 503)
            self.assertEqual(self.patch_settings({"enabled": True, "systemLaunch": False, "expectedVersion": 0}).status_code, 503)

    def test_bump_revision_failure_does_not_write_override_file(self):
        self.assertFalse(self.override_path.exists())
        with patch.object(table_module, "bump_revision", side_effect=RuntimeError("db_boom")):
            res = self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 0})
        self.assertEqual(res.status_code, 500)
        self.assertFalse(self.override_path.exists())

    def test_non_admin_and_scoped_admin_are_rejected_with_403(self):
        for role in ("viewer", "analyst", "operator"):
            with self.subTest(role=role):
                self.assertEqual(self.get_settings(role=role).status_code, 403)
                self.assertEqual(
                    self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 0}, role=role).status_code,
                    403,
                )

        scoped_platform = {"warehouses": [], "channels": [], "platforms": ["京东"]}
        self.assertEqual(self.get_settings(role="admin", scope=scoped_platform).status_code, 403)
        self.assertEqual(
            self.patch_settings(
                {"enabled": False, "systemLaunch": False, "expectedVersion": 0},
                role="admin",
                scope=scoped_platform,
            ).status_code,
            403,
        )

    def test_process_role_isolation_rejects_wrong_methods_with_405(self):
        with override_settings(DJANGO_PROCESS_ROLE="inventory_reader"):
            res_patch = self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 0})
            self.assertEqual(res_patch.status_code, 405, res_patch.content)
            self.assertEqual(res_patch["Allow"], "GET")
            res_get = self.get_settings()
            self.assertEqual(res_get.status_code, 200, res_get.content)

        with override_settings(
            DJANGO_PROCESS_ROLE="inventory_writer",
            INVENTORY_WRITE_AUTHORITY_EPOCH="11111111-1111-4111-8111-111111111111",
            INVENTORY_WRITE_CUTOVER_ID="inventory-approval-settings-test",
        ):
            res_get = self.get_settings()
            self.assertEqual(res_get.status_code, 405, res_get.content)
            self.assertEqual(res_get["Allow"], "PATCH")
            res_patch = self.patch_settings({"enabled": False, "systemLaunch": False, "expectedVersion": 0})
            self.assertEqual(res_patch.status_code, 200, res_patch.content)
