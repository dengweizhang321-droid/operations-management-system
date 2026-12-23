from decimal import Decimal

from django.db import migrations, models
import django.db.models.deletion


READER_ROLE = "teruisi_market_reader"
WRITER_ROLE = "teruisi_market_writer"
TABLES = ("market_benchmark_groups", "market_benchmark_members")


def _qualified_seq(seq_name: str):
    from psycopg import sql

    if "." in seq_name:
        schema, rel = seq_name.split(".", 1)
        return sql.SQL("{}.{}").format(
            sql.Identifier(schema.strip('"')),
            sql.Identifier(rel.strip('"')),
        )
    return sql.Identifier(seq_name.strip('"'))


def _apply_grants(schema_editor, template: str) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [READER_ROLE])
        if cursor.fetchone() is None:
            return
        for table in TABLES:
            cursor.execute(
                sql.SQL(template).format(
                    table=sql.Identifier(table),
                    role=sql.Identifier(READER_ROLE),
                )
            )


def grant_reader_select(apps, schema_editor) -> None:
    _apply_grants(schema_editor, "GRANT SELECT ON {table} TO {role}")


def revoke_reader_select(apps, schema_editor) -> None:
    _apply_grants(schema_editor, "REVOKE SELECT ON {table} FROM {role}")


def grant_writer_privileges(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        for table in TABLES:
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(sql.Identifier(table)))
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        for table in TABLES:
            cursor.execute(
                sql.SQL("REVOKE ALL ON {} FROM {}").format(
                    sql.Identifier(table), sql.Identifier(WRITER_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(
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


def revoke_writer_privileges(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        for table in TABLES:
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
        ("market", "0007_own_sales_reader_grants"),
    ]

    operations = [
        migrations.CreateModel(
            name="MarketBenchmarkGroup",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("name", models.CharField(max_length=120)),
                ("category", models.CharField(max_length=200)),
                ("scope", models.CharField(default="pop", max_length=100)),
                ("ranking_dimension", models.CharField(default="SKU", max_length=8)),
                ("price_band_filter", models.CharField(default="全部", max_length=120)),
                ("owner_email", models.CharField(default="", max_length=320)),
                ("sentinel_enabled", models.BooleanField(default=True)),
                ("rank_drop_threshold", models.PositiveIntegerField(default=10)),
                (
                    "price_change_pct_threshold",
                    models.DecimalField(decimal_places=2, default=Decimal("10.00"), max_digits=6),
                ),
                (
                    "gmv_change_pct_threshold",
                    models.DecimalField(decimal_places=2, default=Decimal("25.00"), max_digits=6),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "market_benchmark_groups",
            },
        ),
        migrations.CreateModel(
            name="MarketBenchmarkMember",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("sku_code", models.CharField(max_length=128)),
                ("role", models.CharField(default="competitor", max_length=16)),
                ("note", models.TextField(default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "group",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="members",
                        to="market.marketbenchmarkgroup",
                    ),
                ),
            ],
            options={
                "db_table": "market_benchmark_members",
            },
        ),
        migrations.AddConstraint(
            model_name="marketbenchmarkgroup",
            constraint=models.UniqueConstraint(fields=("category", "name"), name="mkt_benchmark_group_uq"),
        ),
        migrations.AddIndex(
            model_name="marketbenchmarkgroup",
            index=models.Index(fields=("category", "sentinel_enabled"), name="mkt_bench_cat_sent_idx"),
        ),
        migrations.AddConstraint(
            model_name="marketbenchmarkmember",
            constraint=models.UniqueConstraint(fields=("group", "sku_code"), name="mkt_benchmark_member_uq"),
        ),
        migrations.AddConstraint(
            model_name="marketbenchmarkmember",
            constraint=models.CheckConstraint(
                condition=models.Q(("role__in", ["own", "competitor"])),
                name="mkt_benchmark_member_role_ck",
            ),
        ),
        migrations.AddIndex(
            model_name="marketbenchmarkmember",
            index=models.Index(fields=("sku_code",), name="mkt_bench_member_sku_idx"),
        ),
        migrations.RunPython(grant_reader_select, revoke_reader_select),
        migrations.RunPython(grant_writer_privileges, revoke_writer_privileges),
    ]
