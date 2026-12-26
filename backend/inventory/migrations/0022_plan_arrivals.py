"""到货核销：四张新表和授权。只做结构变更，不读写任何既有业务数据。"""
from __future__ import annotations

import django.utils.timezone
from django.db import migrations, models


READER_ROLE = "teruisi_inventory_reader"
WRITER_ROLE = "teruisi_inventory_writer"
# 与 teruisi_backend/health.py 的 INVENTORY_WRITER_TABLE_PRIVILEGES 必须完全一致。
WRITER_PRIVILEGES = {
    "inventory_arrival_segments": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_arrival_allocations": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_arrival_overrides": ("SELECT", "INSERT", "UPDATE"),
    "inventory_arrival_states": ("SELECT", "INSERT", "UPDATE"),
}


def _role_exists(cursor, role: str) -> bool:
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [role])
    return cursor.fetchone() is not None


def _sequence(cursor, table: str):
    from psycopg import sql

    cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
    row = cursor.fetchone()
    if not row or not row[0]:
        return None
    return sql.SQL(".").join(sql.Identifier(part.strip('"')) for part in str(row[0]).split("."))


def grant(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        reader = _role_exists(cursor, READER_ROLE)
        writer = _role_exists(cursor, WRITER_ROLE)
        for table, privileges in WRITER_PRIVILEGES.items():
            name = sql.Identifier(table)
            sequence = _sequence(cursor, table)
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(name))
            if sequence is not None:
                cursor.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM PUBLIC").format(sequence))
            if reader:
                cursor.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(name, sql.Identifier(READER_ROLE)))
            if not writer:
                continue
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(name, sql.Identifier(WRITER_ROLE)))
            cursor.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                sql.SQL(",").join(map(sql.SQL, privileges)), name, sql.Identifier(WRITER_ROLE)))
            if sequence is not None:
                cursor.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                    sequence, sql.Identifier(WRITER_ROLE)))


class Migration(migrations.Migration):
    dependencies = [("inventory", "0021_bulk_hold_relock_exempt")]

    operations = [
        migrations.CreateModel(
            name="InventoryArrivalSegment",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("warehouse", models.CharField(max_length=240)),
                ("product_code", models.CharField(max_length=512)),
                ("segment_start", models.DateField()),
                ("segment_end", models.DateField()),
                ("start_batch_id", models.CharField(max_length=128)),
                ("end_batch_id", models.CharField(max_length=128)),
                ("opening_quantity", models.BigIntegerField()),
                ("closing_quantity", models.BigIntegerField()),
                ("outbound_quantity", models.BigIntegerField()),
                ("raw_quantity", models.BigIntegerField()),
                ("received_quantity", models.BigIntegerField()),
                ("status", models.CharField(max_length=16)),
                ("computed_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "inventory_arrival_segments",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("warehouse", "product_code", "segment_end"), name="inv_arrival_segment_uq"),
                    models.CheckConstraint(
                        condition=models.Q(("segment_start__lt", models.F("segment_end"))),
                        name="inv_arrival_segment_range_ck"),
                    models.CheckConstraint(
                        condition=models.Q(("received_quantity__gte", 0)), name="inv_arrival_segment_recv_ck"),
                    models.CheckConstraint(
                        condition=models.Q(("outbound_quantity__gte", 0)), name="inv_arrival_segment_out_ck"),
                    models.CheckConstraint(
                        condition=models.Q(("status__in", ["ok", "waiting_sales"])),
                        name="inv_arrival_segment_status_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="PlanArrivalAllocation",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("plan_id", models.CharField(db_index=True, max_length=128)),
                ("product_code", models.CharField(max_length=512)),
                ("source", models.CharField(max_length=16)),
                ("source_key", models.CharField(max_length=128)),
                ("arrival_date", models.DateField()),
                ("quantity", models.BigIntegerField()),
                ("computed_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "replenishment_plan_arrival_allocations",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plan_id", "source", "source_key"), name="inv_plan_arrival_alloc_uq"),
                    models.CheckConstraint(
                        condition=models.Q(("source__in", ["estimated", "manual"])),
                        name="inv_plan_arrival_source_ck"),
                    models.CheckConstraint(
                        condition=models.Q(("quantity__gt", 0)), name="inv_plan_arrival_qty_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="PlanArrivalOverride",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("plan_id", models.CharField(db_index=True, max_length=128)),
                ("kind", models.CharField(max_length=16)),
                ("active", models.BooleanField()),
                ("received_quantity", models.BigIntegerField(blank=True, null=True)),
                ("through_date", models.DateField(blank=True, null=True)),
                ("recognized_quantity", models.BigIntegerField(blank=True, null=True)),
                ("manual_quantity", models.BigIntegerField(blank=True, null=True)),
                ("manual_through_date", models.DateField(blank=True, null=True)),
                ("planned_quantity", models.BigIntegerField()),
                ("cancelled_quantity", models.BigIntegerField(default=0)),
                ("previous_received", models.BigIntegerField(blank=True, null=True)),
                ("previous_status", models.CharField(max_length=32)),
                ("next_status", models.CharField(max_length=32)),
                ("reason", models.CharField(blank=True, default="", max_length=500)),
                ("actor", models.CharField(max_length=320)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "replenishment_plan_arrival_overrides",
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("active", True)), fields=("plan_id",),
                        name="inv_plan_override_active_uq"),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("received_quantity__isnull", True),
                            models.Q(
                                ("received_quantity__gte", 0),
                                ("received_quantity__lte", models.F("planned_quantity"))),
                            _connector="OR",
                        ),
                        name="inv_plan_override_qty_ck"),
                    models.CheckConstraint(
                        condition=models.Q(("cancelled_quantity__gte", 0)), name="inv_plan_override_cancel_ck"),
                    models.CheckConstraint(
                        condition=models.Q(("kind__in", ["set", "clear", "close"])),
                        name="inv_plan_override_kind_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="InventoryArrivalState",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("warehouse", models.CharField(max_length=240)),
                ("product_code", models.CharField(max_length=512)),
                ("status", models.CharField(max_length=16)),
                ("rule_version", models.CharField(max_length=16)),
                ("plans_digest", models.CharField(max_length=64)),
                ("plan_ids", models.JSONField(default=list)),
                ("override_ids", models.JSONField(default=list)),
                ("source_token", models.CharField(blank=True, default="", max_length=64)),
                ("covered_through", models.DateField(blank=True, null=True)),
                ("sales_as_of", models.DateField(blank=True, null=True)),
                ("error_code", models.CharField(blank=True, default="", max_length=64)),
                ("computed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "inventory_arrival_states",
                "constraints": [
                    models.UniqueConstraint(fields=("warehouse", "product_code"), name="inv_arrival_state_uq"),
                ],
            },
        ),
        # 回退时表整体删除，授权随之消失。
        migrations.RunPython(grant, migrations.RunPython.noop),
    ]
