from django.db import migrations, models


def grant_access(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for role, rights in (("teruisi_access_control_reader", "SELECT"),
                             ("teruisi_access_control_writer", "SELECT, INSERT")):
            cursor.execute("SELECT to_regrole(%s)", [role])
            if cursor.fetchone()[0] is not None:
                cursor.execute(f"REVOKE ALL ON access_control_development_acceptances FROM {role}")
                cursor.execute(f"GRANT {rights} ON access_control_development_acceptances TO {role}")


class Migration(migrations.Migration):
    dependencies = [("access_control", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="DevelopmentAcceptance",
            fields=[
                ("version", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("plan", models.CharField(max_length=60)),
                ("task", models.CharField(max_length=66)),
                ("commit", models.CharField(max_length=40)),
                ("release", models.CharField(max_length=40)),
                ("actor_email", models.CharField(max_length=320)),
                ("accepted_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={"db_table": "access_control_development_acceptances"},
        ),
        migrations.RunPython(grant_access, migrations.RunPython.noop),
    ]
