"""到货相关的授权和就绪检查。角色检查只能在 PostgreSQL 上跑，SQLite 测不出来。"""
from __future__ import annotations

from importlib import import_module
import unittest
from unittest.mock import patch

from django.apps import apps
from django.db import DatabaseError, connection, transaction
from django.test import SimpleTestCase, TestCase

from inventory import arrivals
from inventory.arrival_permissions import GROUP_DELIVERY_READ_COLUMNS, GROUP_DELIVERY_TABLE
from inventory.models import InventoryImportScopeHead, ReplenishmentPlanItem
from inventory.tests import test_arrivals as flow
from system_datasets.catalog import MANIFEST
from system_datasets.permissions import grant_columns
from teruisi_backend import health


READER = "teruisi_inventory_reader"
WRITER = "teruisi_inventory_writer"
ARRIVAL_TABLES = (
    "inventory_arrival_segments", "replenishment_plan_arrival_allocations",
    "replenishment_plan_arrival_overrides", "inventory_arrival_states",
    "replenishment_plan_events", "replenishment_plan_baselines",
)


class GroupDeliveryRegistrationTests(SimpleTestCase):
    def test_reader_checks_the_group_table_column_by_column(self):
        migration = import_module("inventory.migrations.0024_plan_evidence")
        self.assertEqual(GROUP_DELIVERY_READ_COLUMNS, migration.GROUP_READ_COLUMNS)
        self.assertNotIn(GROUP_DELIVERY_TABLE, health.REQUIRED_INVENTORY_COLUMNS)
        self.assertIn(GROUP_DELIVERY_TABLE, health.REQUIRED_INVENTORY_WRITER_COLUMNS)


class ArrivalDatasetManifestTests(SimpleTestCase):
    def test_every_column_of_the_arrival_tables_is_registered(self):
        # 中央授权按清单逐列发；后加的列漏登记，重跑授权脚本后读账号就读不到。
        specs = {item["table"]: item for item in MANIFEST["datasets"] if item["domain"] == "inventory"}
        for table in ARRIVAL_TABLES:
            model = apps.get_model("inventory", specs[table]["model"])
            self.assertEqual(
                set(specs[table]["fields"]) | set(specs[table]["excludedFields"]),
                {field.attname for field in model._meta.concrete_fields}, table)

    def test_columns_the_reader_needs_are_granted_without_being_exposed(self):
        # 中央授权会先收回再按清单发：读接口要用的列没登记，重跑后汇总和就绪检查都会失败。
        specs = {item["table"]: item for item in MANIFEST["datasets"] if item["domain"] == "inventory"}
        for table, needed in (("inventory_arrival_states", {"source_token"}),
                              (GROUP_DELIVERY_TABLE, set(GROUP_DELIVERY_READ_COLUMNS))):
            spec = specs[table]
            internal = spec.get("paginationOnlyFields", {})
            self.assertLessEqual(needed, set(spec["fields"]) | set(internal), table)
            self.assertFalse(set(internal) & set(spec["fields"]), table)


@unittest.skipUnless(connection.vendor == "postgresql", "需要 PostgreSQL 和真实角色")
class ArrivalRoleTests(TestCase):
    """迁移前角色要已经建好；授权在测试事务里做，结束后回滚。"""

    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_roles WHERE rolname IN (%s, %s)", [READER, WRITER])
            if cursor.fetchone()[0] != 2:
                self.skipTest("库存读写角色不存在")

    def test_reader_readiness_passes_with_only_the_migration_grants_on_new_tables(self):
        with connection.cursor() as cursor:
            # 旧表的授权由部署脚本做，这里补上；到货的表和群通知表只靠迁移授权。
            # 群通知表绝不能补整表权限，否则测不出按列授权的问题。
            for table in health.REQUIRED_INVENTORY_COLUMNS:
                if table not in {*ARRIVAL_TABLES, GROUP_DELIVERY_TABLE}:
                    cursor.execute(f'GRANT SELECT ON "{table}" TO {READER}')
            cursor.execute(f"SET ROLE {READER}")
            try:
                health._validate_inventory_schema(cursor, writer=False)
            finally:
                cursor.execute("RESET ROLE")

    def test_grants_match_the_readiness_registration(self):
        with connection.cursor() as cursor:
            for table in ARRIVAL_TABLES:
                for role, expected in ((READER, {"SELECT"}), (WRITER, set(health.INVENTORY_WRITER_TABLE_PRIVILEGES[table]))):
                    actual = set()
                    for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                        cursor.execute("SELECT has_table_privilege(%s, %s, %s)", [role, table, privilege])
                        if cursor.fetchone()[0]:
                            actual.add(privilege)
                    self.assertEqual(actual, expected, f"{role} {table}")
            cursor.execute("SELECT has_table_privilege(%s, %s, 'SELECT')", [READER, GROUP_DELIVERY_TABLE])
            self.assertFalse(cursor.fetchone()[0])
            cursor.execute(
                "SELECT column_name FROM information_schema.column_privileges "
                "WHERE grantee=%s AND table_name=%s AND privilege_type='SELECT'", [READER, GROUP_DELIVERY_TABLE])
            self.assertEqual({row[0] for row in cursor.fetchall()}, set(GROUP_DELIVERY_READ_COLUMNS))


@unittest.skipUnless(connection.vendor == "postgresql", "需要 PostgreSQL 和真实角色")
class ArrivalReaderEndpointTests(TestCase):
    """用真实读账号走到货读接口。授权照部署脚本：旧表整表读，按列授权的表只给那几列。"""

    at, publish = flow.ArrivalFlowTests.at, flow.ArrivalFlowTests.publish
    plan, ship = flow.ArrivalFlowTests.plan, flow.ArrivalFlowTests.ship

    def setUp(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_roles WHERE rolname=%s", [READER])
            if cursor.fetchone()[0] != 1:
                self.skipTest("库存读角色不存在")
        flow.ArrivalFlowTests.setUp(self)
        self.publish(-10, 0)
        self.publish(-9, 6)
        self.plan("A", -10, 10)
        self.ship(-1, 1, code="OTHER")
        ReplenishmentPlanItem.objects.filter(id="A").update(expected_arrival_date=self.at(-10))
        arrivals.recalculate(flow.OPERATOR, start=True)
        with connection.cursor() as cursor:
            # 库存状态表千万不能补整表权限，否则又测不出按列授权的问题。
            grant_columns(cursor, "inventory")
            for table in {*health.REQUIRED_INVENTORY_COLUMNS, "sales_data_revisions"}:
                if table not in {*ARRIVAL_TABLES, GROUP_DELIVERY_TABLE}:
                    cursor.execute(f'GRANT SELECT ON "{table}" TO {READER}')

    def as_reader(self, action):
        with connection.cursor() as cursor:
            cursor.execute(f"SET ROLE {READER}")
        try:
            return action()
        finally:
            with connection.cursor() as cursor:
                cursor.execute("RESET ROLE")

    def get(self, **query):
        with patch("inventory.views.verify_principal", return_value=flow.OPERATOR):
            return self.client.get("/api/inventory/replenishment/arrivals", query)

    def test_every_arrival_view_works_for_the_reader(self):
        def read():
            # 先确认这个账号确实读不了整行，和线上一致。
            with self.assertRaises(DatabaseError), transaction.atomic():
                list(InventoryImportScopeHead.objects.all())
            health._validate_inventory_arrival_read()
            return [self.get(view="summary"), self.get(view="plans", planIds="A"), self.get(view="detail", planId="A")]

        summary, plans, detail = self.as_reader(read)
        self.assertEqual([item.status_code for item in (summary, plans, detail)], [200, 200, 200])
        self.assertEqual((summary.json()["calculatedCount"], summary.json()["outdatedCount"]), (1, 0))
        self.assertEqual(plans.json()["items"][0]["receivedQuantity"], 6)
        self.assertTrue(detail.json()["segments"])
        # 读账号也要能看出库存换过了。
        self.publish(-8, 6)
        self.assertEqual(self.as_reader(lambda: self.get(view="summary")).json()["outdatedCount"], 1)
        # 晚到提醒只提数没落后的：补到昨天再读。
        self.publish(-1, 6)
        arrivals.recalculate(flow.OPERATOR)
        late = self.as_reader(lambda: self.get(view="late", date=self.at(-9).isoformat()))
        self.assertEqual((late.status_code, [item["outstandingQuantity"] for item in late.json()["items"]]), (200, [4]))

    def test_readiness_reports_a_column_the_reader_is_missing(self):
        with connection.cursor() as cursor:
            cursor.execute(f"REVOKE SELECT (generation) ON inventory_import_scope_heads FROM {READER}")

        def check():
            with self.assertRaises(health.ReadinessError) as caught, transaction.atomic():
                health._validate_inventory_arrival_read()
            return caught.exception.code

        self.assertEqual(self.as_reader(check), "inventory_reader_arrival_read_denied")
