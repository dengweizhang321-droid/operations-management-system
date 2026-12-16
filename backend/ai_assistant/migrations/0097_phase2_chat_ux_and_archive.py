"""Phase 2 Chat UX: nullable archived_at on conversations and superseded_at on messages."""
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0096_codex_guidance"),
    ]

    operations = [
        migrations.AddField(
            model_name="aiconversations",
            name="archived_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="aiconversationmessages",
            name="superseded_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="aiconversations",
            index=models.Index(
                fields=["created_by", "archived_at", "updated_at"],
                name="ai_conv_owner_archived_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="aiconversationmessages",
            index=models.Index(
                fields=["conversation_id", "superseded_at", "ordinal"],
                name="ai_msg_conv_active_idx",
            ),
        ),
    ]
