from __future__ import annotations

import uuid

from django.db import models


class AccessRole(models.Model):
    code = models.CharField(primary_key=True, max_length=32)
    label = models.CharField(max_length=50)
    description = models.CharField(max_length=300)
    rank = models.PositiveSmallIntegerField(unique=True)
    permissions = models.JSONField(default=list)
    version = models.PositiveBigIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "access_control_roles"
        ordering = ["rank"]


class AppUser(models.Model):
    email = models.CharField(primary_key=True, max_length=320)
    display_name = models.CharField(max_length=200)
    role = models.ForeignKey(
        AccessRole,
        db_column="role",
        on_delete=models.PROTECT,
        related_name="users",
    )
    status = models.CharField(max_length=16, default="active")
    scope = models.JSONField(null=True, blank=True)
    version = models.PositiveBigIntegerField(default=1)
    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    migration_generation = models.CharField(max_length=64, default="", db_index=True)

    class Meta:
        db_table = "access_control_users"
        indexes = [
            models.Index(fields=["role", "status"], name="access_user_role_status_idx"),
            models.Index(fields=["status", "updated_at"], name="access_user_status_time_idx"),
        ]


class StaffProfile(models.Model):
    """Page and cost grants of a store-bound account; ignored for every other account."""

    user = models.OneToOneField(
        AppUser, primary_key=True, on_delete=models.CASCADE, related_name="staff_profile",
    )
    job_label = models.CharField(max_length=20, blank=True, default="")
    pages = models.JSONField(default=list)
    can_view_cost = models.BooleanField(default=False)
    updated_at = models.DateTimeField()
    updated_by = models.CharField(max_length=320)

    class Meta:
        db_table = "access_control_staff_profiles"


class LoginIdentity(models.Model):
    """Unified DingTalk identity shared by staff login and DingTalk bot authorization."""

    user = models.OneToOneField(
        AppUser, primary_key=True, on_delete=models.CASCADE, related_name="login_identity",
    )
    provider = models.CharField(max_length=24, default="dingtalk")
    corp_id = models.CharField(max_length=128)
    staff_id = models.CharField(max_length=128)
    union_id = models.CharField(max_length=128, null=True, blank=True, default=None)
    bot_enabled = models.BooleanField(default=False)
    status = models.CharField(max_length=16, default="active")
    updated_at = models.DateTimeField()
    updated_by = models.CharField(max_length=320)

    class Meta:
        db_table = "access_control_login_identities"
        constraints = [
            models.UniqueConstraint(fields=["corp_id", "staff_id"], name="access_login_corp_staff_uniq"),
            models.UniqueConstraint(fields=["corp_id", "union_id"], name="access_login_corp_union_uniq"),
        ]


class LoginState(models.Model):
    """Short-lived OAuth state/nonce hashes; never stores raw state, nonce, or auth code."""

    state_hash = models.CharField(primary_key=True, max_length=64)
    nonce_hash = models.CharField(max_length=64)
    source_ip = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "access_control_login_states"


class StaffSession(models.Model):
    """12-hour non-sliding staff session; stores only SHA-256 of the session token."""

    token_hash = models.CharField(primary_key=True, max_length=64)
    user = models.ForeignKey(AppUser, on_delete=models.CASCADE, related_name="staff_sessions")
    user_version = models.PositiveBigIntegerField()
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.CharField(max_length=64, blank=True, default="")
    ip = models.CharField(max_length=64, blank=True, default="")
    user_agent = models.CharField(max_length=300, blank=True, default="")

    class Meta:
        db_table = "access_control_sessions"
        indexes = [
            models.Index(fields=["user", "revoked_at"], name="access_sess_user_revoked_idx"),
        ]


class AccessEvent(models.Model):
    """Staff login/logout/denial/page-view log (180-day retention, no query contents)."""

    id = models.BigAutoField(primary_key=True)
    user_email = models.CharField(max_length=320, blank=True, default="", db_index=True)
    display_name_snapshot = models.CharField(max_length=200, blank=True, default="")
    staff_id = models.CharField(max_length=128, blank=True, default="")
    event_type = models.CharField(max_length=32, db_index=True)
    reason = models.CharField(max_length=120, blank=True, default="")
    page = models.CharField(max_length=64, blank=True, default="")
    store_keys = models.JSONField(default=list)
    ip = models.CharField(max_length=64, blank=True, default="")
    occurred_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "access_control_access_events"
        indexes = [
            models.Index(fields=["user_email", "occurred_at"], name="access_evt_email_time_idx"),
        ]


class PermissionAuditEvent(models.Model):
    sequence = models.BigAutoField(primary_key=True)
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request_id = models.CharField(max_length=128, db_index=True)
    actor_email = models.CharField(max_length=320, db_index=True)
    actor_role = models.CharField(max_length=32)
    target_email = models.CharField(max_length=320, db_index=True)
    action = models.CharField(max_length=64, db_index=True)
    before_state = models.JSONField(null=True, blank=True)
    after_state = models.JSONField(null=True, blank=True)
    before_digest = models.CharField(max_length=64)
    after_digest = models.CharField(max_length=64)
    reason = models.CharField(max_length=200, default="")
    source = models.CharField(max_length=32, default="api")
    occurred_at = models.DateTimeField()
    migration_generation = models.CharField(max_length=64, default="", db_index=True)

    class Meta:
        db_table = "access_control_permission_audits"
        indexes = [
            models.Index(fields=["target_email", "occurred_at"], name="access_audit_target_time_idx"),
            models.Index(fields=["action", "occurred_at"], name="access_audit_action_time_idx"),
        ]


class AccessControlDataRevision(models.Model):
    domain = models.CharField(primary_key=True, max_length=32)
    revision = models.PositiveBigIntegerField(default=0)
    source_digest = models.CharField(max_length=64, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "access_control_data_revisions"


class AccessControlWriteAuthority(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    status = models.CharField(max_length=16, default="d1")
    authority_epoch = models.UUIDField(null=True, blank=True)
    cutover_id = models.CharField(max_length=128, default="")
    migration_verify_run_id = models.CharField(max_length=64, default="")
    activated_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "access_control_write_authority"


class AccessControlWriteRequestReceipt(models.Model):
    request_id = models.CharField(primary_key=True, max_length=128)
    body_sha256 = models.CharField(max_length=64)
    query_sha256 = models.CharField(max_length=64)
    method = models.CharField(max_length=8)
    path = models.CharField(max_length=400)
    actor_email = models.CharField(max_length=320)
    status = models.CharField(max_length=32, default="processing")
    response_status = models.PositiveIntegerField(default=0)
    response_payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "access_control_write_request_receipts"


class AccessControlMigrationRun(models.Model):
    id = models.CharField(primary_key=True, max_length=64)
    mode = models.CharField(max_length=16)
    status = models.CharField(max_length=32)
    source_path_digest = models.CharField(max_length=64)
    source_snapshot_digest = models.CharField(max_length=64)
    target_snapshot_digest = models.CharField(max_length=64, default="")
    source_counts = models.JSONField(default=dict)
    target_counts = models.JSONField(default=dict)
    approved_run_id = models.CharField(max_length=64, default="")
    consumed_by_run_id = models.CharField(max_length=64, default="")
    manifest = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "access_control_migration_runs"
