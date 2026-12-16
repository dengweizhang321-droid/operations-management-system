"""Phase 3: Full Agent Skill packages (AiSkillPackage, AiSkillPackageFile) and distillation attached_files_json."""
from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


def grant_roles(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for table in ("ai_skill_packages", "ai_skill_package_files"):
            cursor.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC")
            for role, grants in (
                ("teruisi_ai_reader", "SELECT"),
                ("teruisi_ai_writer", "SELECT, INSERT, UPDATE, DELETE"),
            ):
                cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", [role])
                if cursor.fetchone():
                    cursor.execute(f"REVOKE ALL ON public.{table} FROM {role}")
                    cursor.execute(f"GRANT {grants} ON public.{table} TO {role}")


class Migration(migrations.Migration):

    dependencies = [
        ("ai_assistant", "0097_phase2_chat_ux_and_archive"),
    ]

    operations = [
        migrations.CreateModel(
            name="AiSkillPackage",
            fields=[
                ("id", models.TextField(primary_key=True, serialize=False)),
                ("slug", models.CharField(max_length=80, unique=True)),
                ("name", models.CharField(max_length=160)),
                ("description", models.TextField(default="")),
                ("version", models.PositiveIntegerField(default=1)),
                ("source_kind", models.CharField(default="zip_import", max_length=32)),
                ("source_path", models.TextField(default="")),
                ("frontmatter_json", models.TextField(default="{}")),
                ("enabled", models.BooleanField(default=True)),
                ("content_sha256", models.CharField(max_length=64)),
                ("created_by", models.CharField(default="", max_length=320)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "ai_skill_packages",
            },
        ),
        migrations.CreateModel(
            name="AiSkillPackageFile",
            fields=[
                ("id", models.TextField(primary_key=True, serialize=False)),
                (
                    "package",
                    models.ForeignKey(
                        db_column="package_id",
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="files",
                        to="ai_assistant.aiskillpackage",
                    ),
                ),
                ("relative_path", models.CharField(max_length=255)),
                ("file_role", models.CharField(default="reference", max_length=32)),
                ("mime_type", models.CharField(default="text/plain", max_length=120)),
                ("content_text", models.TextField(default="")),
                ("content_bytes_b64", models.TextField(default="")),
                ("size_bytes", models.PositiveIntegerField(default=0)),
                ("sha256", models.CharField(max_length=64)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={
                "db_table": "ai_skill_package_files",
            },
        ),
        migrations.AddField(
            model_name="aiskillcandidate",
            name="attached_files_json",
            field=models.TextField(default="[]"),
        ),
        migrations.AddIndex(
            model_name="aiskillpackage",
            index=models.Index(fields=["enabled", "updated_at"], name="ai_skill_pkg_enabled_idx"),
        ),
        migrations.AddIndex(
            model_name="aiskillpackage",
            index=models.Index(fields=["source_kind", "slug"], name="ai_skill_pkg_source_idx"),
        ),
        migrations.AddConstraint(
            model_name="aiskillpackage",
            constraint=models.CheckConstraint(
                condition=models.Q(source_kind__in=["local_sync", "zip_import", "web_editor", "distilled"]),
                name="ai_skill_pkg_source_kind_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="aiskillpackage",
            constraint=models.CheckConstraint(
                condition=models.Q(version__gte=1),
                name="ai_skill_pkg_version_ck",
            ),
        ),
        migrations.AddIndex(
            model_name="aiskillpackagefile",
            index=models.Index(fields=["package", "file_role"], name="ai_skill_pkg_file_role_idx"),
        ),
        migrations.AddConstraint(
            model_name="aiskillpackagefile",
            constraint=models.UniqueConstraint(
                fields=["package", "relative_path"],
                name="ai_skill_pkg_file_path_uq",
            ),
        ),
        migrations.AddConstraint(
            model_name="aiskillpackagefile",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    file_role__in=["instructions", "script", "reference", "template", "asset", "data"]
                ),
                name="ai_skill_pkg_file_role_ck",
            ),
        ),
        migrations.RunPython(grant_roles, migrations.RunPython.noop),
    ]
