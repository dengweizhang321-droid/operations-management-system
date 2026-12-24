"""Let the netshop reader look up exact ERP goods/combo metadata for JD SKUs."""
from django.db import migrations

ROLE = "teruisi_netshop_reader"
# Frozen here: later changes to the runtime column list need their own migration.
GRANTS = (
    ("sales_data_revisions", ("domain", "revision", "source_digest")),
    (
        "erp_product_master",
        ("product_code", "product_name", "specification", "barcode", "last_import_batch_id"),
    ),
    (
        "erp_combo_items",
        (
            "id",
            "parent_code",
            "parent_name",
            "child_code",
            "child_name",
            "child_quantity_milli",
            "last_import_batch_id",
        ),
    ),
    ("erp_reference_import_batches_pg", ("id", "completed_at", "created_at")),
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
            cursor.execute(
                sql.SQL(template).format(
                    columns=sql.SQL(",").join(map(sql.Identifier, columns)),
                    table=sql.Identifier(table),
                    role=sql.Identifier(ROLE),
                )
            )


def grant(apps, schema_editor):
    _apply(schema_editor, "GRANT SELECT ({columns}) ON {table} TO {role}")


def revoke(apps, schema_editor):
    _apply(schema_editor, "REVOKE SELECT ({columns}) ON {table} FROM {role}")


class Migration(migrations.Migration):
    dependencies = [
        ("netshop", "0006_netshop_exclusions_and_jzt"),
        ("erp_reference", "0002_erpproductmaster_erpreferenceimportscopehead_and_more"),
        ("sales", "0001_initial"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
