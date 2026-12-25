"""Page and cost grants for store-bound accounts.

Adds one table and its grants; no existing row or column changes.

Rolling back the code: first disable every store-bound account and, in the same
request, unbind it (``unbindStores``) and put ``已停用`` in its platforms; the exact
request is in ``docs/lean-step5-shop-scope-20261226/REPORT.md``. Older code cannot
read a ``stores`` scope, and that one matches no platform even if the account is
enabled again. Then run
``REVOKE ALL ON access_control_staff_profiles FROM teruisi_access_control_reader,
teruisi_access_control_writer`` before publishing the older commit, because its
readiness check rejects grants on tables it does not know. The table itself can
stay; ``migrate access_control 0001`` drops it, but only while this file is absent
from the running copy afterwards, or the next migrate creates it again.
"""

from django.db import migrations, models
import django.db.models.deletion


TABLE = "access_control_staff_profiles"
GRANTS = (
    ("teruisi_access_control_reader", "SELECT"),
    ("teruisi_access_control_writer", "SELECT, INSERT, UPDATE"),
)


def grant_access(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for role, rights in GRANTS:
            cursor.execute("SELECT to_regrole(%s)", [role])
            if cursor.fetchone()[0] is not None:
                cursor.execute(f"REVOKE ALL ON {TABLE} FROM {role}")
                cursor.execute(f"GRANT {rights} ON {TABLE} TO {role}")


class Migration(migrations.Migration):
    dependencies = [("access_control", "0001_initial")]

    operations = [
        migrations.CreateModel(
            name="StaffProfile",
            fields=[
                ("user", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    related_name="staff_profile", serialize=False, to="access_control.appuser",
                )),
                ("job_label", models.CharField(blank=True, default="", max_length=20)),
                ("pages", models.JSONField(default=list)),
                ("can_view_cost", models.BooleanField(default=False)),
                ("updated_at", models.DateTimeField()),
                ("updated_by", models.CharField(max_length=320)),
            ],
            options={"db_table": "access_control_staff_profiles"},
        ),
        migrations.RunPython(grant_access, migrations.RunPython.noop),
    ]
