from django.test import TestCase

from market.models import MarketMasterAuditLog, MarketNetshopProjectionControl
from market.projection import execute_projection_command
from sales.auth import Principal


PRINCIPAL = Principal("market-netshop-projection@teruisi.internal", "同步器", "admin", None)


class MarketProjectionCheckRevisionTests(TestCase):
    def test_check_revision_returns_active_only_when_matching_and_not_syncing(self):
        rev_a = "12:abcdef012345"
        rev_b = "13:fedcba543210"
        MarketNetshopProjectionControl.objects.update_or_create(
            id=1,
            defaults={
                "active_revision": rev_a,
                "active_total": 42,
                "syncing_revision": "",
                "syncing_total": 0,
                "syncing_offset": 0,
            },
        )
        before_audits = MarketMasterAuditLog.objects.count()

        matched = execute_projection_command({"action": "check_revision", "sourceRevision": rev_a}, PRINCIPAL)
        self.assertEqual(matched["status"], "active")
        self.assertEqual(matched["activeRevision"], rev_a)
        self.assertEqual(matched["activeTotal"], 42)
        self.assertEqual(MarketMasterAuditLog.objects.count(), before_audits)

        changed = execute_projection_command({"action": "check_revision", "sourceRevision": rev_b}, PRINCIPAL)
        self.assertEqual(changed["status"], "syncing")

        # 若当前仍有未完成的半途同步，即使 active_revision 匹配也必须返回 syncing 以续接/清理。
        MarketNetshopProjectionControl.objects.filter(id=1).update(syncing_revision=rev_b, syncing_total=100)
        in_progress = execute_projection_command({"action": "check_revision", "sourceRevision": rev_a}, PRINCIPAL)
        self.assertEqual(in_progress["status"], "syncing")
        self.assertEqual(MarketMasterAuditLog.objects.count(), before_audits)
