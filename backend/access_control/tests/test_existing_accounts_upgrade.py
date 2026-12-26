"""Accounts that existed before store scopes keep their role, range and status."""

from __future__ import annotations

from importlib import import_module

from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from access_control.models import AccessControlDataRevision, AppUser, StaffProfile
from access_control.service import update_user


ADMIN = "dengweizhang321@gmail.com"
NONE = {"warehouses": [], "channels": [], "platforms": []}
# One of each shape the management page could have saved before the upgrade.
EXISTING = [
    ("second.admin@example.test", "admin", "active", None),
    ("platform.viewer@example.test", "viewer", "active", {**NONE, "platforms": ["京东"]}),
    ("channel.analyst@example.test", "analyst", "active", {**NONE, "channels": ["渠道甲"], "warehouses": ["仓库甲"]}),
    ("stopped.operator@example.test", "operator", "disabled", None),
    ("nothing.viewer@example.test", "viewer", "active", dict(NONE)),
]


class ExistingAccountsKeepTheirPermissionsTests(TransactionTestCase):
    def _fixture_teardown(self):
        super()._fixture_teardown()
        # The flush also removes what 0001 seeds; put it back for whatever runs next.
        import_module("access_control.migrations.0001_initial").seed_contract(apps, None)

    def migrate(self, target):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate([("access_control", target)])

    def rows(self):
        return list(AppUser.objects.order_by("email").values_list("email", "role_id", "status", "scope", "version"))

    def tearDown(self):
        self.migrate(MigrationExecutor(connection).loader.graph.leaf_nodes("access_control")[0][1])
        super().tearDown()

    def test_upgrade_and_a_later_save_leave_role_range_and_status_alone(self):
        self.migrate("0001_initial")
        now = timezone.now()
        for email, role, status, scope in EXISTING:
            AppUser.objects.create(email=email, display_name="原账号", role_id=role, status=status,
                                   scope=scope, created_at=now, updated_at=now)
        before = self.rows()
        self.assertEqual(len(before), len(EXISTING) + AppUser.objects.filter(email=ADMIN).count())

        self.migrate("0003_staff_login_sessions")
        self.assertEqual(self.rows(), before)

        # Saving through the upgraded service, changing only the name, changes no permission.
        AccessControlDataRevision.objects.filter(domain="access-control").update(revision=1, source_digest="a" * 64)
        for index, (email, role, status, scope) in enumerate(EXISTING):
            with self.subTest(email=email):
                saved = update_user(email, {"displayName": "改个名字", "role": role, "status": status, "scope": scope,
                                            "expectedVersion": 1, "reason": "只改名称"},
                                    actor_email=ADMIN, actor_role="admin", request_id=f"upgrade-{index}")["user"]
                self.assertEqual((saved["role"], saved["status"], saved["scope"]), (role, status, scope))
                self.assertNotIn("pages", saved)
        self.assertFalse(StaffProfile.objects.exists())
