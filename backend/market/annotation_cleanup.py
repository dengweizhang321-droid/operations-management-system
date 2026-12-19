"""Hide repeated pending reviews of the same SKU, month and image, and bring them back.

Automatic recognition used to copy every open review into a new job each day. Hiding keeps one
review per candidate and parks the others as ``superseded``, the status every list, count and
reuse query already ignores. Nothing is deleted: the run id and the former status are kept on the
row, so restore_hidden_reviews returns them exactly. Committed items and audit logs are never touched.
"""
from __future__ import annotations

import re
import uuid

from django.db.models import BooleanField, Case, Count, F, Q, Value, When, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from sales.auth import Principal

from .annotation_planning import MODEL_REUSE_MARKERS
from .errors import MarketApiError
from .models import MarketAnnotationItem, MarketAnnotationJob, MarketMasterAuditLog, MarketSubcategoryTaxonomy
from .revisions import bump_revision


MAX_LIMIT = 5_000
CANDIDATE_FIELDS = ("category", "scope", "ranking_dimension", "sku_code", "month", "image_content_sha256")
OPEN_STATUSES = ("review_pending", "approved")
RUN_ID = re.compile(r"^dup-[0-9a-f]{32}$")


def _error(message: str, *, code: str = "invalid_request", status: int = 400) -> MarketApiError:
    return MarketApiError(message, code=code, status=status)


def _marker(run_id: str, status: str) -> str:
    return f"重复待审已隐藏 run={run_id} status={status}"


def _common(payload: dict[str, object], allowed: set[str]) -> tuple[str, int]:
    if not set(payload) <= {"action", "category", "limit", *allowed}:
        raise _error("待审去重参数无效")
    category, limit = payload.get("category"), payload.get("limit", MAX_LIMIT)
    if not isinstance(category, str) or not category.strip() or len(category) > 200:
        raise _error("category 不能为空")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
        raise _error(f"limit 必须是 1–{MAX_LIMIT} 的整数")
    return category.strip(), limit


def _ranked_reviews(category: str):
    """Open reviews ranked inside their candidate; rank 1 is the one that stays.

    A review that can still be committed beats one whose segment left the dictionary; then a
    person's selection or edit beats an untouched copy; then the newest wins.
    """
    usable = list(MarketSubcategoryTaxonomy.objects.filter(category=category, status="active").values_list("subcategory", flat=True))
    flag = lambda condition: Case(When(condition, then=Value(True)), default=Value(False), output_field=BooleanField())
    return MarketAnnotationItem.objects.filter(category=category, status__in=OPEN_STATUSES).exclude(
        image_content_sha256="",
    ).exclude(
        job_id__in=MarketAnnotationJob.objects.filter(category=category, status__in=["deleted", "cancelled"]).values("id"),
    ).annotate(
        _usable=flag(Q(reviewed_segment__in=usable) | Q(reviewed_segment="", ai_segment__in=usable)),
        _human=flag(Q(selected=True) | Q(status="approved") | (
            Q(reviewed_by__contains="@") & ~Q(reviewed_by__in=MODEL_REUSE_MARKERS))),
    ).annotate(_rank=Window(
        expression=RowNumber(), partition_by=[F(field) for field in CANDIDATE_FIELDS],
        order_by=[F("_usable").desc(), F("_human").desc(), F("updated_at").desc(), F("id").asc()],
    ))


def _refresh_counts(job_ids) -> None:
    """Keep the stored task totals in step. The task status is left alone: 'committed' cannot be
    undone, and a task whose other reviews are only hidden must stay restorable."""
    counts: dict[str, dict[str, int]] = {job_id: {} for job_id in job_ids}
    for row in MarketAnnotationItem.objects.filter(job_id__in=counts).exclude(status="superseded").values(
        "job_id", "status").annotate(count=Count("id")):
        counts[row["job_id"]][row["status"]] = row["count"]
    total = lambda values, *names: sum(values.get(name, 0) for name in names)
    jobs = list(MarketAnnotationJob.objects.filter(id__in=counts))
    for job in jobs:
        values = counts[job.id]
        job.total_count = sum(values.values())
        job.completed_count = total(values, "review_pending", "approved", "rejected", "committed")
        job.failed_count = total(values, "failed")
        job.reviewed_count = total(values, "approved", "rejected", "committed")
        job.committed_count = total(values, "committed")
        job.updated_at = timezone.now()
    MarketAnnotationJob.objects.bulk_update(jobs, [
        "total_count", "completed_count", "failed_count", "reviewed_count", "committed_count", "updated_at"])


def _lock_jobs(job_ids) -> None:
    # Same order as review, selection and commit: jobs first, by id, then their items.
    list(MarketAnnotationJob.objects.select_for_update().filter(id__in=job_ids).order_by("id").values_list("id", flat=True))


def hide_duplicate_reviews(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """One bounded step per call; dryRun is the default and only reads. Repeat until remaining is 0."""
    category, limit = _common(payload, {"dryRun", "runId"})
    dry_run, run_id = payload.get("dryRun", True), payload.get("runId", "")
    if not isinstance(dry_run, bool):
        raise _error("dryRun 必须是布尔值")
    if not isinstance(run_id, str) or (run_id and not RUN_ID.fullmatch(run_id)):
        raise _error("runId 无效")
    ranked = _ranked_reviews(category)
    duplicates = ranked.filter(_rank__gt=1)
    total = duplicates.count()
    result = {"dryRun": dry_run, "category": category, "duplicates": total, "hidden": 0, "remaining": total, "runId": run_id}
    if dry_run:
        kept = ranked.filter(_rank=1)
        return {**result, "kept": kept.count(), "keptHumanEdited": kept.filter(_human=True).count(),
                "hiddenHumanEdited": duplicates.filter(_human=True).count()}
    if not total:
        return result
    run_id = run_id or f"dup-{uuid.uuid4().hex}"
    chosen = list(duplicates.order_by("job_id", "id").values_list("id", "job_id")[:limit])
    job_ids = {job_id for _, job_id in chosen}
    _lock_jobs(job_ids)
    # Rank again under the locks: a review saved meanwhile may now be the one to keep.
    ids = list(_ranked_reviews(category).filter(_rank__gt=1).order_by("job_id", "id").values_list("id", flat=True)[:limit])
    ids = sorted(set(ids) & {item_id for item_id, _ in chosen})
    hidden = 0
    for status in OPEN_STATUSES:
        # version stays: it proves which saved review a person made, also after a restore.
        hidden += MarketAnnotationItem.objects.filter(id__in=ids, status=status).update(
            status="superseded", selected=False, error_message=_marker(run_id, status))
    _refresh_counts(job_ids)
    if hidden:
        MarketMasterAuditLog.objects.create(
            actor_email=principal.email.lower(), actor_role=principal.role, action="hide_duplicate_market_reviews",
            entity_type="market_annotation_duplicates", entity_id=run_id, after_json={"category": category, "hidden": hidden})
        bump_revision({"kind": "hide_duplicate_reviews", "category": category, "runId": run_id, "hidden": hidden})
    return {**result, "hidden": hidden, "remaining": total - hidden, "runId": run_id}


def restore_hidden_reviews(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    category, limit = _common(payload, {"runId"})
    run_id = payload.get("runId")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise _error("runId 无效")
    hidden = MarketAnnotationItem.objects.filter(category=category, status="superseded",
        error_message__in=[_marker(run_id, status) for status in OPEN_STATUSES])
    chosen = list(hidden.order_by("job_id", "id").values_list("id", "job_id")[:limit])
    job_ids = {job_id for _, job_id in chosen}
    _lock_jobs(job_ids)
    restored = 0
    for status in OPEN_STATUSES:
        restored += hidden.filter(id__in=[item_id for item_id, _ in chosen], error_message=_marker(run_id, status)).update(
            status=status, selected=status == "approved", error_message="")
    # A task that became fully committed while its other reviews were hidden is open for review again.
    MarketAnnotationJob.objects.filter(id__in=job_ids, status="committed").update(status="review_ready", updated_at=timezone.now())
    _refresh_counts(job_ids)
    remaining = hidden.count()
    if restored:
        MarketMasterAuditLog.objects.create(
            actor_email=principal.email.lower(), actor_role=principal.role, action="restore_hidden_market_reviews",
            entity_type="market_annotation_duplicates", entity_id=run_id, after_json={"category": category, "restored": restored})
        bump_revision({"kind": "restore_hidden_reviews", "category": category, "runId": run_id, "restored": restored})
    return {"category": category, "runId": run_id, "restored": restored, "remaining": remaining}


def close_committed_copies(items) -> set[str]:
    """Open copies of the candidates just committed, in other tasks: committing one later would
    put an older result back. Returns the tasks whose totals changed."""
    keys = {tuple(getattr(item, field) for field in CANDIDATE_FIELDS): item.id for item in items if item.image_content_sha256}
    if not keys:
        return set()
    groups: dict[tuple, list[str]] = {}
    for key in keys:
        groups.setdefault((key[0], key[1], key[2], key[4]), []).append(key[3])
    copies: dict[str, str] = {}
    for (category, scope, dimension, month), skus in groups.items():
        rows = MarketAnnotationItem.objects.filter(
            category=category, scope=scope, ranking_dimension=dimension, month=month, sku_code__in=skus, status__in=OPEN_STATUSES,
        ).exclude(id__in=keys.values())
        for row in rows.only("id", "job_id", *CANDIDATE_FIELDS):
            if tuple(getattr(row, field) for field in CANDIDATE_FIELDS) in keys:
                copies[row.id] = row.job_id
    MarketAnnotationItem.objects.filter(id__in=copies).update(
        status="superseded", selected=False, error_message="同一商品、月份和图片已入库，自动关闭")
    return set(copies.values())
