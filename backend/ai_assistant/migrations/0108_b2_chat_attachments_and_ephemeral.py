"""B2 migration: add nullable ephemeral_expires_at on ai_conversations and create ai_chat_attachments."""
from __future__ import annotations

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


def grant_roles(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("REVOKE ALL ON public.ai_chat_attachments FROM PUBLIC")
        for role, grants in (
            ("teruisi_ai_reader", "SELECT"),
            ("teruisi_ai_writer", "SELECT, INSERT, UPDATE, DELETE"),
        ):
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [role])
            if cursor.fetchone():
                cursor.execute(f"REVOKE ALL ON public.ai_chat_attachments FROM {role}")
                cursor.execute(f"GRANT {grants} ON public.ai_chat_attachments TO {role}")


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0107_shop_followup_schedule_mode"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiconversations",
            name="ephemeral_expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="AiChatAttachment",
            fields=[
                ("id", models.TextField(primary_key=True, serialize=False)),
                ("owner_email", models.TextField()),
                ("scope_json", models.TextField(default="null")),
                ("version", models.PositiveIntegerField(default=1)),
                ("file_name", models.TextField()),
                ("mime_type", models.TextField(default="application/octet-stream")),
                ("doc_kind", models.TextField(default="text")),
                ("byte_size", models.PositiveIntegerField(default=0)),
                ("sha256", models.TextField()),
                ("summary_json", models.TextField(default="{}")),
                ("payload", models.BinaryField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField()),
                (
                    "conversation",
                    models.ForeignKey(
                        db_column="conversation_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="staged_attachments",
                        to="ai_assistant.aiconversations",
                    ),
                ),
            ],
            options={
                "db_table": "ai_chat_attachments",
            },
        ),
        migrations.AddIndex(
            model_name="aichatattachment",
            index=models.Index(
                fields=["conversation", "version", "created_at"],
                name="ai_chat_att_conv_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="aichatattachment",
            index=models.Index(
                fields=["expires_at"],
                name="ai_chat_att_exp_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="aichatattachment",
            index=models.Index(
                fields=["owner_email", "created_at"],
                name="ai_chat_att_owner_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="aichatattachment",
            constraint=models.CheckConstraint(
                condition=models.Q(("doc_kind__in", ("spreadsheet", "pdf", "docx", "text"))),
                name="ai_chat_att_kind_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="aichatattachment",
            constraint=models.CheckConstraint(
                condition=models.Q(("byte_size__lte", 2097152)),
                name="ai_chat_att_size_ck",
            ),
        ),
        migrations.RunPython(grant_roles, migrations.RunPython.noop),
    ]
