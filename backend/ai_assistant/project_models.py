"""Phase 4 models: Project Spaces (4-A) and Confirmed Business/DWS Action Drafts (4-B)."""
from __future__ import annotations

from django.db import models
from django.utils import timezone


class AiProject(models.Model):
    id = models.TextField(primary_key=True)
    owner_email = models.TextField(db_index=True)
    name = models.TextField()
    description = models.TextField(default="")
    instructions = models.TextField(default="")
    status = models.TextField(default="active")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_projects"
        indexes = [
            models.Index(fields=["owner_email", "status", "updated_at"], name="ai_proj_owner_status_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["active", "archived"]),
                name="ai_proj_status_ck",
            ),
        ]


class AiProjectFile(models.Model):
    id = models.TextField(primary_key=True)
    project = models.ForeignKey(AiProject, on_delete=models.CASCADE, related_name="files", db_column="project_id")
    file_name = models.TextField()
    mime_type = models.TextField(default="application/octet-stream")
    file_kind = models.TextField(default="text")
    size_bytes = models.BigIntegerField(default=0)
    sha256 = models.TextField(default="")
    parsed_summary = models.TextField(default="")
    parsed_text = models.TextField(default="")
    sections_json = models.TextField(default="[]")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_project_files"
        indexes = [
            models.Index(fields=["project", "created_at"], name="ai_proj_file_proj_idx"),
        ]


class AiProjectNote(models.Model):
    id = models.TextField(primary_key=True)
    project = models.ForeignKey(AiProject, on_delete=models.CASCADE, related_name="notes", db_column="project_id")
    title = models.TextField()
    content = models.TextField(default="")
    pinned = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_project_notes"
        indexes = [
            models.Index(fields=["project", "pinned", "updated_at"], name="ai_proj_note_proj_idx"),
        ]


class AiProjectThread(models.Model):
    id = models.TextField(primary_key=True)
    project = models.ForeignKey(AiProject, on_delete=models.CASCADE, related_name="threads", db_column="project_id")
    thread_kind = models.TextField(default="chat")
    thread_id = models.TextField()
    role_label = models.TextField(default="")
    status_summary = models.TextField(default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_project_threads"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "thread_kind", "thread_id"],
                name="ai_proj_thread_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(thread_kind__in=["chat", "agent"]),
                name="ai_proj_thread_kind_ck",
            ),
        ]
        indexes = [
            models.Index(fields=["project", "updated_at"], name="ai_proj_thread_proj_idx"),
        ]


ACTION_DRAFT_KINDS = (
    "dingtalk_calendar_draft",
    "dingtalk_calendar_reschedule_draft",
    "dingtalk_calendar_cancel_draft",
    "dingtalk_todo_draft",
    "dingtalk_todo_complete_draft",
    "dingtalk_doc_draft",
    "dingtalk_sheet_draft",
    "dingtalk_aitable_upsert_draft",
    "dingtalk_drive_archive_draft",
    "dingtalk_reminder_draft",
    "dingtalk_oa_approve_draft",
    "dingtalk_oa_reject_draft",
    "dingtalk_mail_draft",
    "dingtalk_bot_notify_draft",
    "system_autoimport_trigger_draft",
    "system_space_image_draft",
    "system_knowledge_ingest_draft",
    "system_config_update_draft",
    "inventory_plan_action",
    "workflow_operation_action",
    "auxiliary_config_action",
    "jd_promotion_adjustment_draft",
    "replenishment_draft",
    "finance_workbook_import_draft",
    "replenishment_dispatch_draft",
    "netshop_exclusion_draft",
    "jzt_negative_keyword_draft",
    "browser_action_draft",
)


class AiConfirmedActionDraft(models.Model):
    id = models.TextField(primary_key=True)
    owner_email = models.TextField(db_index=True)
    project_id = models.TextField(null=True, blank=True, db_index=True)
    action_kind = models.TextField()
    title = models.TextField()
    summary = models.TextField(default="")
    payload_json = models.TextField(default="{}")
    payload_digest = models.TextField()
    confirm_code = models.TextField(default="", db_index=True)
    source_channel = models.TextField(default="web")
    expires_at = models.DateTimeField(null=True, blank=True)
    risk_level = models.TextField(default="medium")
    status = models.TextField(default="draft")
    receipt_json = models.TextField(default="{}")
    error_message = models.TextField(default="")
    confirmed_at = models.DateTimeField(null=True, blank=True)
    executed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_confirmed_action_drafts"
        indexes = [
            models.Index(fields=["owner_email", "status", "created_at"], name="ai_act_draft_owner_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action_kind__in=ACTION_DRAFT_KINDS),
                name="ai_act_draft_kind_ck",
            ),
            models.CheckConstraint(
                condition=models.Q(risk_level__in=["low", "medium", "high"]),
                name="ai_act_draft_risk_ck",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["draft", "confirmed", "executed", "rejected", "failed"]),
                name="ai_act_draft_status_ck",
            ),
        ]
