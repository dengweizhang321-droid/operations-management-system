"""到货相关的授权和就绪检查。角色检查只能在 PostgreSQL 上跑，SQLite 测不出来。"""
from __future__ import annotations

from importlib import import_module
import unittest

from django.db import connection
from django.test import SimpleTestCase, TestCase

from inventory.arrival_permissions import GROUP_DELIVERY_READ_COLUMNS, GROUP_DELIVERY_TABLE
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
