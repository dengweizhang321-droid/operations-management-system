import json
from io import StringIO

from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from finance.errors import FinanceApiError
from finance.models import FinanceDataRevision, FinanceErpTarget, FinanceTarget, FinanceWriteAuthority
from finance.target_service import _bump_revision


class MergeErpTargetsTests(TestCase):
    def setUp(self):
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS finance_source_revision_required DEFERRED")
        FinanceWriteAuthority.objects.filter(pk=1).update(status="postgres")

    def legacy(self, identifier, shop, amount, *, platform="京东", kind="month", period="2026-10"):
        now = timezone.now()
        row = FinanceErpTarget.objects.create(
            id=identifier, period_type=kind, period_key=period, platform=platform if shop else "",
            shop_name=shop, sales_target_cents=amount, version=3, created_at=now, updated_at=now,
            updated_by="admin@example.test",
        )
        # PostgreSQL requires every legacy-table write to carry a revision bump.
        _bump_revision(f"test-seed:{identifier}")
        return row

    def master(self, identifier, shop, amount, **extra):
        values = {"id": identifier, "period_type": "month", "period_key": "2026-10", "platform": "京东",
                  "shop_name": shop, "category": "", "sales_target_cents": amount, "version": 1,
                  "created_at": "2026-10-01T00:00:00+00:00", "updated_at": "2026-10-01T00:00:00+00:00"}
        values.update(extra)
        return FinanceTarget.objects.create(**values)

    def run_command(self, *args):
        output = StringIO()
        call_command("merge_erp_targets", *args, stdout=output)
        return json.loads(output.getvalue())

    def seed(self):
        self.legacy("new", "新店", 100)
        self.legacy("fill", "补填店", 200)
        self.legacy("clash", "冲突店", 300)
        self.legacy("same", "一致店", 400)
        self.legacy("taken", "撞号店", 500)
        self.legacy("company", "", 900, kind="year", period="2026")
        self.master("m-fill", "补填店", 0, profit_target_cents=11, gross_margin_bps=22, small_margin_bps=33,
                    inventory_cleanup_target_cents=44, promotion_fee_ratio_bps=55,
                    stagnant_inventory_target_cents=66, manager="张三")
        self.master("m-clash", "冲突店", 301)
        self.master("m-same", "一致店", 400)
        self.master("taken", "别的店", 7, period_key="2026-09")

    def snapshot(self):
        return list(FinanceTarget.objects.order_by("id").values())

    def test_default_is_read_only(self):
        self.seed()
        before = self.snapshot()
        revisions = list(FinanceDataRevision.objects.values())
        for args in ((), ("--dry-run",)):
            report = self.run_command(*args)
            self.assertEqual(report["mode"], "dry-run")
            self.assertEqual(report["counts"], {"created": 3, "filled": 1, "unchanged": 1, "conflicts": 1, "skipped": 0})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(FinanceDataRevision.objects.values()), revisions)

    def test_apply_is_lossless_and_idempotent(self):
        self.seed()
        report = self.run_command("--apply")
        self.assertEqual(report["counts"]["created"], 3)
        created = FinanceTarget.objects.get(id="new")
        self.assertEqual((created.sales_target_cents, created.version, created.category), (100, 3, ""))
        self.assertIsInstance(created.created_at, str)
        company = FinanceTarget.objects.get(id="company")
        self.assertEqual((company.platform, company.shop_name, company.sales_target_cents), ("", "", 900))
        filled = FinanceTarget.objects.get(id="m-fill")
        self.assertEqual((filled.sales_target_cents, filled.version, filled.manager), (200, 2, "张三"))
        self.assertEqual(
            (filled.profit_target_cents, filled.gross_margin_bps, filled.small_margin_bps,
             filled.inventory_cleanup_target_cents, filled.promotion_fee_ratio_bps,
             filled.stagnant_inventory_target_cents), (11, 22, 33, 44, 55, 66))
        self.assertEqual(FinanceTarget.objects.get(id="m-clash").sales_target_cents, 301)
        self.assertEqual(report["conflicts"][0]["legacySalesTargetCents"], 300)
        mapping = report["idMappings"][0]
        self.assertEqual(mapping["legacyId"], "taken")
        self.assertEqual(FinanceTarget.objects.get(id=mapping["masterId"]).shop_name, "撞号店")
        self.assertEqual(FinanceTarget.objects.get(id="taken").sales_target_cents, 7)
        self.assertEqual(FinanceErpTarget.objects.count(), 6)

        after = self.snapshot()
        revisions = list(FinanceDataRevision.objects.values())
        again = self.run_command("--apply")
        self.assertEqual(again["counts"], {"created": 0, "filled": 0, "unchanged": 5, "conflicts": 1, "skipped": 0})
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(list(FinanceDataRevision.objects.values()), revisions)

    def test_apply_requires_write_authority(self):
        self.legacy("new", "新店", 100)
        FinanceWriteAuthority.objects.filter(pk=1).update(status="d1")
        with self.assertRaises(FinanceApiError):
            call_command("merge_erp_targets", "--apply", stdout=StringIO())
        self.assertEqual(FinanceTarget.objects.count(), 0)
