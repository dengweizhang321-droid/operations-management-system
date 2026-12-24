from __future__ import annotations

from django.db import migrations, models


ROLE = "teruisi_inventory_reader"
TABLE = "inventory_bulk_holds"
COLUMN = "relock_exempt"


def _apply_reader_grant(schema_editor, template: str) -> None:
    # The reader holds column-level grants on this table, so a new column needs its own grant.
    # The writer already holds table-level SELECT, INSERT and UPDATE.
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [ROLE])
        if cursor.fetchone() is None:
            return
        cursor.execute(
            sql.SQL(template).format(
                column=sql.Identifier(COLUMN),
                table=sql.Identifier(TABLE),
                role=sql.Identifier(ROLE),
            )
        )


def grant_reader(apps, schema_editor) -> None:
    _apply_reader_grant(schema_editor, "GRANT SELECT ({column}) ON {table} TO {role}")


def revoke_reader(apps, schema_editor) -> None:
    _apply_reader_grant(schema_editor, "REVOKE SELECT ({column}) ON {table} FROM {role}")


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0020_inventory_bulk_hold_and_locks"),
    ]

    operations = [
        migrations.AddField(
            model_name="inventorybulkhold",
            name="relock_exempt",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(grant_reader, revoke_reader),
    ]
