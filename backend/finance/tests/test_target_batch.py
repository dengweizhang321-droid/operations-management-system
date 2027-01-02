import json
from unittest.mock import patch

from django.test import TestCase
from django.urls import resolve, Resolver404

from finance.models import FinanceDataRevision, FinanceTarget, FinanceTargetDeletionAudit, FinanceWriteAuthority
from finance.target_service import batch_mutate_targets, upsert_target
from finance.urls import read_patterns
from sales.tests.factories import TEST_SECRET, signed_headers

from .factories import body_bytes


def _current_revision() -> str:
    row = FinanceDataRevision.objects.get(domain="finance")
    return f"{row.revision}:{row.source_digest[:12]}"


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
class FinanceTargetBatchTests(TestCase):
    def setUp(self):
        FinanceWriteAuthority.objects.filter(id=1).update(status="postgres")
        self.tm1 = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "天猫", "shopName": "天猫-志高亿用专卖店",
            "manager": "刘志坚", "salesTargetCents": 1_800_000_000, "profitTargetCents": 135_000_000,
            "grossMarginBps": 4_600, "promotionFeeRatioBps": 525,
        })[0]
        self.tm2 = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "天猫", "shopName": "天猫-志高丽力专卖店",
            "manager": "郑升华", "salesTargetCents": 1_400_000_000, "profitTargetCents": 120_000_000,
            "grossMarginBps": 4_650, "promotionFeeRatioBps": 550,
        })[0]
        self.jd1 = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "京东", "shopName": "京东-志高商用洗碗机旗舰店",
            "manager": "郑升华", "salesTargetCents": 100_000_000, "profitTargetCents": 10_000_000,
            "grossMarginBps": 4_850, "promotionFeeRatioBps": 900,
        })[0]

    def test_batch_delete_by_ids_is_atomic_and_writes_audits(self):
        before_rev = FinanceDataRevision.objects.get(domain="finance").revision
        with self.assertRaisesMessage(Exception, "已被其他人更新"):
            batch_mutate_targets({
                "action": "delete_targets",
                "scope": "ids",
                "reason": "批量清理错误录入",
                "targets": [
                    {"id": self.tm1["id"], "expectedVersion": 1},
                    {"id": self.tm2["id"], "expectedVersion": 99},
                ],
            }, "admin@example.invalid")
        self.assertEqual(FinanceTarget.objects.count(), 3)
        self.assertEqual(FinanceTargetDeletionAudit.objects.count(), 0)

        res = batch_mutate_targets({
            "action": "delete_targets",
            "scope": "ids",
            "reason": "批量清理错误录入",
            "targets": [
                {"id": self.tm1["id"], "expectedVersion": 1},
                {"id": self.tm2["id"], "expectedVersion": 1},
            ],
        }, "admin@example.invalid")
        self.assertEqual(res["deletedCount"], 2)
        self.assertEqual(FinanceTarget.objects.count(), 1)
        self.assertEqual(FinanceTargetDeletionAudit.objects.count(), 2)
        self.assertGreater(FinanceDataRevision.objects.get(domain="finance").revision, before_rev)

    def test_batch_delete_by_platform_and_all_period_enforces_revision_and_scope(self):
        # Create company-wide and category targets to verify they are NOT silently wiped.
        company_goal = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "", "shopName": "",
            "manager": "邓伟章", "salesTargetCents": 13_500_000_000, "profitTargetCents": 910_000_000,
            "grossMarginBps": 4_600, "promotionFeeRatioBps": 550,
        })[0]
        cat_goal = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "京东", "shopName": "京东-志高商用洗碗机旗舰店",
            "category": "洗碗机", "manager": "郑升华", "salesTargetCents": 50_000_000, "profitTargetCents": 5_000_000,
            "grossMarginBps": 4_850, "promotionFeeRatioBps": 900,
        })[0]

        # Stale revision must be rejected with 409.
        with self.assertRaisesMessage(Exception, "已被其他人更新"):
            batch_mutate_targets({
                "action": "delete_targets",
                "scope": "platform",
                "periodType": "year",
                "periodKey": "2027",
                "platform": "天猫",
                "expectedRevision": "0:000000000000",
                "reason": "过期版本测试",
            }, "admin@example.invalid")

        res_platform = batch_mutate_targets({
            "action": "delete_targets",
            "scope": "platform",
            "periodType": "year",
            "periodKey": "2027",
            "platform": "天猫",
            "expectedRevision": _current_revision(),
            "reason": "天猫组重定年度目标",
        }, "admin@example.invalid")
        self.assertEqual(res_platform["deletedCount"], 2)
        self.assertEqual(FinanceTarget.objects.filter(platform="京东", category="").count(), 1)

        with self.assertRaisesMessage(Exception, "确认词不匹配"):
            batch_mutate_targets({
                "action": "delete_targets",
                "scope": "all_period",
                "periodType": "year",
                "periodKey": "2027",
                "confirmPhrase": "错误确认词",
                "expectedRevision": _current_revision(),
                "reason": "全年重做",
            }, "admin@example.invalid")

        res_all = batch_mutate_targets({
            "action": "delete_targets",
            "scope": "all_period",
            "periodType": "year",
            "periodKey": "2027",
            "confirmPhrase": "清空2027全部目标",
            "expectedRevision": _current_revision(),
            "reason": "2027考核重定基线",
        }, "admin@example.invalid")
        self.assertEqual(res_all["deletedCount"], 1)
        # Company-wide and category goals must survive whole-shop wipe.
        self.assertTrue(FinanceTarget.objects.filter(id=company_goal["id"]).exists())
        self.assertTrue(FinanceTarget.objects.filter(id=cat_goal["id"]).exists())
        self.assertEqual(FinanceTargetDeletionAudit.objects.count(), 3)

    def test_batch_update_manager_handover_skips_noop_and_preserves_company_category(self):
        company_goal = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "", "shopName": "",
            "manager": "郑升华", "salesTargetCents": 100_000_000, "profitTargetCents": 10_000_000,
        })[0]
        cat_goal = upsert_target({
            "periodType": "year", "periodKey": "2027", "platform": "天猫", "shopName": "天猫-志高丽力专卖店",
            "category": "风扇", "manager": "郑升华", "salesTargetCents": 100_000_000, "profitTargetCents": 10_000_000,
        })[0]

        res = batch_mutate_targets({
            "action": "update_manager",
            "scope": "by_manager",
            "periodType": "year",
            "periodKey": "2027",
            "fromManager": "郑升华",
            "toManager": "新店长",
            "expectedRevision": _current_revision(),
        }, "admin@example.invalid")
        self.assertEqual(res["updatedCount"], 2)
        self.assertEqual(FinanceTarget.objects.filter(category="", manager="新店长").exclude(platform="").count(), 2)
        # Company-wide and category goals must stay untouched.
        self.assertEqual(FinanceTarget.objects.get(id=company_goal["id"]).manager, "郑升华")
        self.assertEqual(FinanceTarget.objects.get(id=cat_goal["id"]).manager, "郑升华")

        # No-op manager update on ids should NOT bump version or revision.
        rev_before = FinanceDataRevision.objects.get(domain="finance").revision
        res_noop = batch_mutate_targets({
            "action": "update_manager",
            "scope": "ids",
            "targets": [{"id": self.tm1["id"], "expectedVersion": 1}],
            "manager": "刘志坚",
        }, "admin@example.invalid")
        self.assertEqual(res_noop["updatedCount"], 0)
        self.assertEqual(FinanceTarget.objects.get(id=self.tm1["id"]).version, 1)
        self.assertEqual(FinanceDataRevision.objects.get(domain="finance").revision, rev_before)

        res_clear = batch_mutate_targets({
            "action": "update_manager",
            "scope": "ids",
            "targets": [{"id": self.tm1["id"], "expectedVersion": 1}],
            "manager": "",
        }, "admin@example.invalid")
        self.assertEqual(res_clear["updatedCount"], 1)
        self.assertEqual(FinanceTarget.objects.get(id=self.tm1["id"]).manager, "")
        self.assertEqual(FinanceTarget.objects.get(id=self.tm1["id"]).version, 2)

    def test_batch_endpoint_requires_unrestricted_admin_and_is_replay_fenced(self):
        payload = {
            "action": "update_manager",
            "scope": "ids",
            "targets": [{"id": self.tm1["id"], "expectedVersion": 1}],
            "manager": "交接人",
        }
        body = body_bytes(payload)
        url = "/api/finance/targets/batch"
        forbidden = self.client.post(
            url,
            data=body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers(url, method="POST", body=body, role="operator", request_id="batch-op"),
        )
        self.assertEqual(forbidden.status_code, 403)

        scoped_admin = self.client.post(
            url,
            data=body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers(
                url, method="POST", body=body, role="admin",
                scope={"warehouses": [], "channels": [], "platforms": ["天猫"]}, request_id="batch-scoped",
            ),
        )
        self.assertEqual(scoped_admin.status_code, 403)
        self.assertIn("无数据范围限制", scoped_admin.json()["error"])

        headers = signed_headers(url, method="POST", body=body, role="admin", request_id="batch-admin-1")
        first = self.client.post(url, data=body, content_type="application/json; charset=utf-8", headers=headers)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["updatedCount"], 1)

        replay = self.client.post(url, data=body, content_type="application/json; charset=utf-8", headers=headers)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay["X-Teruisi-Write-Replay"], "1")
        self.assertEqual(json.loads(replay.content)["updatedCount"], 1)

    def test_reader_service_does_not_mount_batch_route_and_enforces_batch_limit(self):
        # finance_reader must not expose /api/finance/targets/batch
        with self.assertRaises(Resolver404):
            resolve("/api/finance/targets/batch", urlconf=type("ReadOnlyUrls", (), {"urlpatterns": read_patterns}))

        # Over-limit > 500 ids must fail fast with 400
        too_many = [{"id": f"id-{i}", "expectedVersion": 1} for i in range(501)]
        with self.assertRaisesMessage(Exception, "1 到 500 项"):
            batch_mutate_targets({
                "action": "delete_targets",
                "scope": "ids",
                "reason": "超限测试",
                "targets": too_many,
            }, "admin@example.invalid")
