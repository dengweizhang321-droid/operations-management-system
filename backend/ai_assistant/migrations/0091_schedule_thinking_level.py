"""Optional per-schedule thinking level override for text schedules."""
from django.db import migrations, models


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("""ALTER TABLE ai_dingtalk_schedules ADD CONSTRAINT ai_schedule_thinking_level CHECK
            (thinking_level IN ('','off','minimal','low','medium','high','xhigh','max') AND
             (thinking_level = '' OR content_type = 'text'))""")


class Migration(migrations.Migration):

    dependencies = [
        ('ai_assistant', '0090_unified_tasks'),
    ]

    operations = [
        migrations.AddField(
            model_name='aidingtalkschedule',
            name='thinking_level',
            field=models.CharField(default='', max_length=16),
        ),
        migrations.RunPython(install, migrations.RunPython.noop),
    ]
