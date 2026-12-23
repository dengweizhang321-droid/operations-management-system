from decimal import Decimal

from django.db import migrations, models
import django.db.models.deletion


READER_ROLE = "teruisi_market_reader"
TABLES = ("market_benchmark_groups", "market_benchmark_members")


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
    ]
