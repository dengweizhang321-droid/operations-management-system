"""备货计划留痕和应到门槛：两张只增表、分摊表两列、授权。只做结构变更。"""
from __future__ import annotations

import django.utils.timezone
from django.db import migrations, models


READER_ROLE = "teruisi_inventory_reader"
WRITER_ROLE = "teruisi_inventory_writer"
# 写入角色只能查和插，数据库层面改不了、删不掉。
NEW_TABLES = ("replenishment_plan_events", "replenishment_plan_baselines")
GROUP_READ_COLUMNS = (
    "id", "plan_ids", "target_group_name", "status", "claimed_by", "created_at", "delivered_at",
)


def grant(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT rolname FROM pg_roles WHERE rolname IN (%s, %s)", [READER_ROLE, WRITER_ROLE])
        roles = {row[0] for row in cursor.fetchall()}
        cursor.execute("SELECT pg_get_serial_sequence('replenishment_plan_events', 'id')")
        sequence = sql.SQL(".").join(
            sql.Identifier(part.strip('"')) for part in str(cursor.fetchone()[0]).split("."))
        cursor.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM PUBLIC").format(sequence))
        for table in NEW_TABLES:
            name = sql.Identifier(table)
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(name))
            if READER_ROLE in roles:
                cursor.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(name, sql.Identifier(READER_ROLE)))
            if WRITER_ROLE in roles:
                cursor.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(name, sql.Identifier(WRITER_ROLE)))
                cursor.execute(sql.SQL("GRANT SELECT,INSERT ON {} TO {}").format(name, sql.Identifier(WRITER_ROLE)))
        if WRITER_ROLE in roles:
            cursor.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(sequence, sql.Identifier(WRITER_ROLE)))
        if READER_ROLE in roles:
            # 分摊表在 0022 已整表授权，新列自动可读。群通知只给这几列，不给消息正文。
            cursor.execute(sql.SQL("GRANT SELECT ({}) ON inventory_replenishment_group_deliveries TO {}").format(
                sql.SQL(",").join(map(sql.Identifier, GROUP_READ_COLUMNS)), sql.Identifier(READER_ROLE)))


class Migration(migrations.Migration):
    dependencies = [("inventory", "0023_stock_in_quantity")]

    operations = [
        migrations.CreateModel(
            name="PlanEvent",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("plan_id", models.CharField(db_index=True, max_length=128)),
                ("action", models.CharField(max_length=24)),
                ("actor", models.CharField(blank=True, default="", max_length=320)),
                ("from_status", models.CharField(blank=True, default="", max_length=32)),
                ("to_status", models.CharField(blank=True, default="", max_length=32)),
                ("planned_before", models.BigIntegerField(blank=True, null=True)),
                ("planned_after", models.BigIntegerField(blank=True, null=True)),
                ("received_quantity", models.BigIntegerField(blank=True, null=True)),
                ("reason", models.CharField(blank=True, default="", max_length=500)),
                ("detail", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "replenishment_plan_events",
                "constraints": [models.CheckConstraint(
                    condition=models.Q(("action__in", [
                        "created", "edited", "confirmed", "completed", "cancelled", "dingtalk_synced"])),
                    name="inv_plan_event_action_ck")],
            },
        ),
        migrations.CreateModel(
            name="PlanArrivalBaseline",
            fields=[
                ("plan_id", models.CharField(max_length=128, primary_key=True, serialize=False)),
                ("lead_days", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("lead_source", models.CharField(blank=True, default="", max_length=16)),
                ("lead_set_at", models.DateTimeField(blank=True, null=True)),
                ("due_date", models.DateField(blank=True, null=True)),
                ("due_source", models.CharField(blank=True, default="", max_length=16)),
                ("grace_until", models.DateField()),
                ("recorded_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={"db_table": "replenishment_plan_baselines"},
        ),
        migrations.AddField(
            model_name="planarrivalallocation",
            name="basis",
            field=models.CharField(blank=True, default="", max_length=16),
        ),
        migrations.AddField(
            model_name="planarrivalallocation",
            name="uncertain",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="planarrivalallocation",
            name="doubts",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        # 人工记录表在 0022 已整表授权，新列自动可读写。
        migrations.AddField(
            model_name="planarrivaloverride",
            name="ledger",
            field=models.JSONField(blank=True, null=True),
        ),
        # 回退时表和列整体删除；群通知的按列授权保留也无害。
        migrations.RunPython(grant, migrations.RunPython.noop),
    ]
