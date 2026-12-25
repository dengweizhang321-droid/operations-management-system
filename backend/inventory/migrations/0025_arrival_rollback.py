"""回退“到货核销”时用：收回写入角色对 6 张新表的权限。

只回代码不收权限，旧的库存写入服务会因“权限过多”起不来；把迁移退到 0021，
库存导入会一直 409，人工改过的数和留痕还会被删掉。所以表和数据都留着，只收权限。
反向执行会按 0022、0024 的写法授回去。
"""
from __future__ import annotations

from django.db import migrations


WRITER_ROLE = "teruisi_inventory_writer"
WRITER_PRIVILEGES = {
    "inventory_arrival_segments": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_arrival_allocations": ("SELECT", "INSERT", "UPDATE", "DELETE"),
    "replenishment_plan_arrival_overrides": ("SELECT", "INSERT", "UPDATE"),
    "inventory_arrival_states": ("SELECT", "INSERT", "UPDATE"),
    "replenishment_plan_events": ("SELECT", "INSERT"),
    "replenishment_plan_baselines": ("SELECT", "INSERT"),
}


def _apply(schema_editor, grant: bool) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        role = sql.Identifier(WRITER_ROLE)
        for table, privileges in WRITER_PRIVILEGES.items():
            name = sql.Identifier(table)
            # 应到日表用 plan_id 做主键，没有 id 列，直接问序列会报错。
            cursor.execute(
                "SELECT pg_get_serial_sequence(%s, column_name) FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name=%s AND column_name='id'", [table, table])
            row = cursor.fetchone()
            sequence = sql.SQL(".").join(
                sql.Identifier(part.strip('"')) for part in str(row[0]).split(".")) if row and row[0] else None
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(name, role))
            if sequence is not None:
                cursor.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(sequence, role))
            if not grant:
                continue
            cursor.execute(sql.SQL("GRANT {} ON {} TO {}").format(
                sql.SQL(",").join(map(sql.SQL, privileges)), name, role))
            if sequence is not None:
                cursor.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(sequence, role))


def revoke(apps, schema_editor) -> None:
    _apply(schema_editor, grant=False)


def restore(apps, schema_editor) -> None:
    _apply(schema_editor, grant=True)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0024_plan_evidence")]

    operations = [migrations.RunPython(revoke, restore)]
