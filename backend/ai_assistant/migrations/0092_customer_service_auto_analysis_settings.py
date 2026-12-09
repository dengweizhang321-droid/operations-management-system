"""Admin on/off switch for the customer-service scheduled auto-analysis; default OFF when no row exists."""
from django.db import migrations, models
import django.utils.timezone


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("CREATE TRIGGER ai_write_fence BEFORE INSERT OR UPDATE OR DELETE ON ai_customer_service_auto_analysis_settings"
                       " FOR EACH ROW EXECUTE FUNCTION ai_runtime_write_fence()")


class Migration(migrations.Migration):

    dependencies = [
        ('ai_assistant', '0091_schedule_thinking_level'),
    ]

    operations = [
        migrations.CreateModel(
            name='AiCustomerServiceAutoAnalysisSettings',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ('auto_analysis_enabled', models.BooleanField(default=False)),
                ('backlog_enabled', models.BooleanField(default=False)),
                ('version', models.PositiveIntegerField(default=1)),
                ('updated_by', models.CharField(max_length=320)),
                ('updated_at', models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                'db_table': 'ai_customer_service_auto_analysis_settings',
                'constraints': [
                    models.CheckConstraint(condition=models.Q(('id', 1)), name='ai_cs_auto_analysis_singleton'),
                    models.CheckConstraint(condition=models.Q(('version__gte', 1)), name='ai_cs_auto_analysis_version'),
                ],
            },
        ),
        migrations.RunPython(install, migrations.RunPython.noop),
    ]
