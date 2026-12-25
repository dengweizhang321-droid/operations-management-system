"""单店异常跟进：问题表、每日检查记录与通知表。

问题表记录“发现到结案”的一条问题；检查记录是“今天查了哪些”的依据，同一店同一检查日
只保留一行；通知表记录每条提醒到底有没有发到。三张表都不借用任务故障表，不存订单号和
客户信息。
"""
from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone

KINDS = ("sales_mom", "sales_yoy", "stock_out")
STATUSES = ("open", "recovered", "ignored", "corrected", "out_of_scope")
PURPOSES = ("first", "remind", "closed", "weekly", "missing", "correction")
NOTICE_STATUSES = ("prepared", "sent", "not_sent", "unknown")


class ShopFollowupCheck(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store_key = models.CharField(max_length=64)
    platform = models.CharField(max_length=20)
    shop_name = models.CharField(max_length=120)
    run_date = models.DateField()
    data_date = models.DateField()
    attempts = models.PositiveIntegerField(default=1)
    complete = models.BooleanField(default=False)
    result = models.JSONField(default=dict)
    checked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "workflow_shop_followup_checks"
        constraints = [
            models.UniqueConstraint(fields=["store_key", "run_date"], name="workflow_followup_check_uq"),
        ]


class ShopFollowupIssue(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store_key = models.CharField(max_length=64)
    platform = models.CharField(max_length=20)
    shop_name = models.CharField(max_length=120)
    kind = models.CharField(max_length=16)
    object_key = models.CharField(max_length=120, default="", blank=True)
    object_name = models.CharField(max_length=200, default="", blank=True)
    status = models.CharField(max_length=16, default="open")
    # 忽略后条件仍成立时不重开，直到连续恢复才解除。
    suppressing = models.BooleanField(default=False)
    first_found_date = models.DateField()
    first_data_date = models.DateField()
    last_met_date = models.DateField()
    last_data_date = models.DateField()
    last_checked_date = models.DateField()
    next_check_date = models.DateField(null=True)
    clear_streak = models.PositiveSmallIntegerField(default=0)
    first_evidence = models.JSONField(default=dict)
    evidence = models.JSONField(default=dict)
    timeline = models.JSONField(default=list)
    notified_at = models.DateTimeField(null=True)
    reminded_at = models.DateTimeField(null=True)
    recovery_notified_at = models.DateTimeField(null=True)
    weekly_noted_date = models.DateField(null=True)
    closed_at = models.DateTimeField(null=True)
    close_reason = models.CharField(max_length=300, default="", blank=True)
    closed_by = models.CharField(max_length=320, default="", blank=True)
    feedback = models.CharField(max_length=8, default="", blank=True)
    feedback_by = models.CharField(max_length=320, default="", blank=True)
    feedback_at = models.DateTimeField(null=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "workflow_shop_followup_issues"
        constraints = [
            models.UniqueConstraint(
                fields=["store_key", "kind", "object_key"],
                condition=models.Q(status="open") | models.Q(suppressing=True),
                name="workflow_followup_active_uq",
            ),
            models.CheckConstraint(condition=models.Q(kind__in=KINDS), name="workflow_followup_kind_ck"),
            models.CheckConstraint(condition=models.Q(status__in=STATUSES), name="workflow_followup_status_ck"),
            models.CheckConstraint(
                condition=models.Q(feedback__in=("", "useful", "useless")), name="workflow_followup_feedback_ck"),
        ]
        indexes = [models.Index(fields=["status", "store_key"], name="workflow_followup_status_idx")]


class ShopFollowupNotice(models.Model):
    """One send attempt of one reminder; only ``sent`` counts as delivered."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item_key = models.CharField(max_length=200)
    attempt = models.PositiveSmallIntegerField(default=1)
    run_id = models.CharField(max_length=120)
    issue = models.ForeignKey(ShopFollowupIssue, null=True, blank=True, on_delete=models.PROTECT,
                              related_name="notices")
    store_key = models.CharField(max_length=64)
    purpose = models.CharField(max_length=12)
    status = models.CharField(max_length=10, default="prepared")
    check_date = models.DateField()
    created_at = models.DateTimeField(default=timezone.now)
    settled_at = models.DateTimeField(null=True)

    class Meta:
        db_table = "workflow_shop_followup_notices"
        constraints = [
            models.UniqueConstraint(fields=["item_key", "attempt"], name="workflow_followup_notice_uq"),
            models.CheckConstraint(condition=models.Q(purpose__in=PURPOSES), name="workflow_followup_purpose_ck"),
            models.CheckConstraint(condition=models.Q(status__in=NOTICE_STATUSES), name="workflow_followup_sent_ck"),
        ]
        indexes = [models.Index(fields=["run_id"], name="workflow_followup_run_idx")]
