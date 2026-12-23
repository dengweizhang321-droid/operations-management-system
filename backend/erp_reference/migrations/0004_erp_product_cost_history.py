from __future__ import annotations

import django.utils.timezone
from django.db import migrations, models

ROLE = "teruisi_erp_reference_reader"
WRITER_ROLE = "teruisi_erp_reference_writer"
GRANTS = (
    (
        "erp_product_cost_history",
        (
            "id",
            "product_code",
            "effective_from",
            "effective_to",
            "unit_cost_cents",
            "cost_currency",
            "source_kind",
            "source_ref",
            "created_by",
            "created_at",
        ),
    ),
)


def _apply(schema_editor, template: str) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [ROLE])
        if cursor.fetchone() is None:
            return
        for table, columns in GRANTS:
            cursor.execute(
                sql.SQL(template).format(
                    columns=sql.SQL(",").join(map(sql.Identifier, columns)),
                    table=sql.Identifier(table),
                    role=sql.Identifier(ROLE),
                )
            )


def grant_reader(apps, schema_editor) -> None:
    _apply(schema_editor, "GRANT SELECT ({columns}) ON {table} TO {role}")


def revoke_reader(apps, schema_editor) -> None:
    _apply(schema_editor, "REVOKE SELECT ({columns}) ON {table} FROM {role}")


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
        for table, _ in GRANTS:
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(sql.Identifier(table)))
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        for table, _ in GRANTS:
            cursor.execute(
                sql.SQL("REVOKE ALL ON {} FROM {}").format(
                    sql.Identifier(table), sql.Identifier(WRITER_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(WRITER_ROLE)
                )
            )
            cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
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
        for table, _ in GRANTS:
            cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
            seq_row = cursor.fetchone()
            if seq_row and seq_row[0]:
                cursor.execute(
                    sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                        _qualified_seq(str(seq_row[0])), sql.Identifier(WRITER_ROLE)
                    )
                )
            cursor.execute(
                sql.SQL("REVOKE ALL ON {} FROM {}").format(
                    sql.Identifier(table), sql.Identifier(WRITER_ROLE)
                )
            )


class Migration(migrations.Migration):
    dependencies = [
        ("erp_reference", "0003_jackyun_upload_audit_binding"),
    ]

    operations = [
        migrations.CreateModel(
            name="ErpProductCostHistory",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("product_code", models.TextField()),
                ("effective_from", models.DateField()),
                ("effective_to", models.DateField(blank=True, null=True)),
                ("unit_cost_cents", models.BigIntegerField()),
                ("cost_currency", models.CharField(default="CNY", max_length=16)),
                ("source_kind", models.CharField(default="erp_import", max_length=32)),
                ("source_ref", models.CharField(blank=True, default="", max_length=200)),
                ("created_by", models.CharField(blank=True, default="", max_length=320)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "erp_product_cost_history",
                "indexes": [
                    models.Index(
                        fields=["product_code", "-effective_from"],
                        name="erp_cost_hist_prod_from_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("product_code", "effective_from"),
                        name="erp_cost_hist_prod_from_uq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(unit_cost_cents__gte=0),
                        name="erp_cost_hist_unit_cost_ck",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            source_kind__in=[
                                "erp_import",
                                "finance_workbook",
                                "manual_backfill",
                            ]
                        ),
                        name="erp_cost_hist_source_kind_ck",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(effective_to__isnull=True)
                        | models.Q(effective_to__gte=models.F("effective_from")),
                        name="erp_cost_hist_dates_ck",
                    ),
                ],
            },
        ),
        migrations.RunPython(grant_reader, revoke_reader),
        migrations.RunPython(grant_writer, revoke_writer),
    ]
