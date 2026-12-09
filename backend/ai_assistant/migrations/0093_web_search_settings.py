"""Admin-editable web-search provider config; empty provider or no row means env-fallback only."""
from django.db import migrations, models
import django.utils.timezone


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("CREATE TRIGGER ai_write_fence BEFORE INSERT OR UPDATE OR DELETE ON ai_web_search_settings"
                       " FOR EACH ROW EXECUTE FUNCTION ai_runtime_write_fence()")


class Migration(migrations.Migration):

    dependencies = [
        ('ai_assistant', '0092_customer_service_auto_analysis_settings'),
    ]

    operations = [
        migrations.CreateModel(
            name='AiWebSearchSettings',
            fields=[
                ('id', models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False)),
                ('provider', models.CharField(default='', max_length=16)),
                ('model_id', models.TextField(default='')),
                ('base_url', models.TextField(default='')),
                ('api_key_encrypted', models.TextField(default='')),
                ('api_key_suffix', models.CharField(default='', max_length=8)),
                ('version', models.PositiveIntegerField(default=1)),
                ('updated_by', models.CharField(max_length=320)),
                ('updated_at', models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                'db_table': 'ai_web_search_settings',
                'constraints': [
                    models.CheckConstraint(condition=models.Q(('id', 1)), name='ai_web_search_singleton'),
                    models.CheckConstraint(condition=models.Q(('version__gte', 1)), name='ai_web_search_version'),
                    models.CheckConstraint(condition=models.Q(('provider__in', ['', 'bocha', 'tavily', 'model'])), name='ai_web_search_provider'),
                ],
            },
        ),
        migrations.RunPython(install, migrations.RunPython.noop),
    ]
