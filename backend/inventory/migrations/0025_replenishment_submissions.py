"""备货自动提交审批：三张表、授权，操作记录多一种“已提交审批”。只做结构变更。"""
from __future__ import annotations

import django.utils.timezone
from django.db import migrations, models


READER_ROLE = "teruisi_inventory_reader"
WRITER_ROLE = "teruisi_inventory_writer"
# 与 teruisi_backend/health.py 的 INVENTORY_WRITER_TABLE_PRIVILEGES 必须一致：不给删除。
NEW_TABLES = ("replenishment_submissions", "replenishment_approvals", "replenishment_approval_items")
ID_TABLES = ("replenishment_approvals", "replenishment_approval_items")


def grant(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    from psycopg import sql

    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT rolname FROM pg_roles WHERE rolname IN (%s, %s)", [READER_ROLE, WRITER_ROLE])
        roles = {row[0] for row in cursor.fetchall()}
        for table in NEW_TABLES:
            name = sql.Identifier(table)
            cursor.execute(sql.SQL("REVOKE ALL ON {} FROM PUBLIC").format(name))
            if READER_ROLE in roles:
                cursor.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(name, sql.Identifier(READER_ROLE)))
            if WRITER_ROLE in roles:
                cursor.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(name, sql.Identifier(WRITER_ROLE)))
                cursor.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    name, sql.Identifier(WRITER_ROLE)))
        for table in ID_TABLES:
            cursor.execute("SELECT pg_get_serial_sequence(%s, 'id')", [table])
            sequence = sql.SQL(".").join(
                sql.Identifier(part.strip('"')) for part in str(cursor.fetchone()[0]).split("."))
            cursor.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM PUBLIC").format(sequence))
            if WRITER_ROLE in roles:
                cursor.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                    sequence, sql.Identifier(WRITER_ROLE)))


def forget_submitted(apps, schema_editor) -> None:
    """回退时先删“已提交审批”的记录，不然原来的动作限制装不回去。三张新表随回退整体删除。"""
    apps.get_model("inventory", "PlanEvent").objects.using(schema_editor.connection.alias).filter(
        action="submitted").delete()


class Migration(migrations.Migration):
    dependencies = [("inventory", "0024_plan_evidence")]

    operations = [
        migrations.CreateModel(
            name='ReplenishmentApproval',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('submission_id', models.CharField(db_index=True, max_length=64)),
                ('sequence', models.PositiveSmallIntegerField()),
                ('main_plan_id', models.CharField(max_length=128)),
                ('mode', models.CharField(max_length=8)),
                ('status', models.CharField(max_length=16)),
                ('replaces_id', models.BigIntegerField(blank=True, null=True)),
                ('snapshot', models.JSONField(default=dict)),
                ('snapshot_sha256', models.CharField(blank=True, default='', max_length=64)),
                ('image_sha256', models.JSONField(default=list)),
                ('progress', models.JSONField(default=dict)),
                ('execution_id', models.CharField(blank=True, default='', max_length=128)),
                ('approval_url', models.CharField(blank=True, default='', max_length=1000)),
                ('declared_by', models.CharField(blank=True, default='', max_length=320)),
                ('approval_status', models.CharField(blank=True, default='', max_length=64)),
                ('approval_checked_at', models.DateTimeField(blank=True, null=True)),
                ('launch_started_at', models.DateTimeField(blank=True, null=True)),
                ('launched_at', models.DateTimeField(blank=True, null=True)),
                ('reject_notified_at', models.DateTimeField(blank=True, null=True)),
                ('purchase_notice_delivery_id', models.CharField(blank=True, default='', max_length=64)),
                ('error', models.CharField(blank=True, default='', max_length=500)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'db_table': 'replenishment_approvals',
            },
        ),
        migrations.CreateModel(
            name='ReplenishmentApprovalItem',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('approval_id', models.BigIntegerField(db_index=True)),
                ('plan_id', models.CharField(db_index=True, max_length=128)),
                ('position', models.PositiveSmallIntegerField()),
                ('record_id', models.CharField(blank=True, default='', max_length=128)),
                ('record_no', models.CharField(blank=True, default='', max_length=64)),
                ('active', models.BooleanField(default=True)),
            ],
            options={
                'db_table': 'replenishment_approval_items',
            },
        ),
        migrations.CreateModel(
            name='ReplenishmentSubmission',
            fields=[
                ('id', models.CharField(max_length=64, primary_key=True, serialize=False)),
                ('source_key', models.CharField(max_length=128, unique=True)),
                ('content_sha256', models.CharField(db_index=True, max_length=64)),
                ('confirmed_by', models.CharField(max_length=320)),
                ('confirmer_name', models.CharField(blank=True, default='', max_length=200)),
                ('status', models.CharField(max_length=16)),
                ('step', models.CharField(blank=True, default='', max_length=16)),
                ('group_delivery_id', models.CharField(blank=True, default='', max_length=64)),
                ('group_status', models.CharField(blank=True, default='', max_length=16)),
                ('error', models.CharField(blank=True, default='', max_length=500)),
                ('detail', models.JSONField(default=dict)),
                ('lease_owner', models.CharField(blank=True, default='', max_length=64)),
                ('lease_until', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(default=django.utils.timezone.now)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'db_table': 'replenishment_submissions',
            },
        ),
        migrations.RemoveConstraint(
            model_name='planevent',
            name='inv_plan_event_action_ck',
        ),
        migrations.AddConstraint(
            model_name='planevent',
            constraint=models.CheckConstraint(condition=models.Q(('action__in', ['created', 'edited', 'confirmed', 'completed', 'cancelled', 'dingtalk_synced', 'submitted'])), name='inv_plan_event_action_ck'),
        ),
        migrations.AddIndex(
            model_name='replenishmentapproval',
            index=models.Index(fields=['status', 'updated_at'], name='inv_approval_status_idx'),
        ),
        migrations.AddConstraint(
            model_name='replenishmentapproval',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'voided'), _negated=True), fields=('submission_id', 'sequence'), name='inv_approval_sequence_uq'),
        ),
        migrations.AddConstraint(
            model_name='replenishmentapproval',
            constraint=models.CheckConstraint(condition=models.Q(('status__in', ['preparing', 'waiting_click', 'launching', 'launched', 'failed', 'uncertain', 'voided'])), name='inv_approval_status_ck'),
        ),
        migrations.AddConstraint(
            model_name='replenishmentapproval',
            constraint=models.CheckConstraint(condition=models.Q(('mode__in', ['click', 'system'])), name='inv_approval_mode_ck'),
        ),
        migrations.AddConstraint(
            model_name='replenishmentapprovalitem',
            constraint=models.UniqueConstraint(condition=models.Q(('active', True)), fields=('plan_id',), name='inv_approval_item_plan_uq'),
        ),
        migrations.AddIndex(
            model_name='replenishmentsubmission',
            index=models.Index(fields=['status', 'updated_at'], name='inv_submission_status_idx'),
        ),
        migrations.AddConstraint(
            model_name='replenishmentsubmission',
            constraint=models.CheckConstraint(condition=models.Q(('status__in', ['running', 'waiting_click', 'stopped', 'uncertain', 'completed', 'cancelled'])), name='inv_submission_status_ck'),
        ),
        # 排在最后，回退时最先执行。
        migrations.RunPython(grant, forget_submitted),
    ]
