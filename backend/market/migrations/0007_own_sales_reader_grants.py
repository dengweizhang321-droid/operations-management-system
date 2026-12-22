"""Let the market reader read our own shops' sales straight from netshop."""
from django.db import migrations

ROLE = "teruisi_market_reader"
# Frozen here: later changes to the runtime column list need their own migration.
GRANTS = (
    ("netshop_rows", ("source", "dataset", "business_date", "sku_id", "spu_id", "product_code",
                      "transaction_amount_cents")),
    ("netshop_data_revisions", ("domain", "revision", "source_digest")),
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
        ("market", "0006_analysis_options"),
        ("netshop", "0005_market_projection_page_index"),
    ]
    operations = [migrations.RunPython(grant, revoke)]
