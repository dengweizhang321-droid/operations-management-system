from django.db import migrations, models


def grant_new_column(apps, schema_editor):
    """按列授权的角色看不到新列：能读同表 on_hand_quantity 的角色补上这一列。"""
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT rolname FROM pg_catalog.pg_roles WHERE starts_with(rolname, 'teruisi_') "
            "AND has_column_privilege(rolname, 'inventory_stock_lines', 'on_hand_quantity', 'SELECT') "
            "AND NOT has_column_privilege(rolname, 'inventory_stock_lines', 'stock_in_quantity', 'SELECT') "
            "ORDER BY rolname"
        )
        for (role,) in cursor.fetchall():
            schema_editor.execute(
                f"GRANT SELECT (stock_in_quantity) ON inventory_stock_lines TO {schema_editor.quote_name(role)}"
            )


class Migration(migrations.Migration):
    dependencies = [("inventory", "0022_plan_arrivals")]

    operations = [
        migrations.AddField(
            model_name="inventorystockline",
            name="stock_in_quantity",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.RunPython(grant_new_column, migrations.RunPython.noop),
    ]
