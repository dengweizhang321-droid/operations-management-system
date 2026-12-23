from __future__ import annotations

from decimal import Decimal

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


ROLE = "teruisi_netshop_reader"
WRITER_ROLE = "teruisi_netshop_writer"
GRANTS = (
    (
        "netshop_exclusions",
        (
            "id",
            "platform",
            "shop_name",
            "business_date",
            "code_type",
            "code",
            "sales_deduct_cents",
            "qty_deduct",
            "uv_deduct",
            "buyers_deduct",
            "spu_uv_deduct",
            "spu_buyers_deduct",
            "ad_spend_deduct_cents",
            "trigger_source",
            "source_order_refs",
            "note",
            "status",
            "draft_id",
            "created_by",
            "created_at",
        ),
    ),
    (
        "netshop_jzt_autopilot_configs",
        (
            "id",
            "shop_name",
            "account_id",
            "dry_run",
            "shadow_started_at",
            "enabled",
            "fused",
            "fused_at",
            "fuse_kind",
            "fuse_reason",
            "fuse_reset_at",
            "fuse_reset_by",
            "roi_fuse_window_days",
            "roi_fuse_threshold",
            "max_total_day_budget_cents",
            "target_margin_bps",
            "updated_at",
        ),
    ),
    (
        "netshop_jzt_patrol_runs",
        (
            "id",
            "config_id",
            "patrol_date",
            "dry_run",
            "status",
            "mature_roi_payload",
            "proposals_json",
            "verification_json",
            "draft_id",
            "created_at",
            "completed_at",
        ),
    ),
    (
        "netshop_jzt_negative_tickets",
        (
            "id",
            "config_id",
            "patrol_run_id",
            "campaign_id",
            "adgroup_id",
            "words_json",
            "reason",
            "status",
            "draft_id",
            "verified_at",
            "created_at",
        ),
    ),
)


def _apply(schema_editor, template: str) -> None:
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


def grant_reader(apps, schema_editor) -> None:
    _apply(schema_editor, "GRANT SELECT ({columns}) ON {table} TO {role}")


def revoke_reader(apps, schema_editor) -> None:
    _apply(schema_editor, "REVOKE SELECT ({columns}) ON {table} FROM {role}")


def _qualified_seq(seq_name: str):
    from psycopg import sql

    if "." in seq_name:
        schema, rel = seq_name.split(".", 1)
        return sql.SQL("{}.{}").format(
            sql.Identifier(schema.strip('"')),
            sql.Identifier(rel.strip('"')),
        )
    return sql.Identifier(seq_name.strip('"'))


def grant_writer(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        for table, _ in GRANTS:
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(sql.Identifier(table)))
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        for table, _ in GRANTS:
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


def revoke_writer(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [WRITER_ROLE])
        if cursor.fetchone() is None:
            return
        for table, _ in GRANTS:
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
        ("netshop", "0005_market_projection_page_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="NetshopExclusion",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("platform", models.CharField(max_length=100)),
                ("shop_name", models.CharField(max_length=100)),
                ("business_date", models.CharField(max_length=10)),
                ("code_type", models.CharField(max_length=16)),
                ("code", models.TextField()),
                ("sales_deduct_cents", models.BigIntegerField(default=0)),
                ("qty_deduct", models.BigIntegerField(default=0)),
                ("uv_deduct", models.BigIntegerField(default=0)),
                ("buyers_deduct", models.BigIntegerField(default=0)),
                ("spu_uv_deduct", models.BigIntegerField(blank=True, null=True)),
                ("spu_buyers_deduct", models.BigIntegerField(blank=True, null=True)),
                ("ad_spend_deduct_cents", models.BigIntegerField(default=0)),
                ("trigger_source", models.CharField(max_length=32)),
                ("source_order_refs", models.JSONField(default=list)),
                ("note", models.TextField(default="")),
                ("status", models.CharField(default="draft", max_length=16)),
                ("draft_id", models.CharField(default="", max_length=128)),
                ("created_by", models.CharField(default="", max_length=320)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "netshop_exclusions",
                "indexes": [
                    models.Index(
                        fields=["platform", "shop_name", "business_date"],
                        name="net_excl_scope_date_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(code_type__in=["sku", "spu", "ad_spend"]),
                        name="net_excl_code_type_ck",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            trigger_source__in=["jackyun_flag", "brush_warehouse", "manual_draft"]
                        ),
                        name="net_excl_trigger_source_ck",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(status__in=["draft", "applied", "reverted"]),
                        name="net_excl_status_ck",
                    ),
                    models.CheckConstraint(
                        condition=(
                            models.Q(sales_deduct_cents__gte=0)
                            & models.Q(qty_deduct__gte=0)
                            & models.Q(uv_deduct__gte=0)
                            & models.Q(buyers_deduct__gte=0)
                            & models.Q(ad_spend_deduct_cents__gte=0)
                        ),
                        name="net_excl_nonneg_ck",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="JztAutopilotConfig",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("shop_name", models.CharField(max_length=100, unique=True)),
                ("account_id", models.CharField(default="", max_length=128)),
                ("dry_run", models.BooleanField(default=True)),
                ("shadow_started_at", models.DateTimeField(blank=True, null=True)),
                ("enabled", models.BooleanField(default=False)),
                ("fused", models.BooleanField(default=False)),
                ("fused_at", models.DateTimeField(blank=True, null=True)),
                ("fuse_kind", models.CharField(default="", max_length=16)),
                ("fuse_reason", models.TextField(default="")),
                ("fuse_reset_at", models.DateTimeField(blank=True, null=True)),
                ("fuse_reset_by", models.CharField(default="", max_length=320)),
                ("roi_fuse_window_days", models.PositiveIntegerField(default=14)),
                (
                    "roi_fuse_threshold",
                    models.DecimalField(decimal_places=2, default=Decimal("1.50"), max_digits=8),
                ),
                ("max_total_day_budget_cents", models.BigIntegerField(default=0)),
                ("target_margin_bps", models.IntegerField(default=2500)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "netshop_jzt_autopilot_configs",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(fuse_kind__in=["", "roi", "budget", "manual"]),
                        name="net_jzt_cfg_fuse_kind_ck",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="JztPatrolRun",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("patrol_date", models.CharField(max_length=10)),
                ("dry_run", models.BooleanField(default=True)),
                ("status", models.CharField(default="running", max_length=24)),
                ("mature_roi_payload", models.JSONField(default=dict)),
                ("proposals_json", models.JSONField(default=list)),
                ("verification_json", models.JSONField(default=dict)),
                ("draft_id", models.CharField(default="", max_length=128)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "config",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="patrol_runs",
                        to="netshop.jztautopilotconfig",
                    ),
                ),
            ],
            options={
                "db_table": "netshop_jzt_patrol_runs",
                "indexes": [
                    models.Index(
                        fields=["config", "patrol_date"],
                        name="net_jzt_patrol_cfg_date_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            status__in=[
                                "running",
                                "shadow_logged",
                                "pending_confirm",
                                "applied",
                                "fused_skipped",
                                "failed",
                            ]
                        ),
                        name="net_jzt_patrol_status_ck",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="JztNegativeTicket",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("campaign_id", models.CharField(max_length=128)),
                ("adgroup_id", models.CharField(default="", max_length=128)),
                ("words_json", models.JSONField(default=list)),
                ("reason", models.TextField(default="")),
                ("status", models.CharField(default="shadow", max_length=24)),
                ("draft_id", models.CharField(default="", max_length=128)),
                ("verified_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "config",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="negative_tickets",
                        to="netshop.jztautopilotconfig",
                    ),
                ),
                (
                    "patrol_run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="negative_tickets",
                        to="netshop.jztpatrolrun",
                    ),
                ),
            ],
            options={
                "db_table": "netshop_jzt_negative_tickets",
                "indexes": [
                    models.Index(fields=["config", "status"], name="net_jzt_neg_cfg_status_idx"),
                    models.Index(
                        fields=["campaign_id", "status"],
                        name="net_jzt_neg_camp_status_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            status__in=["shadow", "draft", "open", "done", "verify_failed", "cancelled"]
                        ),
                        name="net_jzt_neg_status_ck",
                    ),
                ],
            },
        ),
        migrations.RunPython(grant_reader, revoke_reader),
        migrations.RunPython(grant_writer, revoke_writer),
    ]
