from __future__ import annotations

import django.utils.timezone
from django.db import migrations, models


ROLE = "teruisi_inventory_reader"
WRITER_ROLE = "teruisi_inventory_writer"
TABLE = "inventory_bulk_holds"
COLUMNS = (
    "id",
    "warehouse_type",
    "shop_name",
    "sku_code",
    "product_code",
    "hold_reason",
    "note",
    "active",
    "created_by",
    "created_at",
    "released_at",
)


def _apply_reader_grant(schema_editor, template: str) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [ROLE])
        if cursor.fetchone() is None:
            return
        cursor.execute(
            sql.SQL(template).format(
                columns=sql.SQL(",").join(map(sql.Identifier, COLUMNS)),
                table=sql.Identifier(TABLE),
                role=sql.Identifier(ROLE),
            )
        )


def grant_reader(apps, schema_editor) -> None:
    _apply_reader_grant(schema_editor, "GRANT SELECT ({columns}) ON {table} TO {role}")


def revoke_reader(apps, schema_editor) -> None:
    _apply_reader_grant(schema_editor, "REVOKE SELECT ({columns}) ON {table} FROM {role}")


def _qualified_seq(seq_name: str):
    from psycopg import sql

    if "." in seq_name:
        schema, rel = seq_name.split(".", 1)
        return sql.SQL("{}.{}").format(
            sql.Identifier(schema.strip('"')),
            sql.Identifier(rel.strip('"')),
        )
    return sql.Identifier(seq_name.strip('"'))


def grant_writer(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(sql.Identifier(TABLE)))
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        cursor.execute(
            sql.SQL("REVOKE ALL ON {} FROM {}").format(
                sql.Identifier(TABLE), sql.Identifier(WRITER_ROLE)
            )
        )
        cursor.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE ON {} TO {}").format(
                sql.Identifier(TABLE), sql.Identifier(WRITER_ROLE)
            )
        )
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [TABLE])
        seq_row = cursor.fetchone()
        if seq_row and seq_row[0]:
            seq_ident = _qualified_seq(str(seq_row[0]))
            cursor.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM PUBLIC").format(seq_ident))
            cursor.execute(
                sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                    seq_ident, sql.Identifier(WRITER_ROLE)
                )
            )


def revoke_writer(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [TABLE])
        seq_row = cursor.fetchone()
        if seq_row and seq_row[0]:
            cursor.execute(
                sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                    _qualified_seq(str(seq_row[0])), sql.Identifier(WRITER_ROLE)
                )
            )
        cursor.execute(
            sql.SQL("REVOKE ALL ON {} FROM {}").format(
                sql.Identifier(TABLE), sql.Identifier(WRITER_ROLE)
            )
        )


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0019_jd_sku_mapping_reader_grants"),
    ]

    operations = [
        migrations.CreateModel(
            name="InventoryBulkHold",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("warehouse_type", models.CharField(max_length=32)),
                ("shop_name", models.CharField(default="", max_length=200)),
                ("sku_code", models.CharField(db_index=True, max_length=160)),
                ("product_code", models.CharField(db_index=True, default="", max_length=160)),
                ("hold_reason", models.CharField(default="manual_hold", max_length=32)),
                ("note", models.CharField(default="", max_length=1000)),
                ("active", models.BooleanField(db_index=True, default=True)),
                ("created_by", models.CharField(default="", max_length=320)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("released_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "inventory_bulk_holds",
                "indexes": [
                    models.Index(
                        fields=["active", "warehouse_type", "shop_name"],
                        name="inv_bulk_hold_scope_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("active", True)),
                        fields=("warehouse_type", "shop_name", "sku_code"),
                        name="inv_bulk_hold_active_uq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("warehouse_type__in", ["jd_self_operated", "own_warehouse"])),
                        name="inv_bulk_hold_wh_type_ck",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("hold_reason__in", ["manual_hold", "age_gt_180_lock", "slow_moving"])),
                        name="inv_bulk_hold_reason_ck",
                    ),
                ],
            },
        ),
        migrations.RunPython(grant_reader, revoke_reader),
        migrations.RunPython(grant_writer, revoke_writer),
    ]
