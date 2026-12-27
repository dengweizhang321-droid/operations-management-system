"""DingTalk login identities, OAuth states, staff sessions, and access events.

Adds 4 tables and their PostgreSQL role grants; no existing rows or columns change.
"""

from django.db import migrations, models
import django.db.models.deletion


TABLES = (
    "access_control_login_identities",
    "access_control_login_states",
    "access_control_sessions",
    "access_control_access_events",
)
GRANTS = (
    ("teruisi_access_control_reader", {t: "SELECT" for t in TABLES}),
    ("teruisi_access_control_writer", {
        "access_control_login_identities": "SELECT, INSERT, UPDATE, DELETE",
        "access_control_login_states": "SELECT, INSERT, UPDATE",
        "access_control_sessions": "SELECT, INSERT, UPDATE",
        "access_control_access_events": "SELECT, INSERT, UPDATE, DELETE",
    }),
    # AI bot reads DingTalk identity bindings directly from the unified account table (SELECT only).
    ("teruisi_ai_reader", {"access_control_login_identities": "SELECT"}),
    ("teruisi_ai_writer", {"access_control_login_identities": "SELECT"}),
)


def grant_access(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for role, table_rights in GRANTS:
            cursor.execute("SELECT to_regrole(%s)", [role])
            if cursor.fetchone()[0] is not None:
                for table, rights in table_rights.items():
                    cursor.execute(f"REVOKE ALL ON {table} FROM {role}")
                    cursor.execute(f"GRANT {rights} ON {table} TO {role}")
                    if table == "access_control_access_events" and "INSERT" in rights:
                        cursor.execute("SELECT pg_get_serial_sequence('access_control_access_events', 'id')")
                        seq = cursor.fetchone()[0]
                        if seq:
                            cursor.execute(f"GRANT USAGE, SELECT ON SEQUENCE {seq} TO {role}")


class Migration(migrations.Migration):
    dependencies = [("access_control", "0002_staff_profiles")]

    operations = [
        migrations.CreateModel(
            name="LoginIdentity",
            fields=[
                ("user", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True,
                    related_name="login_identity", serialize=False, to="access_control.appuser",
                )),
                ("provider", models.CharField(default="dingtalk", max_length=24)),
                ("corp_id", models.CharField(max_length=128)),
                ("staff_id", models.CharField(max_length=128)),
                ("union_id", models.CharField(blank=True, default=None, max_length=128, null=True)),
                ("bot_enabled", models.BooleanField(default=False)),
                ("status", models.CharField(default="active", max_length=16)),
                ("updated_at", models.DateTimeField()),
                ("updated_by", models.CharField(max_length=320)),
            ],
            options={"db_table": "access_control_login_identities"},
        ),
        migrations.AddConstraint(
            model_name="loginidentity",
            constraint=models.UniqueConstraint(fields=("corp_id", "staff_id"), name="access_login_corp_staff_uniq"),
        ),
        migrations.AddConstraint(
            model_name="loginidentity",
            constraint=models.UniqueConstraint(fields=("corp_id", "union_id"), name="access_login_corp_union_uniq"),
        ),
        migrations.CreateModel(
            name="LoginState",
            fields=[
                ("state_hash", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("nonce_hash", models.CharField(max_length=64)),
                ("source_ip", models.CharField(blank=True, default="", max_length=64)),
                ("created_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("used_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={"db_table": "access_control_login_states"},
        ),
        migrations.CreateModel(
            name="StaffSession",
            fields=[
                ("token_hash", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("user_version", models.PositiveBigIntegerField()),
                ("created_at", models.DateTimeField()),
                ("expires_at", models.DateTimeField()),
                ("revoked_at", models.DateTimeField(blank=True, null=True)),
                ("revoke_reason", models.CharField(blank=True, default="", max_length=64)),
                ("ip", models.CharField(blank=True, default="", max_length=64)),
                ("user_agent", models.CharField(blank=True, default="", max_length=300)),
                ("user", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE, related_name="staff_sessions",
                    to="access_control.appuser",
                )),
            ],
            options={"db_table": "access_control_sessions"},
        ),
        migrations.AddIndex(
            model_name="staffsession",
            index=models.Index(fields=("user", "revoked_at"), name="access_sess_user_revoked_idx"),
        ),
        migrations.CreateModel(
            name="AccessEvent",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("user_email", models.CharField(blank=True, db_index=True, default="", max_length=320)),
                ("display_name_snapshot", models.CharField(blank=True, default="", max_length=200)),
                ("staff_id", models.CharField(blank=True, default="", max_length=128)),
                ("event_type", models.CharField(db_index=True, max_length=32)),
                ("reason", models.CharField(blank=True, default="", max_length=120)),
                ("page", models.CharField(blank=True, default="", max_length=64)),
                ("store_keys", models.JSONField(default=list)),
                ("ip", models.CharField(blank=True, default="", max_length=64)),
                ("occurred_at", models.DateTimeField(db_index=True)),
            ],
            options={"db_table": "access_control_access_events"},
        ),
        migrations.AddIndex(
            model_name="accessevent",
            index=models.Index(fields=("user_email", "occurred_at"), name="access_evt_email_time_idx"),
        ),
        migrations.RunPython(grant_access, migrations.RunPython.noop),
    ]
