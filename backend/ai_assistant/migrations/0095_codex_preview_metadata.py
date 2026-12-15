"""Derived facts belong to validation, never to the sealed original manifest."""
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ai_assistant", "0094_codex_artifacts")]
    operations = [
        migrations.AddField("codexartifact", "preview_count", models.PositiveSmallIntegerField(null=True)),
        migrations.AddField("codexartifact", "report_template", models.BooleanField(null=True)),
        migrations.AddField("codexartifact", "validation_retries", models.PositiveSmallIntegerField(null=True)),
    ]
