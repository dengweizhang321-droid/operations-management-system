"""Full Agent Skills package storage (SKILL.md + scripts/references/templates/assets)."""
from __future__ import annotations

from django.db import models
from django.utils import timezone


class AiSkillPackage(models.Model):
    id = models.TextField(primary_key=True)
    slug = models.CharField(max_length=80, unique=True)
    name = models.CharField(max_length=160)
    description = models.TextField(default="")
    version = models.PositiveIntegerField(default=1)
    source_kind = models.CharField(max_length=32, default="zip_import")
    source_path = models.TextField(default="")
    frontmatter_json = models.TextField(default="{}")
    enabled = models.BooleanField(default=True)
    content_sha256 = models.CharField(max_length=64)
    created_by = models.CharField(max_length=320, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_skill_packages"
        indexes = [
            models.Index(fields=["enabled", "updated_at"], name="ai_skill_pkg_enabled_idx"),
            models.Index(fields=["source_kind", "slug"], name="ai_skill_pkg_source_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(source_kind__in=["local_sync", "zip_import", "web_editor", "distilled"]),
                name="ai_skill_pkg_source_kind_ck",
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1),
                name="ai_skill_pkg_version_ck",
            ),
        ]


class AiSkillPackageFile(models.Model):
    id = models.TextField(primary_key=True)
    package = models.ForeignKey(
        AiSkillPackage,
        on_delete=models.CASCADE,
        db_column="package_id",
        related_name="files",
    )
    relative_path = models.CharField(max_length=255)
    file_role = models.CharField(max_length=32, default="reference")
    mime_type = models.CharField(max_length=120, default="text/plain")
    content_text = models.TextField(default="")
    content_bytes_b64 = models.TextField(default="")
    size_bytes = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_skill_package_files"
        constraints = [
            models.UniqueConstraint(
                fields=["package", "relative_path"],
                name="ai_skill_pkg_file_path_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    file_role__in=["instructions", "script", "reference", "template", "asset", "data"]
                ),
                name="ai_skill_pkg_file_role_ck",
            ),
        ]
        indexes = [
            models.Index(fields=["package", "file_role"], name="ai_skill_pkg_file_role_idx"),
        ]
