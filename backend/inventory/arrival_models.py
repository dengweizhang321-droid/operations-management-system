"""到货核销的三张表：货品某段到货多少、分给哪条计划多少、人工改过什么。

前两张是派生数据，可随时按库存快照和发货量重算；人工记录只新增和停用，重算不覆盖。
"""
from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone


class ReplenishmentArrivalSegment(models.Model):
    """(start_date, end_date] 两份库存快照之间到了多少；快照日期 D 对应 D-1 日结束。"""

    id = models.BigAutoField(primary_key=True)
    warehouse = models.CharField(max_length=100)
    product_code = models.CharField(max_length=512)
    start_date = models.DateField()
    end_date = models.DateField()
    start_quantity = models.BigIntegerField()
    end_quantity = models.BigIntegerField()
    outbound_quantity = models.BigIntegerField()
    quantity = models.BigIntegerField()
    unallocated_quantity = models.BigIntegerField(default=0)
    # False while sales data does not yet reach end_date - 1, so quantity may still grow.
    outbound_complete = models.BooleanField(default=True)
    computed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "inventory_arrival_segments"
        constraints = [
            models.UniqueConstraint(
                fields=["warehouse", "product_code", "end_date"], name="inv_arrival_segment_uq"
            )
        ]


class ReplenishmentPlanArrival(models.Model):
    """某段到货分给某条计划多少。"""

    id = models.BigAutoField(primary_key=True)
    plan_id = models.CharField(max_length=128)
    source = models.CharField(max_length=32, default="stock_estimate")
    source_ref = models.CharField(max_length=640)
    from_date = models.DateField()
    to_date = models.DateField()
    quantity = models.BigIntegerField()
    computed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "inventory_plan_arrivals"
        constraints = [
            models.UniqueConstraint(
                fields=["source", "source_ref", "plan_id"], name="inv_plan_arrival_source_uq"
            )
        ]
        indexes = [models.Index(fields=["plan_id"], name="inv_plan_arrival_plan_idx")]


class ReplenishmentArrivalAdjustment(models.Model):
    """人工改数（manual）或计划结掉时定下的到货数（closed）。

    quantity 只代表到 as_of_date 为止的到货；之后新到的货，manual 继续累加，closed 不再分给它。
    """

    KINDS = ("manual", "closed")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    plan_id = models.CharField(max_length=128)
    kind = models.CharField(max_length=16)
    quantity = models.BigIntegerField()
    previous_quantity = models.BigIntegerField()
    planned_quantity = models.BigIntegerField()
    as_of_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=500, default="")
    actor_email = models.CharField(max_length=320, default="")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    superseded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "inventory_arrival_adjustments"
        constraints = [
            models.UniqueConstraint(
                fields=["plan_id"], condition=models.Q(active=True), name="inv_arrival_adjust_active_uq"
            ),
            models.CheckConstraint(
                condition=models.Q(kind__in=["manual", "closed"]), name="inv_arrival_adjust_kind_ck"
            ),
            models.CheckConstraint(
                condition=models.Q(quantity__gte=0), name="inv_arrival_adjust_qty_ck"
            ),
        ]
        indexes = [models.Index(fields=["plan_id", "created_at"], name="inv_arrival_adjust_plan_idx")]
