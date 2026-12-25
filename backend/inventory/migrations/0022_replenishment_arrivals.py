"""到货核销：新增三张表和一个参考字段。只做结构变更和授权，不读写任何既有业务数据。"""
from __future__ import annotations

import uuid

import django.utils.timezone
from django.db import migrations, models


READER = "teruisi_inventory_reader"
WRITER = "teruisi_inventory_writer"
BI_READER = "teruisi_bi_reader"
# 与 teruisi_backend/health.py 的 INVENTORY_WRITER_TABLE_PRIVILEGES 必须完全一致。
WRITER_PRIVILEGES = {
    "inventory_arrival_segments": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "inventory_plan_arrivals": ("SELECT", "INSERT", "DELETE"),
    "inventory_arrival_adjustments": ("SELECT", "INSERT", "UPDATE"),
}
STOCK_COLUMN = ("inventory_stock_lines", "inbound_request_quantity")


def _role_exists(cursor, role: str) -> bool:
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [role])
    return cursor.fetchone() is not None


def grant(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        writer = _role_exists(cursor, WRITER)
        reader = _role_exists(cursor, READER)
        for table, privileges in WRITER_PRIVILEGES.items():
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(sql.Identifier(table)))
            for role, exists in ((WRITER, writer), (READER, reader)):
                if exists:
                    cursor.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(
                        sql.Identifier(table), sql.Identifier(role)))
            if reader:
                cursor.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(READER)))
            if not writer:
                continue
            cursor.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                sql.SQL(",").join(map(sql.SQL, privileges)),
                sql.Identifier(table), sql.Identifier(WRITER)))
            if table == "inventory_arrival_adjustments":
                continue  # uuid primary key, no sequence
            cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
            row = cursor.fetchone()
            if row and row[0]:
                schema, sequence = (part.strip('"') for part in str(row[0]).split(".", 1))
                cursor.execute(sql.SQL("GRANT USAGE ON SEQUENCE {}.{} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(sequence), sql.Identifier(WRITER)))
        table, column = STOCK_COLUMN
        for role in (READER, BI_READER):
            if _role_exists(cursor, role):
                cursor.execute(sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                    sql.Identifier(column), sql.Identifier(table), sql.Identifier(role)))


def revoke(apps, schema_editor) -> None:
    # 回退时表和字段随后被删除，授权一并消失；这里只撤掉字段授权。
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    table, column = STOCK_COLUMN
    with schema_editor.connection.cursor() as cursor:
        for role in (READER, BI_READER):
            if _role_exists(cursor, role):
                cursor.execute(sql.SQL("REVOKE SELECT ({}) ON {} FROM {}").format(
                    sql.Identifier(column), sql.Identifier(table), sql.Identifier(role)))


class Migration(migrations.Migration):
    dependencies = [("inventory", "0021_bulk_hold_relock_exempt")]

    operations = [
        migrations.AddField(
            model_name="inventorystockline",
            name="inbound_request_quantity",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="ReplenishmentArrivalSegment",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("warehouse", models.CharField(max_length=100)),
                ("product_code", models.CharField(max_length=512)),
                ("start_date", models.DateField()),
                ("end_date", models.DateField()),
                ("start_quantity", models.BigIntegerField()),
                ("end_quantity", models.BigIntegerField()),
                ("outbound_quantity", models.BigIntegerField()),
                ("quantity", models.BigIntegerField()),
                ("unallocated_quantity", models.BigIntegerField(default=0)),
                ("outbound_complete", models.BooleanField(default=True)),
                ("computed_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "inventory_arrival_segments",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("warehouse", "product_code", "end_date"), name="inv_arrival_segment_uq"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ReplenishmentPlanArrival",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("plan_id", models.CharField(max_length=128)),
                ("source", models.CharField(default="stock_estimate", max_length=32)),
                ("source_ref", models.CharField(max_length=640)),
                ("from_date", models.DateField()),
                ("to_date", models.DateField()),
                ("quantity", models.BigIntegerField()),
                ("computed_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "inventory_plan_arrivals",
                "indexes": [models.Index(fields=["plan_id"], name="inv_plan_arrival_plan_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("source", "source_ref", "plan_id"), name="inv_plan_arrival_source_uq"
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="ReplenishmentArrivalAdjustment",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("plan_id", models.CharField(max_length=128)),
                ("kind", models.CharField(max_length=16)),
                ("quantity", models.BigIntegerField()),
                ("previous_quantity", models.BigIntegerField()),
                ("planned_quantity", models.BigIntegerField()),
                ("as_of_date", models.DateField(blank=True, null=True)),
                ("note", models.CharField(default="", max_length=500)),
                ("actor_email", models.CharField(default="", max_length=320)),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("superseded_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "inventory_arrival_adjustments",
                "indexes": [
                    models.Index(fields=["plan_id", "created_at"], name="inv_arrival_adjust_plan_idx")
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("active", True)),
                        fields=("plan_id",),
                        name="inv_arrival_adjust_active_uq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("kind__in", ["manual", "closed"])),
                        name="inv_arrival_adjust_kind_ck",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("quantity__gte", 0)), name="inv_arrival_adjust_qty_ck"
                    ),
                ],
            },
        ),
        migrations.RunPython(grant, revoke),
    ]
