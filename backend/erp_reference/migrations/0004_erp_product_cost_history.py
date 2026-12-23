from __future__ import annotations

import django.utils.timezone
from django.db import migrations, models

ROLE = "teruisi_erp_reference_reader"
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
    ]
