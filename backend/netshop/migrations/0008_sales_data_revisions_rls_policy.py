"""Allow teruisi_netshop_reader to see the 'erp' row under sales_data_revisions RLS."""
from django.db import migrations

ROLE = "teruisi_netshop_reader"
POLICY = "netshop_revision_reader"
TABLE = "sales_data_revisions"


def create_policy(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [ROLE])
        if cursor.fetchone() is None:
            return
        cursor.execute(
            "SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = %s AND policyname = %s",
            [TABLE, POLICY],
        )
        if cursor.fetchone() is not None:
            return
        cursor.execute(
            f"CREATE POLICY {POLICY} ON public.{TABLE} FOR SELECT TO {ROLE} USING ((domain)::text = 'erp'::text)"
        )


def drop_policy(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON public.{TABLE}")


class Migration(migrations.Migration):
    dependencies = [
        ("netshop", "0007_jd_sku_erp_lookup_reader_grants"),
    ]
    operations = [migrations.RunPython(create_policy, drop_policy)]
