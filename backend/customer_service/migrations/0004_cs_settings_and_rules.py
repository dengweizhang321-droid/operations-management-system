from __future__ import annotations

from django.db import migrations, models


READER_ROLE = "teruisi_customer_service_reader"
WRITER_ROLE = "teruisi_customer_service_writer"
GRANTS = (
    (
        "customer_service_shop_settings",
        (
            "id",
            "shop_name",
            "attribution_days",
            "conversion_days",
            "slow_response_secs",
            "busy_per_agent_threshold",
            "welcome_strip_patterns",
            "updated_by",
            "updated_at",
        ),
    ),
    (
        "customer_service_agent_groups",
        (
            "id",
            "shop_name",
            "agent_name",
            "group_type",
            "active",
            "updated_by",
            "updated_at",
        ),
    ),
    (
        "customer_service_customer_exclusions",
        (
            "id",
            "shop_name",
            "customer_id",
            "customer_alias",
            "reason",
            "note",
            "created_by",
            "created_at",
        ),
    ),
)


def _apply_grants(schema_editor, template: str) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [READER_ROLE])
        if cursor.fetchone() is None:
            return
        for table, columns in GRANTS:
            cursor.execute(
                sql.SQL(template).format(
                    columns=sql.SQL(",").join(map(sql.Identifier, columns)),
                    table=sql.Identifier(table),
                    role=sql.Identifier(READER_ROLE),
                )
            )


def grant_reader_select(apps, schema_editor) -> None:
    _apply_grants(schema_editor, "GRANT SELECT ({columns}) ON {table} TO {role}")


def revoke_reader_select(apps, schema_editor) -> None:
    _apply_grants(schema_editor, "REVOKE SELECT ({columns}) ON {table} FROM {role}")


def _qualified_seq(seq_name: str):
    from psycopg import sql

    if "." in seq_name:
        schema, rel = seq_name.split(".", 1)
        return sql.SQL("{}.{}").format(
            sql.Identifier(schema.strip('"')),
            sql.Identifier(rel.strip('"')),
        )
    return sql.Identifier(seq_name.strip('"'))


def grant_writer_privileges(apps, schema_editor) -> None:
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


def revoke_writer_privileges(apps, schema_editor) -> None:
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
        ("customer_service", "0003_ai_analyzed_at_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="CustomerServiceShopSetting",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("shop_name", models.CharField(max_length=100, unique=True)),
                ("attribution_days", models.PositiveSmallIntegerField(default=7)),
                ("conversion_days", models.PositiveSmallIntegerField(default=7)),
                ("slow_response_secs", models.PositiveIntegerField(default=30)),
                ("busy_per_agent_threshold", models.PositiveIntegerField(default=6)),
                ("welcome_strip_patterns", models.JSONField(default=list)),
                ("updated_by", models.CharField(default="", max_length=320)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "customer_service_shop_settings",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(attribution_days__gte=1), name="cs_setting_attr_days_ck"),
                    models.CheckConstraint(condition=models.Q(conversion_days__gte=1), name="cs_setting_conv_days_ck"),
                    models.CheckConstraint(condition=models.Q(slow_response_secs__gte=1), name="cs_setting_slow_secs_ck"),
                    models.CheckConstraint(condition=models.Q(busy_per_agent_threshold__gte=1), name="cs_setting_busy_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="CustomerServiceAgentGroup",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("shop_name", models.CharField(max_length=100)),
                ("agent_name", models.CharField(max_length=200)),
                (
                    "group_type",
                    models.CharField(
                        choices=[("presale", "presale"), ("aftersale", "aftersale"), ("robot", "robot")],
                        max_length=16,
                    ),
                ),
                ("active", models.BooleanField(default=True)),
                ("updated_by", models.CharField(default="", max_length=320)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "db_table": "customer_service_agent_groups",
                "constraints": [
                    models.UniqueConstraint(fields=("shop_name", "agent_name"), name="cs_agent_group_shop_agent_uq"),
                    models.CheckConstraint(
                        condition=models.Q(group_type__in=["presale", "aftersale", "robot"]),
                        name="cs_agent_group_type_ck",
                    ),
                ],
                "indexes": [
                    models.Index(fields=["shop_name", "group_type"], name="cs_agent_group_shop_type_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="CustomerServiceCustomerExclusion",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("shop_name", models.CharField(max_length=100)),
                ("customer_id", models.CharField(default="", max_length=200)),
                ("customer_alias", models.CharField(default="", max_length=200)),
                (
                    "reason",
                    models.CharField(
                        choices=[("test_account", "test_account"), ("internal_staff", "internal_staff"), ("spam", "spam")],
                        default="test_account",
                        max_length=32,
                    ),
                ),
                ("note", models.CharField(default="", max_length=500)),
                ("created_by", models.CharField(default="", max_length=320)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "customer_service_customer_exclusions",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(reason__in=["test_account", "internal_staff", "spam"]),
                        name="cs_exclusion_reason_ck",
                    ),
                ],
                "indexes": [
                    models.Index(fields=["shop_name", "customer_id"], name="cs_excl_shop_cust_id_idx"),
                    models.Index(fields=["shop_name", "customer_alias"], name="cs_excl_shop_alias_idx"),
                ],
            },
        ),
        migrations.RunPython(grant_reader_select, revoke_reader_select),
        migrations.RunPython(grant_writer_privileges, revoke_writer_privileges),
    ]
