"""Let the inventory reader look up ERP codes for JD SKUs in the Jackyun shop goods snapshot."""
from django.db import migrations

ROLE = "teruisi_inventory_reader"
# Frozen here: later changes to the runtime column list need their own migration.
GRANTS = (
    ("netshop_rows", ("source", "dataset", "last_import_batch_id", "warehouse_type", "sku_id", "spu_id",
                      "product_code")),
    ("netshop_import_batches", ("id", "source", "dataset", "status", "row_count", "snapshot_date", "completed_at",
                                "created_at")),
)


def _apply(schema_editor, template):
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [ROLE])
        if cursor.fetchone() is None:
            return
        for table, columns in GRANTS:
            cursor.execute(sql.SQL(template).format(
                columns=sql.SQL(",").join(map(sql.Identifier, columns)),
                table=sql.Identifier(table), role=sql.Identifier(ROLE)))


def grant(apps, schema_editor):
    _apply(schema_editor, "GRANT SELECT ({columns}) ON {table} TO {role}")


def revoke(apps, schema_editor):
    _apply(schema_editor, "REVOKE SELECT ({columns}) ON {table} FROM {role}")


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0018_guangdong_category_rules"),
        ("netshop", "0005_market_projection_page_index"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
