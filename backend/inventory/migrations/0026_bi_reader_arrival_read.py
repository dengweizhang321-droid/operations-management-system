"""经营驾驶舱用自己的只读账号算库存总览，总览现在要读到货核销的几张表。"""
from django.db import migrations

ROLE = "teruisi_bi_reader"
TABLES = (
    "inventory_arrival_states",
    "inventory_arrival_segments",
    "replenishment_plan_arrival_allocations",
    "replenishment_plan_arrival_overrides",
    "replenishment_plan_baselines",
)


def _apply(schema_editor, template):
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [ROLE])
        if cursor.fetchone() is None:
            return
        for table in TABLES:
            cursor.execute(sql.SQL(template).format(table=sql.Identifier(table), role=sql.Identifier(ROLE)))


def grant(apps, schema_editor):
    _apply(schema_editor, "GRANT SELECT ON {table} TO {role}")


def revoke(apps, schema_editor):
    _apply(schema_editor, "REVOKE SELECT ON {table} FROM {role}")


class Migration(migrations.Migration):
    dependencies = [("inventory", "0025_replenishment_submissions")]
    operations = [migrations.RunPython(grant, revoke)]
