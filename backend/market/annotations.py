from __future__ import annotations

import hashlib
import math
import logging
import re
import secrets
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import IntegrityError, connection, transaction
from django.db.models import Avg, BigIntegerField, Case, CharField, Count, Exists, F, Func, JSONField, Max, Min, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Cast, Coalesce, Greatest, Substr
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from sales.auth import Principal

from .annotation_runtime import FAILURE_MESSAGES, blocked_until, record_failure, record_success, record_unknown_expirations, retry_snapshot
from . import annotation_activity
from .annotation_auto_classify import AUTO_CLASSIFIED, apply_auto_classification, auto_classification_rules, set_auto_classification
from .annotation_cleanup import close_committed_copies, hide_duplicate_reviews, restore_hidden_reviews
from .annotation_prompt_rules import prompt_issues
from .annotation_validation import (claim_validation, complete_validation, create_validation, passed_run, remove_validation_sample,
    save_validation_samples, validation_samples)
from .annotation_rejection import reject_reviews
from .annotation_planning import (MODEL_REUSE_FULL, MODEL_REUSE_MARKERS, MODEL_REUSE_PRICE, MODEL_REUSE_SIMILAR, build_job_items,
    previous_image_result, record_human_reviews,
    record_selected_reviews, no_price_is_proven)
from teruisi_backend.automation_drain import AdmissionClosed, deployed_runtime, read_gate
from .errors import MarketApiError
from .models import (
    AUTO_ANNOTATION_RULE_KIND,
    MarketAnnotationCloudRun,
    MarketAnnotationCommitReceipt,
    MarketAnnotationConcurrencySetting,
    MarketAnnotationItem,
    MarketAnnotationJob,
    MarketAnnotationLocalAgent,
    MarketAnnotationPromptAudit,
    MarketAnnotationPromptVersion,
    MarketAnnotationValidationResult,
    MarketAnnotationValidationRun,
    MarketAnnotationValidationSample,
    MarketImageCache,
    MarketImageCacheJob,
    MarketImportBatch,
    MarketMasterAuditLog,
    MarketMasterIdentity,
    MarketMasterMappingRule,
    MarketPriceSnapshot,
    MarketRankingEntry,
    MarketSkuAnnotation,
    MarketSubcategoryTaxonomy,
)
from .revisions import bump_revision, canonical_json, iso


MAX_JOB_ITEMS = 10_000
MAX_PAGE = 50_000
MAX_PAGE_SIZE = 200
MAX_FILTERED_SELECTION = 50_000
LEASE_MINUTES = 3
DISPATCH_LEASE_SECONDS = 110
# The existing Worker permits 140s inference and reserves 15s for settlement.
MIN_CLAIM_BUDGET_SECONDS = 155
MAX_DISPATCH_JOBS = 50
VALID_PRICE_TYPES = {
    "",
    "标准售价",
    "到手价",
    "券后价",
    "起售价",
    "价格区间",
    "最低规格价格",
    "定金",
    "分期金额",
    "无法判断",
    "明确无标价",
}
FORMAL_PRICE_TYPES = {"标准售价", "到手价", "券后价"}
logger = logging.getLogger(__name__)


def _error(message: str, *, code: str = "invalid_request", status: int = 400) -> MarketApiError:
    return MarketApiError(message, code=code, status=status)


def _text(value: object, label: str, maximum: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise _error(f"{label} 必须是字符串")
    normalized = value.strip()
    if required and not normalized:
        raise _error(f"{label} 不能为空")
    if len(normalized) > maximum:
        raise _error(f"{label} 超出长度上限")
    return normalized


def _integer(
    value: object,
    label: str,
    *,
    fallback: int | None = None,
    minimum: int = 0,
    maximum: int = 100_000_000,
    nullable: bool = False,
) -> int | None:
    if value is None and nullable:
        return None
    if value is None and fallback is not None:
        return fallback
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum or value > maximum:
        raise _error(f"{label} 参数无效")
    return value


def _texts(value: object, label: str, maximum: int = 50) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise _error(f"{label} 参数无效")
    result: list[str] = []
    for item in value:
        normalized = _text(item, label, 200, required=True)
        if normalized not in result:
            result.append(normalized)
    return result


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _audit(principal: Principal, action: str, entity_type: str, entity_id: str, before: object, after: object) -> MarketMasterAuditLog:
    return MarketMasterAuditLog.objects.create(
        actor_email=principal.email.lower(),
        actor_role=principal.role,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_json=before if isinstance(before, (dict, list)) else {"value": before},
        after_json=after if isinstance(after, (dict, list)) else {"value": after},
    )


def _control_version(run: MarketAnnotationCloudRun) -> str:
    raw = run.retry_state_json
    if not isinstance(raw, dict):
        raise _error("任务控制版本容器无效，请核查后操作", code="version_conflict", status=409)
    if "controlVersion" not in raw:
        return _digest("market-control-initial:" + run.job_id)
    token = raw["controlVersion"]
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise _error("任务控制版本无效，请核查后操作", code="version_conflict", status=409)
    return token


def _advance_control_version(run: MarketAnnotationCloudRun) -> None:
    run.retry_state_json = {**run.retry_state_json, "controlVersion": secrets.token_hex(32)}


def _run_retry_snapshot(run: MarketAnnotationCloudRun, configured: int) -> dict:
    return {**retry_snapshot(run.retry_state_json, configured), "controlVersion": _control_version(run)}


def _next_control_version_expression():
    token = secrets.token_hex(32)
    if connection.vendor == "postgresql":
        return Func(F("retry_state_json"), Value("{controlVersion}"), Value(token, output_field=JSONField()),
                    function="jsonb_set", output_field=JSONField())
    return Func(F("retry_state_json"), Value("$.controlVersion"), Value(token),
                function="json_set", output_field=JSONField())


def _prompt_value(row: MarketAnnotationPromptVersion) -> dict[str, object]:
    return {
        "id": row.id,
        "category": row.category,
        "version": int(row.version),
        "parentId": row.parent_id,
        "source": row.source,
        "status": row.status,
        "segments": row.segments_json,
        "promptBody": row.prompt_body,
        "changeNote": row.change_note,
        "metrics": row.metrics_json,
        "createdBy": row.created_by,
        "createdAt": iso(row.created_at),
        "activatedBy": row.activated_by,
        "activatedAt": iso(row.activated_at),
    }


def _job_value(row: MarketAnnotationJob, *, remaining_count: int | None = None) -> dict[str, object]:
    remaining = remaining_count
    if remaining is None:
        remaining = MarketAnnotationItem.objects.filter(job_id=row.id).filter(
            _retryable_items() | Q(status__in=["claimed", "inferencing"])
        ).count()
    return {
        "id": row.id,
        "category": row.category,
        "promptVersionId": row.prompt_version_id,
        "executor": row.executor,
        "modelId": row.model_id,
        "localModelName": row.local_model_name,
        "status": row.status,
        "totalCount": int(row.total_count),
        "completedCount": int(row.completed_count),
        "failedCount": int(row.failed_count),
        "reviewedCount": int(row.reviewed_count),
        "committedCount": int(row.committed_count),
        "remainingInferenceCount": remaining,
        "createdBy": row.created_by,
        "createdAt": iso(row.created_at),
        "startedAt": iso(row.started_at),
        "completedAt": iso(row.completed_at),
        "updatedAt": iso(row.updated_at),
    }


def _item_value(row: MarketAnnotationItem, segments=None) -> dict[str, object]:
    ai_recognition = bool(
        row.ai_segment
        or row.ai_image_price_cents is not None
        or row.ai_confidence_bps is not None
        or row.ai_reason
    )
    return {
        "id": row.id,
        "candidateId": row.id,
        "jobId": row.job_id,
        "category": row.category,
        "skuCode": row.sku_code,
        "rankingDimension": row.ranking_dimension,
        "scope": row.scope,
        "month": row.month,
        "imageContentSha256": row.image_content_sha256,
        "productName": row.product_name,
        "brand": row.brand,
        "sourceImageUrl": row.source_image_url,
        "resolvedImageUrl": row.resolved_image_url,
        "imageSource": row.image_source,
        "status": row.status,
        "recognitionMode": row.recognition_mode,
        "classificationStatus": "completed" if any(s and (segments is None or s in segments) for s in (row.fixed_segment, row.reviewed_segment, row.ai_segment)) else "failed" if row.status == "failed" else "processing" if row.status in {"claimed", "inferencing"} else "pending",
        "priceStatus": "no_price" if row.reviewed_price_type == "明确无标价" else "uncertain" if row.reviewed_price_type == "无法判断" else "completed" if row.status in {"review_pending", "approved", "rejected", "committed"} else "failed" if row.status == "failed" else "processing" if row.status in {"claimed", "inferencing"} else "pending",
        "aiSegment": row.ai_segment,
        "aiImagePriceCents": row.ai_image_price_cents,
        "aiPriceType": row.ai_price_type,
        "aiPriceLowCents": row.ai_price_low_cents,
        "aiPriceHighCents": row.ai_price_high_cents,
        "aiConfidenceBps": row.ai_confidence_bps,
        "aiReason": row.ai_reason,
        "modelInputBytes": int(row.model_input_bytes),
        "imageLoadMs": int(row.image_load_ms),
        "imagePrepareMs": int(row.image_prepare_ms),
        "modelCallMs": int(row.model_call_ms),
        "totalInferenceMs": int(row.total_inference_ms),
        "reviewedSegment": row.reviewed_segment,
        "reviewedImagePriceCents": row.reviewed_image_price_cents,
        "reviewedPriceType": row.reviewed_price_type,
        "reviewedPriceLowCents": row.reviewed_price_low_cents,
        "reviewedPriceHighCents": row.reviewed_price_high_cents,
        "reviewPriceSource": "history_same_image" if row.reviewed_by == "history_same_image" and row.attempt_count == 0 else "ai" if ai_recognition else "manual",
        "selected": bool(row.selected),
        "reviewedBy": row.reviewed_by,
        "reviewedAt": iso(row.reviewed_at),
        "attemptCount": int(row.attempt_count),
        "errorMessage": row.error_message,
        "version": int(row.version),
        "createdAt": iso(row.created_at),
        "updatedAt": iso(row.updated_at),
    }


def _configured_concurrency(job: MarketAnnotationJob) -> int:
    return int(MarketAnnotationConcurrencySetting.objects.filter(
        category=job.category, executor=job.executor,
    ).values_list("concurrency", flat=True).first() or (10 if job.executor == "cloud" else 1))


def _retryable_items():
    return Q(status__in=["queued", "failed"], attempt_count__lt=3)


def _has_runnable_items(job_id: str) -> bool:
    """Same predicate that gates `_set_cloud_run(running)`."""
    return MarketAnnotationItem.objects.filter(job_id=job_id).filter(
        _retryable_items() | Q(status__in=["claimed", "inferencing"]),
    ).exists()


def _mode_expression(segments):
    # Existing tasks are classified lazily; quarantined rows are never rewritten.
    return Case(
        When(recognition_mode__in=["full", "price_only"], then=F("recognition_mode")),
        When(Q(status__in=["review_pending", "approved", "rejected", "committed"]) & ~Q(reviewed_by="history_same_image"), then=Value("legacy")),
        When(reviewed_segment__in=[s for s in segments if s], then=Value("price_only")),
        default=Value("full"), output_field=CharField(),
    )


def _recognition_items(query):
    mode = MarketMasterAuditLog.objects.filter(entity_type="market_annotation_mode", entity_id=OuterRef("id")).order_by("created_at", "id")
    return query.annotate(
        recognition_mode=Coalesce(Subquery(mode.annotate(value=KeyTextTransform("recognitionMode", "after_json")).values("value")[:1]), Value(""), output_field=CharField()),
        fixed_segment=Coalesce(Subquery(mode.annotate(value=KeyTextTransform("fixedSegment", "after_json")).values("value")[:1]), Value(""), output_field=CharField()),
    )


def _record_recognition_modes(items, prompt, principal):
    records = []
    for item in items:
        if getattr(item, "recognition_mode", ""):
            continue
        fixed = item.reviewed_segment if item.reviewed_segment in prompt.segments_json and item.reviewed_by != MODEL_REUSE_FULL else ""
        records.append(MarketMasterAuditLog(actor_email=principal.email.lower(), actor_role=principal.role,
            action="market_annotation_recognition_mode", entity_type="market_annotation_mode", entity_id=item.id,
            after_json={"jobId": item.job_id, "recognitionMode": "price_only" if fixed else "full", "fixedSegment": fixed,
                        "historyReused": item.reviewed_by in {"history_same_image", *MODEL_REUSE_MARKERS} and item.attempt_count == 0}))
    MarketMasterAuditLog.objects.bulk_create(records, batch_size=500)


def _fixed_segment(item, prompt):
    segment = item.fixed_segment or item.reviewed_segment
    return segment if segment and segment in prompt.segments_json and item.recognition_mode != "full" else ""


def _queue_progress(base, prompt, now):
    completed = Q(status__in=["review_pending", "approved", "rejected", "committed"])
    identity = INFERENCE_FIELDS
    queues = {key: {"pending": 0, "processing": 0, "completed": 0, "exception": 0} for key in ("A", "B")}
    # SQL first folds other months into one inference unit, just as claiming does.
    units = _recognition_items(base).values(*identity).annotate(
        mode=Min(_mode_expression(prompt.segments_json if prompt else [])),
        active=Count("id", filter=Q(status__in=["claimed", "inferencing"], lease_expires_at__gt=now)),
        expired=Count("id", filter=Q(status__in=["claimed", "inferencing"]) & (Q(lease_expires_at__lte=now) | Q(lease_expires_at__isnull=True))),
        pending=Count("id", filter=Q(status="queued")),
        failed=Count("id", filter=Q(status="failed")),
        completed=Count("id", filter=completed),
    )
    legacy_units = 0
    for unit in units:
        if unit["mode"] == "legacy":
            legacy_units += 1
            continue
        stage = "processing" if unit["active"] else "exception" if unit["failed"] or unit["expired"] else "pending" if unit["pending"] else "completed"
        queues["A" if unit["mode"] == "full" else "B"][stage] += 1
    events = MarketMasterAuditLog.objects.filter(entity_type="market_annotation_execution", entity_id=base.first().job_id) if base.exists() else MarketMasterAuditLog.objects.none()
    history = MarketMasterAuditLog.objects.filter(entity_type="market_annotation_mode", after_json__historyReused=True)
    event_items = events.annotate(item_id=KeyTextTransform("itemId", "after_json")).values("item_id")
    return {
        "queues": queues,
        "legacyUnclassifiedUnits": legacy_units,
        "historyReusedUnits": base.filter(Q(reviewed_by="history_same_image", attempt_count=0) | Q(id__in=history.values("entity_id"))).values(*identity).distinct().count(),
        "modelCompletedUnits": events.count(),
        "newCompletedLastMinute": events.filter(created_at__gte=now - timedelta(minutes=1)).count(),
        "legacyCompletedUnits": base.filter(completed).exclude(reviewed_by="history_same_image").exclude(id__in=event_items).filter(total_inference_ms__gt=0).count(),
    }


def _inference_identity(item: MarketAnnotationItem) -> dict:
    # The same image is recognized once per job; every SKU/month showing it
    # shares that result (a fixed classification still wins, see completion).
    return {name: getattr(item, name) for name in ("job_id", *INFERENCE_FIELDS)}


def _lock_model(job: MarketAnnotationJob, *, wait: bool = True) -> bool:
    # Same-model rate-limit propagation and claims share this short transaction lock.
    # It never spans image/model HTTP calls and introduces no new persisted schema.
    if job.executor != "cloud" or connection.vendor != "postgresql":
        return True
    key = int.from_bytes(hashlib.sha256(f"market-annotation-model:{job.model_id}".encode()).digest()[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {'pg_advisory_xact_lock' if wait else 'pg_try_advisory_xact_lock'}(%s)", [key])
        result = cursor.fetchone()[0]
    return True if wait else bool(result)


def _expire_cloud_claims(job: MarketAnnotationJob, run: MarketAnnotationCloudRun, now) -> tuple[bool, bool]:
    """Quarantine expired leases. Return (quarantined, paused).

    Each expired lease is quarantined exactly as before. The run itself pauses
    only once UNKNOWN_EXPIRATION_PAUSE_THRESHOLD expirations have accumulated
    since the last successful item, so one stuck lease does not stop a job.
    """
    unknown = MarketAnnotationItem.objects.filter(
        job_id=job.id, status__in=["claimed", "inferencing"],
    ).filter(Q(lease_expires_at__lte=now) | Q(lease_expires_at__isnull=True))
    # Most dispatches have no expired inference. Avoid a correlated scan of the
    # entire queued backlog while holding the shared model lock in that case.
    if not unknown.exists():
        return False, False
    same_unknown = unknown.filter(**{field: OuterRef(field) for field in (
        "category", "scope", "sku_code", "ranking_dimension", "image_content_sha256",
    )})
    MarketAnnotationItem.objects.filter(job_id=job.id, status__in=["queued", "failed"]).filter(
        Exists(same_unknown),
    ).update(status="failed", attempt_count=Greatest(F("attempt_count"), Value(3)), error_message=FAILURE_MESSAGES["inference_result_unknown"],
             version=F("version") + 1, updated_at=now)
    expired = unknown.update(status="failed", attempt_count=Greatest(F("attempt_count"), Value(3)), lease_token_hash="", lease_agent_id="", lease_expires_at=None,
             error_message=FAILURE_MESSAGES["inference_result_unknown"], version=F("version") + 1, updated_at=now)
    if not expired:
        return False, False
    retry = _run_retry_snapshot(run, _configured_concurrency(job))
    pause = record_unknown_expirations(retry, expired)
    run.retry_state_json = retry
    if not pause:
        run.save(update_fields=["retry_state_json", "updated_at"])
        return True, False
    run.state = "paused"
    run.lease_token_hash = ""
    run.lease_expires_at = None
    run.next_run_at = None
    run.last_failure_code = "inference_result_unknown"
    run.last_failure_message = FAILURE_MESSAGES["inference_result_unknown"]
    _advance_control_version(run)
    run.save()
    return True, True


def _locked_job(job_id: str, *, wait: bool = True, model_lock: bool = True) -> MarketAnnotationJob | None:
    job = MarketAnnotationJob.objects.filter(id=job_id).first()
    if job is None or (model_lock and not _lock_model(job, wait=wait)):
        return None
    return MarketAnnotationJob.objects.select_for_update(skip_locked=not wait).filter(id=job_id).first()


INFERENCE_FIELDS = ("category", "image_content_sha256")


def _claim_candidates(job_id: str, prompt: MarketAnnotationPromptVersion, now, *, capacity: int = 50):
    # Read the small active set once through job/status indexes. A correlated
    # NOT EXISTS can choose a nested loop that rescans an 8,500-row new job for
    # every candidate when pg_stats still describes the historical jobs.
    active = list(MarketAnnotationItem.objects.filter(
        job_id=job_id, status__in=["claimed", "inferencing"], lease_expires_at__gt=now,
    ).values_list(*INFERENCE_FIELDS).distinct()[:capacity + 1])
    # Over-capacity historical state blocks admission. Never truncate identities
    # and then claim an image that was omitted from the exclusion set.
    if len(active) >= capacity:
        return MarketAnnotationItem.objects.none()
    blocked = Q()
    for identity in active:
        blocked |= Q(**dict(zip(INFERENCE_FIELDS, identity)))
    candidates = _recognition_items(MarketAnnotationItem.objects.filter(job_id=job_id)).filter(_retryable_items())
    if blocked:
        candidates = candidates.exclude(blocked)
    return candidates.annotate(queue_mode=_mode_expression(prompt.segments_json)).order_by("queue_mode", "updated_at", "id")


def _save_inference_timing(item: MarketAnnotationItem, timing: object) -> dict[str, int]:
    if not isinstance(timing, dict):
        raise _error("标注性能数据必须是对象")
    values = {}
    for key, field in (("inputBytes", "model_input_bytes"), ("imageLoadMs", "image_load_ms"),
                       ("imagePrepareMs", "image_prepare_ms"), ("modelCallMs", "model_call_ms"),
                       ("totalMs", "total_inference_ms")):
        values[key] = _integer(timing.get(key, 0), key, minimum=0) or 0
        setattr(item, field, values[key])
    return values


def _failure_reason(message: str, code: str) -> str:
    # Extract only known diagnostic tokens, never persist a vendor body or an
    # arbitrary caller's free text. Worker errors are already sanitized, but the
    # signed domain endpoint remains a second defensive persistence boundary.
    safe = re.sub(r"https?://\S+|\bBearer\s+\S+", "", message, flags=re.IGNORECASE)
    tokens = re.findall(r"\bHTTP\s*[1-5]\d{2}\b|x-opencode-(?:session|client)\b|\b(?:unsupported|missing|required|invalid)[ _-](?:parameter|session|model|endpoint)\b|\b(?:thinking|reasoning|response_format|max_tokens|finish_reason)[=: ]+(?:disabled|enabled|length|stop|unsupported)\b|\b(?:empty_response|output_truncated|invalid_json|image_hash_mismatch)\b|\bvalidation_code=(?:choices_count|choice_shape|output_truncated|finish_reason|message_unavailable|empty_response|stop_reason|tool_result|invalid_json|object_shape|schema_fields|segment_enum|price_type_enum|image_price_value|price_low_value|price_high_value|confidence_value|reason_type|no_price_not_null|no_price_evidence|response_json)(?![A-Za-z0-9_])",
                        safe, flags=re.IGNORECASE)
    detail = "; ".join(dict.fromkeys(tokens))[:500]
    return (FAILURE_MESSAGES[code] + ("；" + detail if detail else ""))[:800]


def _available_channels(run: MarketAnnotationCloudRun, configured: int, active_agents: list[str], now) -> list[int]:
    retry = retry_snapshot(run.retry_state_json, configured)
    active = {int(value.split(":", 1)[1]) for value in active_agents if value.startswith("cloud:") and value.split(":", 1)[1].isdigit()}
    spare = max(0, retry["currentConcurrency"] - len(active_agents))
    now_ms = int(now.timestamp() * 1000)
    return [lane for lane in range(retry["currentConcurrency"]) if lane not in active and blocked_until(retry, lane) <= now_ms][:spare]


def _model_cooldowns(model_ids: list[str]) -> dict[str, int]:
    model = MarketAnnotationJob.objects.filter(id=OuterRef("job_id")).values("model_id")[:1]
    rows = MarketAnnotationCloudRun.objects.filter(
        job_id__in=MarketAnnotationJob.objects.filter(executor="cloud", model_id__in=model_ids).values("id"),
    ).annotate(model=Subquery(model)).values("model").annotate(
        until=Max(Cast("retry_state_json__globalRateLimitUntil", output_field=BigIntegerField())),
    )
    return {row["model"]: int(row["until"] or 0) for row in rows}


def _model_budgets(candidates: list[MarketAnnotationJob], now) -> tuple[dict[str, int], dict[str, int]]:
    """Per-model concurrency budget and live claims, across all jobs that share the model.

    One model id is one provider account, so two categories on the same model must not each
    take a full budget. The budget is the largest configured cloud concurrency (default 10)
    among the dispatch candidates and the jobs that currently hold live leases on that model.
    """
    models = {job.model_id for job in candidates if job.model_id}
    if not models:
        return {}, {}
    # The live-lease set is small (bounded by total concurrency) and uses the lease index.
    leased = dict(MarketAnnotationItem.objects.filter(
        status__in=["claimed", "inferencing"], lease_expires_at__gt=now,
    ).values_list("job_id").annotate(count=Count("id")))
    holders = list(MarketAnnotationJob.objects.filter(
        id__in=list(leased), executor="cloud", model_id__in=models,
    ).values_list("id", "category", "model_id"))
    members = [(job.category, job.model_id) for job in candidates if job.model_id]
    members += [(category, model_id) for _, category, model_id in holders]
    settings = dict(MarketAnnotationConcurrencySetting.objects.filter(
        executor="cloud", category__in={category for category, _ in members},
    ).values_list("category", "concurrency"))
    budgets: dict[str, int] = {}
    for category, model_id in members:
        budgets[model_id] = max(budgets.get(model_id, 0), int(settings.get(category, 10)))
    in_flight: dict[str, int] = {}
    for job_id, _, model_id in holders:
        in_flight[model_id] = in_flight.get(model_id, 0) + leased[job_id]
    return budgets, in_flight


def _dispatch(params: dict[str, object]) -> dict[str, object]:
    runtime = deployed_runtime()
    if runtime is not None and read_gate(runtime):
        return {"jobs": [], "hasMore": False}
    limit = int(_integer(params.get("limit"), "limit", fallback=MAX_DISPATCH_JOBS, minimum=1, maximum=MAX_DISPATCH_JOBS))
    now = timezone.now()
    now_ms = int(now.timestamp() * 1000)
    cooldown_model = MarketAnnotationJob.objects.filter(id=OuterRef("job_id")).values("model_id")[:1]
    cooled_models = MarketAnnotationCloudRun.objects.annotate(
        cooldown_until=Cast("retry_state_json__globalRateLimitUntil", output_field=BigIntegerField()),
        cooldown_model=Subquery(cooldown_model),
    ).filter(cooldown_until__gt=now_ms).values("cooldown_model")
    runnable_items = MarketAnnotationItem.objects.filter(job_id=OuterRef("job_id")).filter(
        _retryable_items() | (Q(status__in=["claimed", "inferencing"]) & (Q(lease_expires_at__lte=now) | Q(lease_expires_at__isnull=True))),
    )
    runs_query = MarketAnnotationCloudRun.objects.filter(
        state="running",
        job_id__in=MarketAnnotationJob.objects.filter(executor="cloud", status__in=["queued", "running", "failed"]).values("id"),
    ).exclude(job_id__in=MarketAnnotationJob.objects.filter(model_id__in=Subquery(cooled_models)).values("id")).filter(
        Q(next_run_at__isnull=True) | Q(next_run_at__lte=now),
    ).filter(
        Q(lease_token_hash="") | Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=now),
    ).filter(Exists(runnable_items)).order_by(F("last_started_at").asc(nulls_first=True), "job_id")
    # Scan a bounded page before channel/model filtering so a few cooled-down jobs
    # cannot consume the caller's entire dispatch window.
    runs = list(runs_query[:MAX_DISPATCH_JOBS + 1])
    has_more = len(runs) > MAX_DISPATCH_JOBS
    runs = runs[:MAX_DISPATCH_JOBS]
    jobs = {row.id: row for row in MarketAnnotationJob.objects.filter(id__in=[run.job_id for run in runs])}
    settings = dict(MarketAnnotationConcurrencySetting.objects.filter(
        executor="cloud", category__in={job.category for job in jobs.values()},
    ).values_list("category", "concurrency"))
    active: dict[str, list[str]] = {}
    for job_id, agent in MarketAnnotationItem.objects.filter(
        job_id__in=jobs, status__in=["claimed", "inferencing"], lease_expires_at__gt=now,
    ).values_list("job_id", "lease_agent_id"):
        active.setdefault(job_id, []).append(agent)
    cooldowns = _model_cooldowns(list({job.model_id for job in jobs.values() if job.model_id}))
    budgets, in_flight = _model_budgets(list(jobs.values()), now)
    candidates = []
    for run in runs:
        job = jobs[run.job_id]
        configured = settings.get(job.category, 10)
        retry = retry_snapshot(run.retry_state_json, configured)
        if cooldowns.get(job.model_id, 0) > int(now.timestamp() * 1000):
            continue
        slots = _available_channels(run, configured, active.get(job.id, []), now)
        if slots:
            candidates.append({"run": run, "job": job, "configured": configured, "retry": retry, "slots": slots, "granted": 0})
    # Jobs sharing one model share its budget: claims already in flight count first, and the rest
    # is handed out one slot per job per round so an older job cannot take everything.
    for model_id in {entry["job"].model_id for entry in candidates}:
        room = max(0, budgets.get(model_id, 0) - in_flight.get(model_id, 0))
        group = [entry for entry in candidates if entry["job"].model_id == model_id]
        while room > 0:
            progressed = False
            for entry in group:
                if room > 0 and entry["granted"] < len(entry["slots"]):
                    entry["granted"] += 1
                    room -= 1
                    progressed = True
            if not progressed:
                break
    result = []
    for entry in candidates:
        if not entry["granted"]:
            continue
        job, run, retry = entry["job"], entry["run"], entry["retry"]
        result.append({
            "jobId": job.id, "category": job.category, "modelId": job.model_id,
            "ownerEmail": job.created_by,
            "configuredConcurrency": entry["configured"], "effectiveConcurrency": retry["currentConcurrency"],
            "activeClaims": len(active.get(job.id, [])), "availableSlots": entry["granted"],
            "modelBudget": budgets.get(job.model_id, 0), "modelInFlight": in_flight.get(job.model_id, 0),
            "nextRunAt": iso(run.next_run_at),
        })
    return {"jobs": result[:limit], "hasMore": has_more or len(result) > limit}


def _cloud_run_value(row: MarketAnnotationCloudRun, configured: int) -> dict[str, object]:
    retry = retry_snapshot(row.retry_state_json, configured)
    return {
        "jobId": row.job_id,
        "controlVersion": _control_version(row),
        "state": row.state,
        "runConcurrency": retry["currentConcurrency"],
        "targetConcurrency": configured,
        "recovering": retry["currentConcurrency"] < configured,
        "nextRunAt": iso(row.next_run_at),
        "lastFailureCode": row.last_failure_code,
        "lastFailureMessage": row.last_failure_message,
        "lastStartedAt": iso(row.last_started_at),
        "lastHeartbeatAt": iso(row.last_heartbeat_at),
        "completedAt": iso(row.completed_at),
        "updatedAt": iso(row.updated_at),
    }


def _summarize_job(job: MarketAnnotationJob) -> MarketAnnotationJob:
    """Derive live progress without writing through the reader connection."""
    items = MarketAnnotationItem.objects.filter(job_id=job.id).exclude(status="superseded")
    counts = Counter({row["status"]: row["count"] for row in items.values("status").annotate(count=Count("id"))})
    remaining = sum(counts[item] for item in ("claimed", "inferencing")) + items.filter(_retryable_items()).count()
    return _apply_job_counts(job, counts, remaining)


def _apply_job_counts(job: MarketAnnotationJob, counts: Counter, remaining: int) -> MarketAnnotationJob:
    """Apply the existing record-count/status projection without persisting it."""
    total = sum(counts.values())
    job.total_count = total
    job.completed_count = sum(counts[item] for item in ("review_pending", "approved", "rejected", "committed"))
    job.failed_count = counts["failed"]
    job.reviewed_count = sum(counts[item] for item in ("approved", "rejected", "committed"))
    job.committed_count = counts["committed"]
    if job.status not in {"cancelled", "committed", "deleted"}:
        if total and counts["committed"] == total:
            job.status = "committed"
        elif remaining == 0:
            job.status = "review_ready"
        else:
            job.status = "running" if job.started_at else "queued"
    return job


def _progress_light(params: dict[str, object]) -> dict[str, object]:
    if set(params) != {"jobId"}:
        raise _error("轻进度查询只接受 jobId")
    job_id = _text(params.get("jobId"), "jobId", 128, required=True)
    job = MarketAnnotationJob.objects.filter(id=job_id).first()
    if job is None:
        raise _error("标注任务不存在", code="not_found", status=404)
    now = timezone.now()
    # These are records, including separate months of the same inference identity.
    # Detailed deduplicated units, recognition audits and timings stay in progress.
    rows = list(MarketAnnotationItem.objects.filter(job_id=job_id).exclude(status="superseded")
        .values("status").annotate(
            count=Count("id"),
            retryable=Count("id", filter=_retryable_items()),
            active=Count("id", filter=Q(status__in=["claimed", "inferencing"], lease_expires_at__gt=now)),
        ))
    counts = Counter({row["status"]: row["count"] for row in rows})
    remaining = sum(counts[status] for status in ("claimed", "inferencing")) + sum(row["retryable"] for row in rows)
    job = _apply_job_counts(job, counts, remaining)
    cloud_run = MarketAnnotationCloudRun.objects.filter(job_id=job_id).first()
    configured = MarketAnnotationConcurrencySetting.objects.filter(
        category=job.category, executor="cloud",
    ).values_list("concurrency", flat=True).first() or 10
    return {
        "job": _job_value(job, remaining_count=remaining),
        "activeClaims": sum(row["active"] for row in rows),
        "cloudRun": _cloud_run_value(cloud_run, int(configured)) if cloud_run else None,
        "sampledAt": iso(now),
    }


def _refresh_job(job_id: str) -> MarketAnnotationJob:
    job = MarketAnnotationJob.objects.get(id=job_id)
    old_status = job.status
    job = _summarize_job(job)
    if job.status in {"review_ready", "committed"}:
        job.completed_at = job.completed_at or timezone.now()
        if job.status == "review_ready" and old_status != "review_ready":
            apply_auto_classification(job)
        runs = MarketAnnotationCloudRun.objects.select_for_update().filter(job_id=job_id)
        for run in runs:
            complete = not (run.state == "paused" and run.last_failure_code == "inference_result_unknown")
            if job.status != old_status or (complete and run.state != "completed"):
                if complete:
                    run.state = "completed"
                    run.next_run_at = None
                    run.lease_token_hash = ""
                    run.lease_expires_at = None
                    run.completed_at = job.completed_at
                _advance_control_version(run)
                run.save()
    job.save()
    return job


def _snapshot_context(query):
    cache_hash = MarketImageCache.objects.filter(
        source_url=OuterRef("image_url"), status="ready",
    ).exclude(content_sha256="").values("content_sha256")[:1]
    ranking = MarketRankingEntry.objects.filter(
        category=OuterRef("category"), scope=OuterRef("scope"), sku_code=OuterRef("sku_code"),
        ranking_dimension=OuterRef("ranking_dimension"),
    ).annotate(snapshot_month=Substr("period_end", 1, 7)).filter(snapshot_month=OuterRef("month"))
    return query.alias(current_hash=Coalesce(Subquery(cache_hash), F("image_content_sha256"))).filter(
        Exists(ranking),
    ).exclude(current_hash="")


def _matching_snapshot():
    """Correlate the same current-image rule used by the final locked write."""
    return _snapshot_context(MarketPriceSnapshot.objects.filter(
        category=OuterRef("category"), scope=OuterRef("scope"), sku_code=OuterRef("sku_code"),
        ranking_dimension=OuterRef("ranking_dimension"), month=OuterRef("month"),
    )).filter(current_hash=OuterRef("image_content_sha256"))


def _current_snapshot(item: MarketAnnotationItem, *, lock: bool = False) -> MarketPriceSnapshot | None:
    query = _snapshot_context(MarketPriceSnapshot.objects.filter(
        category=item.category,
        scope=item.scope,
        sku_code=item.sku_code,
        ranking_dimension=item.ranking_dimension,
        month=item.month,
    )).filter(current_hash=item.image_content_sha256)
    if lock:
        query = query.select_for_update()
    return query.first()


def _taxonomy(category: str) -> list[str]:
    return list(
        MarketSubcategoryTaxonomy.objects.filter(category=category, status="active")
        .values_list("subcategory", flat=True)
        .order_by("sort_order", "subcategory")
    )


def candidate_counts() -> dict[str, object]:
    categories = list(
        MarketRankingEntry.objects.exclude(category="")
        .values_list("category", flat=True)
        .distinct()
        .order_by("category")
    )
    latest_rows = (
        MarketRankingEntry.objects.filter(
            id__in=MarketMasterIdentity.objects.values("latest_entry_id")
        )
        .exclude(category="")
        .annotate(latest_month=Substr("period_end", 1, 7))
    )
    snapshot_hash = (
        MarketPriceSnapshot.objects.filter(
            category=OuterRef("category"),
            scope=OuterRef("scope"),
            sku_code=OuterRef("sku_code"),
            ranking_dimension=OuterRef("ranking_dimension"),
            month=OuterRef("latest_month"),
        )
        .exclude(image_content_sha256="")
        .values("image_content_sha256")[:1]
    )
    with_hash = latest_rows.annotate(candidate_image_hash=Subquery(snapshot_hash))
    already_annotated = MarketSkuAnnotation.objects.filter(
        category=OuterRef("category"),
        scope=OuterRef("scope"),
        ranking_dimension=OuterRef("ranking_dimension"),
        sku_code=OuterRef("sku_code"),
        image_content_sha256=OuterRef("candidate_image_hash"),
    )
    candidate_rows = (
        with_hash.exclude(candidate_image_hash__isnull=True)
        .annotate(already_annotated=Exists(already_annotated))
        .filter(already_annotated=False)
        .values("category")
        .annotate(candidate_count=Count("id"))
    )
    values = {str(row["category"]): int(row["candidate_count"]) for row in candidate_rows}
    return {
        "categories": [
            {"value": category, "candidateCount": values.get(category, 0)}
            for category in categories
        ]
    }


def _catalog(params: dict[str, object]) -> dict[str, object]:
    page = int(_integer(params.get("page"), "page", fallback=1, minimum=1, maximum=MAX_PAGE) or 1)
    page_size = int(_integer(params.get("pageSize"), "pageSize", fallback=30, minimum=10, maximum=100) or 30)
    q = _text(params.get("q", ""), "q", 120)
    rows = MarketRankingEntry.objects.filter(id__in=MarketMasterIdentity.objects.values("latest_entry_id"))
    if q:
        rows = rows.filter(Q(sku_code__icontains=q) | Q(product_name__icontains=q) | Q(brand__icontains=q))
    total = rows.count()
    items = []
    for row in rows.order_by("-period_end", "rank", "id")[(page - 1) * page_size : page * page_size]:
        snapshot = MarketPriceSnapshot.objects.filter(
            category=row.category,
            scope=row.scope,
            sku_code=row.sku_code,
            ranking_dimension=row.ranking_dimension,
            month=row.period_end[:7],
        ).first()
        image_hash = snapshot.image_content_sha256 if snapshot else ""
        annotation = MarketSkuAnnotation.objects.filter(
            category=row.category,
            scope=row.scope,
            ranking_dimension=row.ranking_dimension,
            sku_code=row.sku_code,
            image_content_sha256=image_hash,
        ).first()
        items.append(
            {
                "category": row.category,
                "scope": row.scope,
                "skuCode": row.sku_code,
                "rankingDimension": row.ranking_dimension,
                "productName": row.product_name,
                "brand": row.brand,
                "imageUrl": row.image_url,
                "imageContentSha256": image_hash,
                "segment": annotation.segment if annotation else "",
                "annotationStatus": "committed" if annotation else "pending",
            }
        )
    return {
        "items": items,
        "page": page,
        "pageSize": page_size,
        "total": total,
        "pageCount": max(1, math.ceil(total / page_size)),
        "query": q,
    }


def _review_scope(params: dict[str, object]):
    job_id = _text(params.get("jobId", ""), "jobId", 128)
    aggregate = params.get("aggregateJobs") is True
    categories = _texts(params.get("itemCategories", params.get("categories")), "itemCategories")
    query = MarketAnnotationItem.objects.exclude(status="superseded").exclude(
        job_id__in=MarketAnnotationJob.objects.filter(status="deleted").values("id")
    )
    if aggregate:
        if categories:
            query = query.filter(category__in=categories)
    elif job_id:
        query = query.filter(job_id=job_id)
    else:
        query = query.none()
    return query


def _filter_review_items(query, params: dict[str, object]):
    segments = _texts(params.get("itemSegments"), "itemSegments")
    if segments:
        query = query.filter(Q(reviewed_segment__in=segments) | Q(reviewed_segment="", ai_segment__in=segments))
    storage = _texts(params.get("storageStatuses"), "storageStatuses")
    if storage == ["committed"]:
        query = query.filter(status="committed")
    elif storage == ["pending"]:
        query = query.exclude(status="committed")
    queue = _text(params.get("reviewQueue", ""), "reviewQueue", 32)
    if queue:
        conditions = _review_queues()
        if queue not in conditions:
            raise _error("复核队列无效")
        query = query.filter(conditions[queue])
    price_types = _texts(params.get("priceTypes"), "priceTypes")
    if price_types:
        if not set(price_types) <= VALID_PRICE_TYPES:
            raise _error("价格类型筛选无效")
        query = query.filter(Q(reviewed_price_type__in=price_types) | Q(reviewed_price_type="", ai_price_type__in=price_types))
    text = _text(params.get("itemQuery", ""), "itemQuery", 120)
    if text:
        query = query.filter(Q(sku_code=text) | Q(product_name__icontains=text))
    recognition = _texts(params.get("recognitionSources"), "recognitionSources")
    if recognition == ["ai"]:
        query = query.exclude(ai_segment="", ai_image_price_cents__isnull=True, ai_confidence_bps__isnull=True, ai_reason="")
    elif recognition == ["non_ai"]:
        query = query.filter(ai_segment="", ai_image_price_cents__isnull=True, ai_confidence_bps__isnull=True, ai_reason="")
    return query


# Markers of items whose subcategory was already confirmed before this recognition.
FIXED_CLASSIFICATION_MARKERS = ["history_same_sku_segment", "history_same_image", MODEL_REUSE_PRICE, AUTO_CLASSIFIED]
DOUBTFUL_CONFIDENCE_BPS = 8_500


def _review_queues() -> dict[str, Q]:
    """What a person still has to decide, in three lists that never overlap.

    Open reviews outside all three need no decision: the subcategory is confirmed and the image
    holds no price that could become official.
    """
    open_review = Q(status__in=["review_pending", "approved"])
    undecided = ~Q(reviewed_by__in=FIXED_CLASSIFICATION_MARKERS)
    other = Q(reviewed_segment="其他") | Q(reviewed_segment="", ai_segment="其他")
    unclear = Q(reviewed_price_type="无法判断") | Q(reviewed_price_type="", ai_price_type="无法判断")
    formal = Q(reviewed_price_type__in=FORMAL_PRICE_TYPES, reviewed_image_price_cents__isnull=False)
    doubtful = unclear | (undecided & other) | ((undecided | formal) & Q(ai_confidence_bps__lt=DOUBTFUL_CONFIDENCE_BPS))
    # Once a person saved the row it is no longer in doubt, whatever the model's confidence was.
    doubtful &= ~Q(reviewed_by__contains="@")
    return {
        "price": open_review & formal & ~doubtful,
        "classification": open_review & undecided & ~formal & ~doubtful,
        "doubt": open_review & doubtful,
    }


def _review_eligibility(scope_query, *, require_snapshot: bool = True):
    """Use the same completed-item and Prompt rules for counts, rows and writes.

    Task metadata is intentionally independent of the workspace's recent-job
    window. Group predicates by Prompt instead of inspecting every item in Python.
    """
    jobs = list(MarketAnnotationJob.objects.filter(id__in=scope_query.values("job_id"))
                .exclude(status__in=["deleted", "cancelled", "committed"])
                .values("id", "category", "prompt_version_id"))
    prompts = {row.id: row for row in MarketAnnotationPromptVersion.objects.filter(
        id__in={job["prompt_version_id"] for job in jobs}
    )}
    taxonomy: dict[str, set[str]] = {}
    for category, segment in MarketSubcategoryTaxonomy.objects.filter(
        category__in={job["category"] for job in jobs}, status="active"
    ).values_list("category", "subcategory"):
        taxonomy.setdefault(category, set()).add(segment)
    contexts = {}
    groups: dict[tuple[str, str], list[str]] = {}
    for job in jobs:
        prompt = prompts.get(job["prompt_version_id"])
        segments = [segment for segment in prompt.segments_json if segment in taxonomy.get(job["category"], set())] if prompt and prompt.category == job["category"] else []
        contexts[job["id"]] = {"segments": segments, "ready": True}
        if segments:
            groups.setdefault((job["category"], job["prompt_version_id"]), []).append(job["id"])
    eligible = Q(pk__in=[])
    for (category, _prompt_id), job_ids in groups.items():
        segments = contexts[job_ids[0]]["segments"]
        eligible |= Q(category=category, job_id__in=job_ids) & (
            Q(reviewed_segment__in=segments) | Q(reviewed_segment="", ai_segment__in=segments)
        )
    # A rejected result waits for a new recognition; selecting a whole filter must never revive it.
    eligible &= Q(status__in=["review_pending", "approved"])
    if require_snapshot:
        eligible &= Q(Exists(_matching_snapshot()))
    return eligible, contexts


def _selection_counts(scope_query, query, eligibility) -> dict[str, object]:
    """The four snapshot-dependent counts. Single source for `_review` and the deferred read."""
    counts = query.filter(eligibility).aggregate(reviewable=Count("id"), selected=Count("id", filter=Q(selected=True)))
    return {
        "filteredReviewableCount": counts["reviewable"],
        "filteredSelectedCount": counts["selected"],
        "scopeSelectedCount": scope_query.filter(eligibility, selected=True).count(),
        "staleSelectedCount": scope_query.filter(status="approved", selected=True).exclude(Exists(_matching_snapshot())).count(),
    }


def _review_selection_counts(params: dict[str, object]) -> dict[str, object]:
    scope_query = _review_scope(params)
    query = _filter_review_items(scope_query, params)
    eligibility, _contexts = _review_eligibility(scope_query)
    # The tab counts follow every other filter, so they say what each tab would list.
    unqueued = _filter_review_items(scope_query, {**params, "reviewQueue": "", "storageStatuses": [], "recognitionSources": []})
    queues = unqueued.aggregate(**{name: Count("id", filter=condition) for name, condition in _review_queues().items()})
    return {"selection": {**_selection_counts(scope_query, query, eligibility), "deferred": False}, "queues": queues}


def _review(params: dict[str, object], *, defer_selection: bool = False) -> dict[str, object]:
    item_page = int(_integer(params.get("itemPage"), "itemPage", fallback=1, minimum=1, maximum=MAX_PAGE) or 1)
    item_page_size = int(_integer(params.get("itemPageSize"), "itemPageSize", fallback=20, minimum=10, maximum=MAX_PAGE_SIZE) or 20)
    scope_query = _review_scope(params)
    query = _filter_review_items(scope_query, params)
    eligibility, contexts = _review_eligibility(scope_query)
    total = query.count()
    # Two steps: slice plain ids first, then compute the audit-log/snapshot columns only for the page.
    page_ids = list(query.order_by("-created_at", "id").values_list("id", flat=True)[(item_page - 1) * item_page_size : item_page * item_page_size])
    rows_by_id = {row.id: row for row in _recognition_items(MarketAnnotationItem.objects.filter(id__in=page_ids)).annotate(snapshot_valid=Exists(_matching_snapshot()))}
    page_rows = [rows_by_id[item_id] for item_id in page_ids if item_id in rows_by_id]
    items = []
    for row in page_rows:
        context = contexts.get(row.job_id, {"segments": [], "ready": False})
        items.append({**_item_value(row, context["segments"]), "reviewJobReady": context["ready"], "reviewSegments": context["segments"], "snapshotValid": row.snapshot_valid})
    if defer_selection:
        selection = {"filteredReviewableCount": None, "filteredSelectedCount": None, "scopeSelectedCount": None, "staleSelectedCount": None, "deferred": True}
    else:
        selection = _selection_counts(scope_query, query, eligibility)
    return {
        "items": items,
        "itemPagination": {"page": item_page, "pageSize": item_page_size, "total": total, "pageCount": max(1, math.ceil(total / item_page_size))},
        "reviewSummary": {
            "jobCount": scope_query.values("job_id").distinct().count(),
            "recordCount": scope_query.count(),
            "uniqueCandidateCount": scope_query.values("category", "scope", "sku_code", "ranking_dimension", "month", "image_content_sha256").distinct().count(),
        },
        "selection": selection,
    }


def annotation_workspace(params: dict[str, object], principal: Principal, *, candidate_count: bool = True) -> dict[str, object]:
    review = _review(params, defer_selection=params.get("deferSelectionCounts") is True)
    categories = []
    counts_by_category = {item["value"]: item["candidateCount"] for item in candidate_counts()["categories"]} if candidate_count else {}
    for row in MarketRankingEntry.objects.exclude(category="").values("category").annotate(count=Count("sku_code", distinct=True)).order_by("-count", "category")[:200]:
        categories.append({"value": row["category"], "count": row["count"], "candidateCount": counts_by_category.get(row["category"]) if candidate_count else None})
    review_categories = list(
        MarketAnnotationItem.objects.exclude(category="").values(value=F("category"))
        .annotate(jobCount=Count("job_id", distinct=True), recordCount=Count("id"))
        .order_by("-jobCount", "-recordCount", "value")[:200]
    )
    prompts = [_prompt_value(row) for row in MarketAnnotationPromptVersion.objects.exclude(status="deleted").order_by("category", "-version")[:300]]
    jobs = [_job_value(row) for row in MarketAnnotationJob.objects.exclude(status="deleted").order_by("-created_at")[:50]]
    settings = [
        {"category": row.category, "executor": row.executor, "concurrency": row.concurrency, "updatedBy": row.updated_by, "updatedAt": iso(row.updated_at)}
        for row in MarketAnnotationConcurrencySetting.objects.order_by("category", "executor")[:400]
    ]
    setting_map = {(item["category"], item["executor"]): int(item["concurrency"]) for item in settings}
    cloud_runs = []
    recent_runs = list(MarketAnnotationCloudRun.objects.order_by("-updated_at")[:100])
    job_categories = dict(MarketAnnotationJob.objects.filter(id__in=[run.job_id for run in recent_runs]).values_list("id", "category"))
    for run in recent_runs:
        cloud_runs.append(_cloud_run_value(run, setting_map.get((job_categories.get(run.job_id, ""), "cloud"), 10)))
    validation_runs = []
    for run in MarketAnnotationValidationRun.objects.order_by("-created_at")[:30]:
        validation_runs.append(
            {
                "id": run.id,
                "category": run.category,
                "baselinePromptId": run.baseline_prompt_id,
                "candidatePromptId": run.candidate_prompt_id,
                "modelId": run.model_id,
                "status": run.status,
                "seed": run.seed,
                "requestedSampleCount": run.requested_sample_count,
                "sampleCount": run.sample_count,
                "sampleHash": run.sample_hash,
                "metrics": run.metrics_json,
                "gate": run.gate_json,
                "createdBy": run.created_by,
                "createdAt": iso(run.created_at),
                "completedAt": iso(run.completed_at),
            }
        )
    validation_results = [
        {
            "id": row.id,
            "runId": row.run_id,
            "promptVersionId": row.prompt_version_id,
            "status": row.status,
            "predictedSegment": row.predicted_segment,
            "predictedImagePriceCents": row.predicted_image_price_cents,
            "confidenceBps": row.confidence_bps,
            "isCorrect": row.is_correct,
            "errorMessage": row.error_message,
            **row.sample_snapshot_json,
        }
        for row in MarketAnnotationValidationResult.objects.order_by("-created_at")[:500]
    ]
    agents = []
    if principal.role == "admin":
        agents = [
            {
                "id": row.id,
                "name": row.name,
                "status": row.status,
                "capabilities": row.capabilities_json,
                "createdBy": row.created_by,
                "createdAt": iso(row.created_at),
                "lastSeenAt": iso(row.last_seen_at),
                "revokedAt": iso(row.revoked_at),
            }
            for row in MarketAnnotationLocalAgent.objects.order_by("-created_at")[:50]
        ]
    return {
        "categories": categories,
        "reviewCategories": review_categories,
        "taxonomy": list(MarketSubcategoryTaxonomy.objects.filter(status="active").values("category", value=F("subcategory")).order_by("category", "sort_order", "subcategory")[:2000]),
        "prompts": prompts,
        "jobs": jobs,
        "concurrencySettings": settings,
        "cloudRuns": cloud_runs,
        "autoAnnotation": auto_annotation_rules(),
        "autoClassification": auto_classification_rules(),
        **review,
        "models": [],
        "textModels": [],
        "catalog": _catalog(params) if params.get("includeCatalog") is True else {"items": [], "page": 1, "pageSize": 30, "total": 0, "pageCount": 1, "query": ""},
        "validationRuns": validation_runs,
        "validationResults": validation_results,
        "agents": agents,
    }


def execute_annotation_query(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    if set(payload) != {"operation", "view", "params"} or payload.get("operation") != "annotations":
        raise _error("市场标注查询字段无效")
    view = payload.get("view")
    params = payload.get("params")
    if not isinstance(params, dict):
        raise _error("市场标注查询参数无效")
    if view == "candidate_counts":
        return candidate_counts()
    if view == "dispatch":
        return _dispatch(params)
    if view == "progress_light":
        return _progress_light(params)
    if view == "auto_annotation_due":
        return _auto_annotation_due(params)
    if view == "progress":
        job_id = _text(params.get("jobId"), "jobId", 128, required=True)
        job = MarketAnnotationJob.objects.filter(id=job_id).first()
        if not job:
            raise _error("标注任务不存在", code="not_found", status=404)
        job = _summarize_job(job)
        now = timezone.now()
        active = MarketAnnotationItem.objects.filter(
            job_id=job_id,
            status__in=["claimed", "inferencing"],
            lease_expires_at__gt=now,
        ).count()
        base = MarketAnnotationItem.objects.filter(job_id=job_id).exclude(status="superseded")
        prompt = MarketAnnotationPromptVersion.objects.filter(id=job.prompt_version_id).first()
        unique_units = base.values(
            "category", "scope", "sku_code", "ranking_dimension", "image_content_sha256"
        ).distinct().count()
        remaining_units = base.filter(
            _retryable_items() | Q(status__in=["claimed", "inferencing"])
        ).values(
            "category", "scope", "sku_code", "ranking_dimension", "image_content_sha256"
        ).distinct().count()
        recent_measured = base.filter(total_inference_ms__gt=0).order_by("-updated_at", "id").values("id")[:100]
        measured = base.filter(id__in=Subquery(recent_measured))
        performance = measured.aggregate(
            imageLoadMs=Avg("image_load_ms"),
            imagePrepareMs=Avg("image_prepare_ms"),
            modelCallMs=Avg("model_call_ms"),
            totalInferenceMs=Avg("total_inference_ms"),
            modelInputBytes=Avg("model_input_bytes"),
        )
        cloud_run = MarketAnnotationCloudRun.objects.filter(job_id=job_id).first()
        configured = MarketAnnotationConcurrencySetting.objects.filter(
            category=job.category, executor="cloud"
        ).values_list("concurrency", flat=True).first() or 10
        return {
            "job": _job_value(job),
            "activeClaims": active,
            "uniqueInferenceUnits": unique_units,
            "remainingInferenceUnits": remaining_units,
            "cloudRun": _cloud_run_value(cloud_run, int(configured)) if cloud_run else None,
            **_queue_progress(base, prompt, now),
            "performance": {
                "measuredCount": measured.count(),
                "averageImageLoadMs": round(performance["imageLoadMs"] or 0),
                "averageImagePrepareMs": round(performance["imagePrepareMs"] or 0),
                "averageModelCallMs": round(performance["modelCallMs"] or 0),
                "averageTotalInferenceMs": round(performance["totalInferenceMs"] or 0),
                "averageModelInputBytes": round(performance["modelInputBytes"] or 0),
            },
        }
    if view == "catalog":
        return {"catalog": _catalog(params)}
    if view == "review":
        return _review(params, defer_selection=params.get("deferSelectionCounts") is True)
    if view == "validation_samples":
        return validation_samples({"category": params.get("itemCategory", "")})
    if view == "review_selection_counts":
        return _review_selection_counts(params)
    if view in {"workspace", "workspace_fast"}:
        return annotation_workspace(params, principal, candidate_count=view == "workspace")
    raise _error("不支持的市场标注视图")


@transaction.atomic
def _create_prompt(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    category = _text(payload.get("category"), "category", 200, required=True)
    segments = _texts(payload.get("segments"), "segments", 200)
    if not segments:
        raise _error("Prompt 必须包含细分品类枚举")
    taxonomy = set(_taxonomy(category))
    if taxonomy and set(segments) != taxonomy:
        raise _error("Prompt 枚举必须与当前细分品类字典完全一致", code="version_conflict", status=409)
    body = _text(payload.get("promptBody"), "promptBody", 50_000, required=True)
    parent_id = _text(payload.get("parentId", ""), "parentId", 128)
    if connection.vendor == "postgresql":
        # Lock the category even when it has no rows yet. Request-id locks do
        # not serialize two independent creates; the unique constraint remains
        # the final integrity guard. The lock lives through insertion + audit.
        key = int.from_bytes(hashlib.sha256(f"market-prompt-version\n{category}".encode()).digest()[:8], "big", signed=True)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])
    version = (MarketAnnotationPromptVersion.objects.filter(category=category).aggregate(value=Max("version"))["value"] or 0) + 1
    row = MarketAnnotationPromptVersion.objects.create(
        id=f"market-prompt-{uuid.uuid4()}",
        category=category,
        version=version,
        parent_id=parent_id or None,
        source=_text(payload.get("source", "manual"), "source", 32),
        segments_json=segments,
        prompt_body=body,
        change_note=_text(payload.get("changeNote", ""), "changeNote", 500),
        created_by=principal.email.lower(),
    )
    MarketAnnotationPromptAudit.objects.create(id=f"market-prompt-audit-{uuid.uuid4()}", prompt_id=row.id, category=category, action="create", reason=row.change_note, actor=principal.email.lower())
    _audit(principal, "create_market_annotation_prompt", "market_annotation_prompt", row.id, {}, _prompt_value(row))
    return {**_prompt_value(row), "issues": prompt_issues(body, segments)}


def auto_annotation_rules() -> list[dict[str, object]]:
    """Per-category automatic recognition settings, stored as mapping rules (no schema of its own)."""
    return [
        {"category": row.category, "enabled": row.status == "published", "modelId": row.target_value,
         "updatedBy": row.created_by, "updatedAt": iso(row.updated_at)}
        for row in MarketMasterMappingRule.objects.filter(kind=AUTO_ANNOTATION_RULE_KIND).order_by("category")[:200]
    ]


def _candidate_rows(category: str):
    return MarketRankingEntry.objects.filter(
        category=category,
        ranking_dimension="SKU",
        id__in=MarketMasterIdentity.objects.values("latest_entry_id"),
    ).order_by("-period_end", "rank", "id")


def _month_candidate_rows(category: str, month: str):
    """SKU ranking rows of one month, one row per identity, in _candidate_rows order.

    _candidate_rows only offers each identity's LATEST row, so an identity that is
    also present in a later month can never be planned for an earlier one.
    """
    rows = MarketRankingEntry.objects.filter(
        category=category,
        ranking_dimension="SKU",
        period_end__gte=f"{month}-01",
        period_end__lte=f"{month}-31",
    ).defer("raw_json").order_by("-period_end", "rank", "id")
    seen: set[tuple[str, str, str, str]] = set()
    for row in rows.iterator(chunk_size=1_000):
        identity = (row.category, row.scope, row.ranking_dimension, row.sku_code)
        if identity in seen:
            continue
        seen.add(identity)
        yield row


@transaction.atomic
def _create_job(payload: dict[str, object], principal: Principal, *, owner_email: str | None = None) -> dict[str, object]:
    category = _text(payload.get("category"), "category", 200, required=True)
    prompt_id = _text(payload.get("promptVersionId"), "promptVersionId", 128, required=True)
    executor = _text(payload.get("executor", "cloud"), "executor", 16, required=True)
    if executor not in {"cloud", "local"}:
        raise _error("执行器必须是 cloud 或 local")
    prompt = MarketAnnotationPromptVersion.objects.select_for_update().filter(id=prompt_id, category=category).first()
    if not prompt or prompt.status != "active":
        raise _error("标注任务必须绑定当前激活 Prompt", code="version_conflict", status=409)
    if set(prompt.segments_json) != set(_taxonomy(category)) and _taxonomy(category):
        raise _error("Prompt 枚举已过期", code="version_conflict", status=409)
    limit = int(_integer(payload.get("limit"), "limit", fallback=100, minimum=1, maximum=MAX_JOB_ITEMS) or 100)
    model_id = _text(payload.get("modelId", ""), "modelId", 128)
    local_model = _text(payload.get("localModelName", ""), "localModelName", 200)
    if executor == "cloud" and not model_id:
        raise _error("云端标注必须选择视觉模型")
    if executor == "local" and not local_model:
        raise _error("本地标注必须指定本地模型")
    month = _text(payload.get("month") if payload.get("month") is not None else "", "month", 7)
    if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        raise _error("month 必须是 YYYY-MM 格式")
    work_key_fields = {"category": category, "promptVersionId": prompt_id, "executor": executor, "modelId": model_id if executor == "cloud" else "", "localModelName": local_model if executor == "local" else ""}
    if month:
        # Month-scoped jobs must never be reused as (or reuse) the all-months job.
        work_key_fields["month"] = month
    work_key = _digest(canonical_json(work_key_fields))
    existing = MarketAnnotationJob.objects.filter(work_key=work_key, status__in=["queued", "running", "failed"]).first()
    if existing:
        existing = _locked_job(existing.id)
        existing = _refresh_job(existing.id)
        if existing.status in {"queued", "running", "failed"}:
            return {**_job_value(existing), "reused": True}
    job_id = f"market-annotation-job-{uuid.uuid4()}"
    candidates = _month_candidate_rows(category, month) if month else _candidate_rows(category)
    carried: list[MarketAnnotationItem] = []
    items = build_job_items(candidates, prompt, job_id, model_id=model_id, executor=executor, local_model_name=local_model, limit=limit, carried=carried)
    runnable = any(item.status == "queued" for item in items)
    job = MarketAnnotationJob.objects.create(
        id=job_id,
        category=category,
        prompt_version_id=prompt_id,
        executor=executor,
        model_id=model_id or None,
        local_model_name=local_model,
        work_key=work_key,
        reuse_status="ready",
        # A plan fully satisfied by earlier results needs no model call and is ready at once,
        # so it never holds the work key open against the next import.
        status="queued" if runnable else "review_ready",
        total_count=len(items),
        completed_count=sum(1 for item in items if item.status == "review_pending"),
        created_by=(owner_email or principal.email).lower(),
        completed_at=timezone.now() if not runnable else None,
    )
    MarketAnnotationItem.objects.bulk_create(items, batch_size=500)
    _record_recognition_modes(items, prompt, principal)
    _publish_model_reuse_snapshots([*items, *carried], prompt)
    if not runnable:
        apply_auto_classification(job)
    if executor == "cloud":
        MarketAnnotationCloudRun.objects.create(job_id=job.id, state="paused" if runnable else "completed",
            completed_at=None if runnable else job.completed_at, retry_state_json={})
    _audit(principal, "create_market_annotation_job", "market_annotation_job", job.id, {}, {"category": category, "promptVersionId": prompt_id, "executor": executor, "totalCount": len(items)})
    return {**_job_value(job), "reused": False}


def _publish_model_reuse_snapshots(items, prompt) -> int:
    """Write copied model prices to the matching current-image snapshots, as a completion does."""
    reused = {(item.scope, item.sku_code, item.ranking_dimension, item.month): item for item in items
              if item.status == "review_pending" and item.reviewed_by in MODEL_REUSE_MARKERS}
    if not reused:
        return 0
    cache_hash = MarketImageCache.objects.filter(source_url=OuterRef("image_url"), status="ready").exclude(
        content_sha256="",
    ).values("content_sha256")[:1]
    now = timezone.now()
    changed = []
    skus = sorted({key[1] for key in reused})
    for start in range(0, len(skus), 500):
        rows = MarketPriceSnapshot.objects.filter(
            category=prompt.category, sku_code__in=skus[start:start + 500], confirmed_market_price_cents__isnull=True,
        ).annotate(current_hash=Coalesce(Subquery(cache_hash), F("image_content_sha256")))
        for row in rows:
            item = reused.get((row.scope, row.sku_code, row.ranking_dimension, row.month))
            if item is None or row.current_hash != item.image_content_sha256:
                continue
            row.ai_image_price_cents, row.ai_price_type = item.ai_image_price_cents, item.ai_price_type
            row.ai_confidence_bps, row.ai_reason = item.ai_confidence_bps, item.ai_reason
            row.confirmation_status, row.source_job_item_id, row.prompt_version_id = "ai_pending", item.id, prompt.id
            if item.ai_price_low_cents is not None:
                row.price_low_cents = item.ai_price_low_cents
            if item.ai_price_high_cents is not None:
                row.price_high_cents = item.ai_price_high_cents
            row.updated_at = now
            changed.append(row)
    MarketPriceSnapshot.objects.bulk_update(changed, [
        "ai_image_price_cents", "ai_price_type", "ai_confidence_bps", "ai_reason", "confirmation_status",
        "source_job_item_id", "prompt_version_id", "price_low_cents", "price_high_cents", "updated_at",
    ], batch_size=500)
    return len(changed)


def _set_concurrency(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    category = _text(payload.get("category"), "category", 200, required=True)
    executor = _text(payload.get("executor"), "executor", 16, required=True)
    if executor not in {"cloud", "local"}:
        raise _error("执行器必须是 cloud 或 local")
    concurrency = int(_integer(payload.get("concurrency"), "concurrency", minimum=1, maximum=50) or 1)
    row, _ = MarketAnnotationConcurrencySetting.objects.update_or_create(
        category=category,
        executor=executor,
        defaults={"concurrency": concurrency, "updated_by": principal.email.lower()},
    )
    _audit(principal, "set_market_annotation_concurrency", "market_annotation_concurrency", f"{category}|{executor}", {}, {"concurrency": concurrency})
    return {"category": category, "executor": executor, "concurrency": concurrency, "updatedBy": row.updated_by, "updatedAt": iso(row.updated_at)}


@transaction.atomic
def _set_cloud_run(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    started = time.perf_counter()
    job_id = _text(payload.get("jobId"), "jobId", 128, required=True)
    state = _text(payload.get("state"), "state", 16, required=True)
    if state not in {"running", "paused"}:
        raise _error("云端后台状态必须是 running 或 paused")
    job = _locked_job(job_id)
    if not job or job.executor != "cloud" or job.status in {"cancelled", "committed", "deleted", "review_ready"}:
        raise _error("云端标注任务不存在或已经结束", code="version_conflict", status=409)
    if state == "running" and not MarketAnnotationItem.objects.filter(job_id=job.id).filter(
        _retryable_items() | Q(status__in=["claimed", "inferencing"]),
    ).exists():
        raise _error("此批次已无可重试的识别项，请创建下一批", code="version_conflict", status=409)
    run, _ = MarketAnnotationCloudRun.objects.get_or_create(job_id=job_id, defaults={"state": "paused"})
    run = MarketAnnotationCloudRun.objects.select_for_update().get(job_id=job_id)
    before_version = _control_version(run)
    operation_id = payload.get("operationId", "")
    if operation_id and payload.get("expectedControlVersion") != before_version:
        raise _error("任务控制版本已变化，请刷新状态后操作", code="version_conflict", status=409)
    before = {"state": run.state, "controlVersion": before_version}
    if operation_id:
        logger.info("Market control phase=job_run_locked operation=%s elapsed_ms=%.3f", operation_id, (time.perf_counter() - started) * 1000)

    def control_result(accepted: bool, quarantined: bool) -> dict[str, object]:
        _advance_control_version(run)
        run.save()
        result = {**_cloud_run_value(run, _configured_concurrency(job)),
                  "operationId": operation_id, "requestId": "annotation-control-" + operation_id if operation_id else "",
                  "targetState": state, "beforeControlVersion": before_version,
                  "afterControlVersion": _control_version(run), "effectiveState": run.state,
                  "resumeAccepted": accepted, "quarantinedExpiredClaims": quarantined}
        audit = _audit(principal, "set_market_annotation_cloud_run_state", "market_annotation_cloud_run", job_id,
                       before, result)
        if operation_id:
            logger.info("Market control phase=control_audited operation=%s elapsed_ms=%.3f", operation_id, (time.perf_counter() - started) * 1000)
        return {**result, "auditId": str(audit.id), "committedAt": iso(audit.created_at)}

    quarantined = _expire_cloud_claims(job, run, timezone.now())[0] if state == "running" else False
    if operation_id:
        logger.info("Market control phase=expired_claims_checked operation=%s elapsed_ms=%.3f", operation_id, (time.perf_counter() - started) * 1000)
    if state == "running" and not MarketAnnotationItem.objects.filter(job_id=job.id).filter(
        _retryable_items() | Q(status__in=["claimed", "inferencing"]),
    ).exists():
        # Persist quarantine and return its actual state; raising would roll it back.
        _refresh_job(job.id)
        run.refresh_from_db()
        return control_result(False, quarantined)
    configured = _configured_concurrency(job)
    if state == "paused" or run.state != "running":
        run.lease_token_hash = ""
        run.lease_expires_at = None
        run.next_run_at = timezone.now() if state == "running" else None
        if state == "running":
            # An explicit human resume starts recovery afresh. Repeated Start does not reset backoff.
            global_until = retry_snapshot(run.retry_state_json, configured)["globalRateLimitUntil"]
            run.retry_state_json = {**retry_snapshot({}, configured), "controlVersion": _control_version(run)}
            run.retry_state_json["globalRateLimitUntil"] = global_until
            run.last_failure_code = ""
            run.last_failure_message = ""
            run.completed_at = None
    failure_code = _text(payload.get("failureCode", ""), "failureCode", 64)
    if failure_code and state == "paused":
        run.last_failure_code = failure_code if failure_code in FAILURE_MESSAGES else "annotation_failed"
        run.last_failure_message = FAILURE_MESSAGES[run.last_failure_code]
    elif state == "paused":
        # A pause without a failure reason is a person's decision; automatic recovery must respect it.
        run.retry_state_json = {**run.retry_state_json, "manualPause": True}
    run.state = state
    return control_result(state == "running", quarantined)


SIMILAR_IMAGE_REASON = "画面与上一张主图一致，沿用其结果："
ACTIVE_JOB_STATUSES = ["queued", "running", "failed"]
# Must match INTERNAL_ANNOTATION_PRINCIPAL in lib/market/django-annotation-scheduled.ts.
INTERNAL_ANNOTATION_RUNNER_EMAIL = "market-annotation-runner@teruisi.internal"
# A pause that is neither a human decision nor a permanent fault may be lifted automatically,
# but not sooner than this after it happened, so a failing provider is not retried every minute.
AUTO_RESUME_COOLDOWN = timedelta(minutes=15)
AUTO_RESUME_MAX_PER_CALL = 10
PERMANENT_PAUSE_CODES = {"model_configuration", "authorization_revoked"}
AUTO_TRIGGER_BATCH_WINDOW = 200


def _conflicting_model_job(category: str, model_id: str) -> MarketAnnotationJob | None:
    """An unfinished job for this category on another model. Progress is derived, not trusted from the row."""
    others = MarketAnnotationJob.objects.filter(
        category=category, executor="cloud", status__in=ACTIVE_JOB_STATUSES,
    ).exclude(model_id=model_id).order_by("created_at")[:20]
    for job in others:
        if _summarize_job(job).status in {"queued", "running", "failed"}:
            return job
    return None


@transaction.atomic
def _start_category_recognition(
    payload: dict[str, object], principal: Principal, *, owner_email: str | None = None,
) -> dict[str, object]:
    """Create (or reuse) the category's cloud job on the active prompt and let the background runner take it."""
    category = _text(payload.get("category"), "category", 200, required=True)
    model_id = _text(payload.get("modelId"), "modelId", 128, required=True)
    prompt = MarketAnnotationPromptVersion.objects.filter(category=category, status="active").order_by("-version").first()
    if prompt is None:
        raise _error("该三级类目没有已激活的 Prompt，请先在 AI 标注中激活后再识别", code="version_conflict", status=409)
    conflict = _conflicting_model_job(category, model_id)
    if conflict is not None:
        raise _error(
            f"该三级类目已有使用其他模型的未完成识别任务（{conflict.id}），为避免同一批图片重复付费，请先让它完成或在 AI 标注中处理后再切换模型",
            code="version_conflict", status=409,
        )
    created = _create_job({
        "category": category, "promptVersionId": prompt.id, "executor": "cloud",
        "modelId": model_id, "limit": MAX_JOB_ITEMS,
    }, principal, owner_email=owner_email)
    job_id = str(created["id"])
    started = False
    if _has_runnable_items(job_id):
        started = _set_cloud_run({"jobId": job_id, "state": "running"}, principal)["state"] == "running"
    return {**created, "jobId": job_id, "started": started}


@transaction.atomic
def _set_auto_annotation(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    category = _text(payload.get("category"), "category", 200, required=True)
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise _error("enabled 必须是布尔值")
    model_id = _text(payload.get("modelId", ""), "modelId", 128)
    if not (MarketSubcategoryTaxonomy.objects.filter(category=category).exists()
            or MarketAnnotationPromptVersion.objects.filter(category=category, status="active").exists()):
        raise _error("三级类目不存在，请先建立细分品类字典或激活 Prompt", code="not_found", status=404)
    if enabled and not model_id:
        raise _error("启用自动识别必须选择视觉模型")
    rule_id = "market-auto-annotation-" + _digest(category)[:32]
    rule = MarketMasterMappingRule.objects.select_for_update().filter(id=rule_id).first()
    if rule is None and not enabled:
        return {"category": category, "enabled": False, "modelId": "", "updatedBy": "", "updatedAt": None}
    before = {"enabled": rule.status == "published", "modelId": rule.target_value} if rule else {}
    status = "published" if enabled else "disabled"
    if rule is None:
        rule = MarketMasterMappingRule.objects.create(
            id=rule_id, kind=AUTO_ANNOTATION_RULE_KIND, category=category, source_value="cloud",
            target_value=model_id, status=status, created_by=principal.email.lower(),
        )
    else:
        rule.target_value = model_id or rule.target_value
        rule.status = status
        rule.version += 1
        # The saving administrator becomes the owner of jobs created from now on.
        rule.created_by = principal.email.lower()
        rule.save()
    after = {"enabled": enabled, "modelId": rule.target_value}
    _audit(principal, "set_market_auto_annotation", "market_auto_annotation", category, before, after)
    return {"category": category, "enabled": enabled, "modelId": rule.target_value,
            "updatedBy": rule.created_by, "updatedAt": iso(rule.updated_at)}


def _auto_trigger_categories(categories: set[str]) -> set[str]:
    """Categories that an import touched after the category's newest annotation job was created.

    "Touched" means: a batch whose image-cache job has completed lists the category in its
    `scope_json.ranges`. This reads the small set of finished cache jobs and their batch rows
    (never the 400k-row ranking table), so the query count is constant however many
    categories have a rule. Batches without a readable `ranges` list never trigger.
    """
    if not categories:
        return set()
    newest = dict(MarketAnnotationJob.objects.filter(category__in=categories)
                  .values_list("category").annotate(newest=Max("created_at")))
    finished = MarketImageCacheJob.objects.filter(status="completed", completed_at__isnull=False).exclude(batch_id="")
    if all(category in newest for category in categories):
        # Every category already has a job: older cache jobs cannot matter to any of them.
        finished = finished.filter(completed_at__gt=min(newest.values()))
    rows = list(finished.order_by("-completed_at").values_list("batch_id", "completed_at")[:AUTO_TRIGGER_BATCH_WINDOW])
    if not rows:
        return set()
    scopes = dict(MarketImportBatch.objects.filter(id__in=[batch_id for batch_id, _ in rows]).values_list("id", "scope_json"))
    touched: set[str] = set()
    for batch_id, completed_at in rows:
        scope = scopes.get(batch_id)
        ranges = scope.get("ranges") if isinstance(scope, dict) else None
        if not isinstance(ranges, list):
            continue
        for item in ranges:
            category = item.get("category") if isinstance(item, dict) else None
            if category in categories and (category not in newest or completed_at > newest[category]):
                touched.add(category)
    return touched


def _auto_annotation_plan(now) -> dict[str, object]:
    """Read-only decision of what automatic recognition would do now (bounded, one creation at most).

    The number of queries is fixed (rules, unfinished jobs with their runs, newest job per
    category, finished cache jobs, their batches) whatever the number of rules or jobs.
    """
    plan: dict[str, object] = {"rules": 0, "resume": [], "create": []}
    rules = list(MarketMasterMappingRule.objects.filter(
        kind=AUTO_ANNOTATION_RULE_KIND, status="published",
    ).order_by("category")[:200])
    plan["rules"] = len(rules)
    rules = [rule for rule in rules if rule.category and rule.target_value and rule.created_by]
    if not rules:
        return plan
    categories = {rule.category for rule in rules}
    # The stored status is refreshed lazily, so "unfinished" is judged by the items: a job is
    # active when it still has an item that can run. EXISTS stops at the first such item.
    runnable = MarketAnnotationItem.objects.filter(job_id=OuterRef("id")).filter(
        _retryable_items() | Q(status__in=["claimed", "inferencing"]),
    )
    active_jobs: dict[str, list[MarketAnnotationJob]] = {}
    for job in MarketAnnotationJob.objects.filter(
        category__in=categories, executor="cloud", status__in=ACTIVE_JOB_STATUSES,
    ).filter(Exists(runnable)).order_by("created_at")[:500]:
        active_jobs.setdefault(job.category, []).append(job)
    runs = {run.job_id: run for run in MarketAnnotationCloudRun.objects.filter(
        job_id__in=[job.id for jobs in active_jobs.values() for job in jobs],
    )} if active_jobs else {}
    idle = {rule.category for rule in rules if rule.category not in active_jobs}
    touched = _auto_trigger_categories(idle)
    for rule in rules:
        jobs = active_jobs.get(rule.category)
        if jobs:
            for job in jobs:
                if job.model_id != rule.target_value or len(plan["resume"]) >= AUTO_RESUME_MAX_PER_CALL:
                    continue
                run = runs.get(job.id)
                raw = run.retry_state_json if run is not None and isinstance(run.retry_state_json, dict) else {}
                # A failure reason is required: a freshly created job and a human pause both have none.
                if (run is None or run.state != "paused" or not run.last_failure_code
                        or run.last_failure_code in PERMANENT_PAUSE_CODES or raw.get("manualPause") is True
                        or run.updated_at > now - AUTO_RESUME_COOLDOWN):
                    continue
                plan["resume"].append((rule, job.id))
        elif not plan["create"] and rule.category in touched:
            plan["create"].append(rule)
    return plan


def _auto_annotation_due(params: dict[str, object]) -> dict[str, object]:
    if params:
        raise _error("自动识别检查不接受参数")
    plan = _auto_annotation_plan(timezone.now())
    return {"due": bool(plan["resume"] or plan["create"]), "rules": plan["rules"],
            "resumeCount": len(plan["resume"]), "createCount": len(plan["create"])}


@transaction.atomic
def _ensure_auto_annotation(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Resume recoverable paused jobs and start at most one new job for enabled auto-recognition rules."""
    if principal.email.lower() != INTERNAL_ANNOTATION_RUNNER_EMAIL:
        raise _error("仅后台调度器可以执行自动识别", code="access_denied", status=403)
    if set(payload) != {"action"}:
        raise _error("自动识别命令不接受参数")
    plan = _auto_annotation_plan(timezone.now())
    summary: dict[str, object] = {"rules": plan["rules"], "resumed": [], "created": [], "errors": []}
    for rule, job_id in plan["resume"]:
        try:
            with transaction.atomic():
                if _set_cloud_run({"jobId": job_id, "state": "running"}, principal)["state"] == "running":
                    summary["resumed"].append(job_id)
        except (MarketApiError, IntegrityError) as error:
            summary["errors"].append({"category": rule.category, "code": getattr(error, "code", "integrity_error")})
    for rule in plan["create"]:
        try:
            with transaction.atomic():
                started = _start_category_recognition(
                    {"category": rule.category, "modelId": rule.target_value}, principal, owner_email=rule.created_by,
                )
            if not started["totalCount"]:
                # Nothing to recognize. The job row stays as the "already checked" marker for this
                # category (so the scan is not repeated every minute) but is archived from the list.
                MarketAnnotationJob.objects.filter(id=started["jobId"], total_count=0).update(status="deleted")
            summary["created"].append({"category": rule.category, "jobId": started["jobId"],
                                       "totalCount": started["totalCount"], "started": started["started"]})
        except (MarketApiError, IntegrityError) as error:
            summary["errors"].append({"category": rule.category, "code": getattr(error, "code", "integrity_error")})
    if summary["resumed"] or summary["created"] or summary["errors"]:
        _audit(principal, "ensure_market_auto_annotation", "market_auto_annotation", "*", {}, summary)
    return summary


@transaction.atomic
def _dispatch_lease(payload: dict[str, object], *, release: bool) -> dict[str, object]:
    job_id = _text(payload.get("jobId"), "jobId", 128, required=True)
    job = _locked_job(job_id)
    if job is None or job.executor != "cloud":
        raise _error("云端标注任务不存在", code="not_found", status=404)
    run = MarketAnnotationCloudRun.objects.select_for_update().filter(job_id=job_id).first()
    now = timezone.now()
    if release:
        token = _text(payload.get("coordinatorToken"), "coordinatorToken", 128, required=True)
        if run and run.lease_token_hash == _digest(token):
            run.lease_token_hash = ""
            run.lease_expires_at = None
            run.save(update_fields=["lease_token_hash", "lease_expires_at", "updated_at"])
            return {"released": True}
        return {"released": False}
    if run is None or run.state != "running" or job.status not in {"queued", "running", "failed"}:
        return {"coordinatorToken": None, "waiting": False}
    if _expire_cloud_claims(job, run, now)[1]:
        return {"coordinatorToken": None, "waiting": False, "paused": True}
    if run.lease_token_hash and run.lease_expires_at and run.lease_expires_at > now:
        return {"coordinatorToken": None, "waiting": True}
    if (run.next_run_at and run.next_run_at > now) or _model_cooldowns([job.model_id]).get(job.model_id, 0) > int(now.timestamp() * 1000):
        return {"coordinatorToken": None, "waiting": True}
    if not MarketAnnotationItem.objects.filter(job_id=job_id).filter(
        _retryable_items() | (Q(status__in=["claimed", "inferencing"]) & (Q(lease_expires_at__lte=now) | Q(lease_expires_at__isnull=True))),
    ).exists():
        _refresh_job(job_id)
        return {"coordinatorToken": None, "waiting": False}
    token = secrets.token_hex(32)
    run.lease_token_hash = _digest(token)
    run.lease_expires_at = now + timedelta(seconds=DISPATCH_LEASE_SECONDS)
    run.last_started_at = now
    run.last_heartbeat_at = now
    run.save(update_fields=["lease_token_hash", "lease_expires_at", "last_started_at", "last_heartbeat_at", "updated_at"])
    return {"coordinatorToken": token, "leaseExpiresAt": iso(run.lease_expires_at)}


@transaction.atomic
def _claim_job_item(
    payload: dict[str, object],
    principal: Principal,
    *,
    agent_id: str = "",
) -> dict[str, object]:
    received_at = timezone.now()
    started = time.perf_counter()
    lock_wait_ms = 0.0
    selection_ms = 0.0
    runtime = deployed_runtime()
    if runtime is not None and read_gate(runtime):
        return {"task": None, "waiting": False, "stopped": True}
    executor = _text(payload.get("executor", "cloud"), "executor", 16, required=True)
    job_id = _text(payload.get("jobId", ""), "jobId", 128)
    if executor not in {"cloud", "local"}:
        raise _error("执行器必须是 cloud 或 local")
    now = timezone.now()
    coordinator_token = _text(payload.get("coordinatorToken", ""), "coordinatorToken", 128)
    jobs = MarketAnnotationJob.objects.filter(
        executor=executor,
        status__in=["queued", "running", "failed"],
    )
    if job_id:
        jobs = jobs.filter(id=job_id)
    if executor == "cloud":
        jobs = jobs.filter(
            id__in=MarketAnnotationCloudRun.objects.filter(
                state="running",
            ).filter(Q(next_run_at__isnull=True) | Q(next_run_at__lte=now)).values("job_id")
        )
    last_started = MarketAnnotationCloudRun.objects.filter(job_id=OuterRef("id")).values("last_started_at")[:1]
    candidates = list(jobs.annotate(dispatch_started=Subquery(last_started)).order_by(
        F("dispatch_started").asc(nulls_first=True), "created_at", "id",
    ).values_list("id", flat=True)[:MAX_DISPATCH_JOBS])
    item = None
    waiting = False
    for candidate in candidates:
        # Explicit dispatch lanes wait for the very short claim transaction; a busy
        # lock is not an occupied inference slot. Generic polling skips busy plans.
        lock_started = time.perf_counter()
        job = _locked_job(candidate, wait=bool(job_id))
        lock_wait_ms += (time.perf_counter() - lock_started) * 1000
        if job is None:
            waiting = True
            continue
        # Lock waits must never spend a lease that is about to be issued.
        now = timezone.now()
        if job.status not in {"queued", "running", "failed"}:
            continue
        configured = _configured_concurrency(job)
        effective = configured
        run = None
        active_agents = list(MarketAnnotationItem.objects.filter(
            job_id=job.id, status__in=["claimed", "inferencing"], lease_expires_at__gt=now,
        ).values_list("lease_agent_id", flat=True)[:configured])
        lane = 0
        if executor == "cloud":
            run = MarketAnnotationCloudRun.objects.select_for_update().filter(job_id=job.id, state="running").first()
            if run is None:
                continue
            if _expire_cloud_claims(job, run, now)[1]:
                continue
            coordinator_active = bool(run.lease_token_hash and run.lease_expires_at and run.lease_expires_at > now)
            if coordinator_token:
                if not coordinator_active or run.lease_token_hash != _digest(coordinator_token):
                    waiting = True
                    continue
            elif coordinator_active:
                waiting = True
                continue
            if (run.next_run_at and run.next_run_at > now) or _model_cooldowns([job.model_id]).get(job.model_id, 0) > int(now.timestamp() * 1000):
                waiting = True
                continue
            channels = _available_channels(run, configured, active_agents, now)
            effective = retry_snapshot(run.retry_state_json, configured)["currentConcurrency"]
            if not channels:
                waiting = True
                continue
            lane = channels[0]
        elif len(active_agents) >= configured:
            waiting = True
            continue
        if executor == "local":
            MarketAnnotationItem.objects.filter(
                job_id=job.id, status__in=["claimed", "inferencing"], lease_expires_at__lte=now,
            ).update(status="failed", lease_token_hash="", lease_agent_id="", lease_expires_at=None,
                     error_message="标注执行租约已过期", version=F("version") + 1, updated_at=now)
        prompt = MarketAnnotationPromptVersion.objects.filter(id=job.prompt_version_id).first()
        if not prompt:
            raise _error("任务绑定的 Prompt 不存在", code="version_conflict", status=409)
        selection_started = time.perf_counter()
        item = _claim_candidates(job.id, prompt, now, capacity=configured).select_for_update().first()
        selection_ms += (time.perf_counter() - selection_started) * 1000
        if item is not None:
            break
        _refresh_job(job.id)
    if item is None:
        return {"task": None, "waiting": waiting}
    prompt = MarketAnnotationPromptVersion.objects.filter(id=job.prompt_version_id).first()
    if not prompt:
        raise _error("任务绑定的 Prompt 不存在", code="version_conflict", status=409)
    token = secrets.token_hex(32)
    fixed_segment = _fixed_segment(item, prompt)
    now = timezone.now()
    if executor == "cloud" and coordinator_token and (
        run.lease_expires_at is None or run.lease_expires_at <= now
    ):
        return {"task": None, "waiting": True}
    if runtime is not None and read_gate(runtime):
        return {"task": None, "waiting": False, "stopped": True}
    siblings = _recognition_items(MarketAnnotationItem.objects.filter(**_inference_identity(item)).filter(_retryable_items()))
    _record_recognition_modes(siblings, prompt, principal)
    item.status = "claimed"
    item.lease_token_hash = _digest(token)
    item.lease_agent_id = f"cloud:{lane}" if executor == "cloud" else agent_id or principal.email.lower()
    item.lease_expires_at = now + timedelta(minutes=LEASE_MINUTES)
    if executor == "cloud":
        try:
            annotation_activity.hold(item.lease_token_hash, item.lease_expires_at)
        except AdmissionClosed:
            return {"task": None, "waiting": False, "stopped": True}
    item.attempt_count += 1
    item.error_message = ""
    item.version += 1
    item.save()
    # Keep the retry budget on the inference identity, including its other months.
    MarketAnnotationItem.objects.filter(**_inference_identity(item)).filter(
        status__in=["queued", "failed"],
        attempt_count__lt=3,
    ).exclude(id=item.id).update(
        attempt_count=item.attempt_count, version=F("version") + 1, updated_at=now)
    job.status = "running"
    job.started_at = job.started_at or now
    job.save()
    if executor == "cloud":
        run.last_started_at = now
        run.last_heartbeat_at = now
        run.retry_state_json = _run_retry_snapshot(run, configured)
        run.save(update_fields=["last_started_at", "last_heartbeat_at", "retry_state_json", "updated_at"])
    cache = MarketImageCache.objects.filter(source_url=item.source_image_url, status="ready", content_sha256=item.image_content_sha256).first()
    _audit(principal, "market_annotation_task_claimed", "market_annotation_dispatch", job.id, {},
           {"itemId": item.id, "attemptId": item.lease_token_hash, "attemptCount": item.attempt_count,
            "recognitionMode": "price_only" if fixed_segment else "full", "receivedAt": iso(received_at),
            "recordedAt": iso(timezone.now()), "lockWaitMs": round(lock_wait_ms, 3),
            "candidateSelectionMs": round(selection_ms, 3), "admissionElapsedMs": round((time.perf_counter()-started)*1000, 3)})
    previous = previous_image_result(item, prompt, fixed_segment) if executor == "cloud" else None
    issued_at = timezone.now()
    if (item.lease_expires_at < issued_at + timedelta(seconds=MIN_CLAIM_BUDGET_SECONDS)
        or (executor == "cloud" and coordinator_token and run.lease_expires_at <= issued_at)):
        # Roll back the entire claim (including attempt/mode/audit writes), and
        # release its host barrier. A stalled DB write must not emit stale work.
        if executor == "cloud":
            annotation_activity.release(item.lease_token_hash)
        raise _error("领取处理预算已过期，请重新派发", code="version_conflict", status=409)
    return {
        "workerConcurrency": effective,
        "task": {
            "itemId": item.id,
            "candidateId": item.id,
            "jobId": item.job_id,
            "ownerEmail": job.created_by,
            "category": item.category,
            "skuCode": item.sku_code,
            "rankingDimension": item.ranking_dimension,
            "month": item.month,
            "imageContentSha256": item.image_content_sha256,
            "productName": item.product_name,
            "brand": item.brand,
            "sourceImageUrl": item.source_image_url,
            "imageCache": {"objectKey": cache.object_key, "contentSha256": cache.content_sha256,
                           "mimeType": cache.mime_type, "sizeBytes": cache.size_bytes} if cache else None,
            "previousImage": {"itemId": previous[0].id, "sourceImageUrl": previous[1].source_url,
                              "imageCache": {"objectKey": previous[1].object_key, "contentSha256": previous[1].content_sha256,
                                             "mimeType": previous[1].mime_type, "sizeBytes": previous[1].size_bytes}} if previous else None,
            "imageCandidates": (
                [{"source": "imgzone", "url": item.source_image_url}]
                if item.source_image_url
                else []
            ),
            "promptVersionId": prompt.id,
            "promptBody": prompt.prompt_body,
            "segments": [fixed_segment] if fixed_segment else prompt.segments_json,
            "recognitionMode": "price_only" if fixed_segment else "full",
            "fixedSegment": fixed_segment or None,
            "modelId": job.model_id,
            "localModelName": job.local_model_name,
            "leaseToken": token,
            "leaseExpiresAt": iso(item.lease_expires_at),
        }
    }


@transaction.atomic
def _complete_job_item(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    received_at = timezone.now()
    item_id = _text(payload.get("itemId"), "itemId", 128, required=True)
    token = _text(payload.get("leaseToken"), "leaseToken", 128, required=True)
    item_job = MarketAnnotationItem.objects.filter(id=item_id).values_list("job_id", flat=True).first()
    if not item_job:
        raise _error("标注候选不存在", code="not_found", status=404)
    error_message = _text(payload.get("error", ""), "error", 800)
    # Success changes only this job's slot/result state. It need not queue behind
    # other jobs' admissions on the same model; failures keep the model lock for
    # atomic provider cooldown propagation. All paths retain job/item fencing.
    lock_started = time.perf_counter()
    job = _locked_job(item_job, model_lock=bool(error_message))
    lock_wait_ms = round((time.perf_counter()-lock_started)*1000, 3)
    item = _recognition_items(MarketAnnotationItem.objects.select_for_update()).get(id=item_id)
    if item.status in {"review_pending", "approved", "committed"}:
        return {"ok": True, "duplicate": True, "itemId": item.id}
    if item.status != "claimed" or item.lease_token_hash != _digest(token) or item.lease_expires_at is None or item.lease_expires_at <= timezone.now():
        raise _error("标注执行租约已失效", code="version_conflict", status=409)
    # Register only for this validated lease. A duplicate item with another
    # active item's token must not release that other item's maintenance barrier.
    transaction.on_commit(lambda: annotation_activity.release(_digest(token)))
    if error_message:
        failure_code = _text(payload.get("failureCode", "annotation_failed"), "failureCode", 64)
        if failure_code not in FAILURE_MESSAGES:
            failure_code = "annotation_failed"
        retry_after = int(_integer(payload.get("retryAfterMs"), "retryAfterMs", fallback=0, maximum=300_000))
        lane = int(item.lease_agent_id.split(":", 1)[1]) if item.lease_agent_id.startswith("cloud:") and item.lease_agent_id.split(":", 1)[1].isdigit() else 0
        attempt_count = item.attempt_count
        item.status = "queued" if failure_code in {"authorization_revoked", "model_configuration"} else "failed"
        if item.status == "queued":
            item.attempt_count = max(0, item.attempt_count - 1)
        elif failure_code == "inference_result_unknown":
            item.attempt_count = max(3, item.attempt_count)
        item.error_message = _failure_reason(error_message, failure_code)
        timing = _save_inference_timing(item, payload.get("timing", {}))
        failure_kind = payload.get("failureKind")
        failure_kind = failure_kind if failure_kind in {"permanent", "transient", "rate_limit", "unknown"} else "unknown"
        _audit(principal, "market_annotation_model_failed", "market_annotation_execution_failure", job.id, {},
               {"itemId": item.id, "attemptId": _digest(token), "attemptCount": attempt_count, "failureCode": failure_code,
                "failureKind": failure_kind, "error": item.error_message, "timing": timing,
                "receivedAt": iso(received_at), "resultRecordedAt": iso(timezone.now()), "lockWaitMs": lock_wait_ms})
        item.lease_token_hash = ""
        item.lease_agent_id = ""
        item.lease_expires_at = None
        item.version += 1
        item.save()
        MarketAnnotationItem.objects.filter(**_inference_identity(item)).filter(
            Q(status="queued") | Q(status="failed", attempt_count__lt=3),
        ).exclude(id=item.id).update(status=item.status, attempt_count=item.attempt_count,
                                   error_message=item.error_message, version=F("version") + 1, updated_at=timezone.now())
        if job.executor == "cloud":
            run = MarketAnnotationCloudRun.objects.select_for_update().get(job_id=job.id)
            if failure_code == "model_configuration":
                # The model lock fences admissions across plans for this exact
                # saved model. Pause new dispatch only: already-issued leases
                # may settle, and no other plan's attempt budget is changed.
                same_model = MarketAnnotationJob.objects.filter(executor="cloud", model_id=job.model_id).values("id")
                paused = MarketAnnotationCloudRun.objects.filter(job_id__in=same_model, state="running").exclude(
                    job_id=job.id,
                ).update(state="paused", next_run_at=None, lease_token_hash="", lease_expires_at=None,
                         retry_state_json=_next_control_version_expression(),
                         last_failure_code=failure_code, last_failure_message=item.error_message,
                         last_heartbeat_at=timezone.now(), updated_at=timezone.now())
                _audit(principal, "market_annotation_model_dispatch_paused", "market_annotation_model_pause", job.model_id, {},
                       {"sourceJobId": job.id, "failureCode": failure_code, "otherPlansPaused": paused})
            if run.state == "paused" and run.last_failure_code == "inference_result_unknown":
                # Other leases may still finish after an unknown result pauses the run.
                # Their item outcome cannot erase the outstanding quarantine reason.
                _refresh_job(item.job_id)
                return {"ok": True, "failed": True, "failureCode": failure_code}
            now = timezone.now()
            retry = _run_retry_snapshot(run, _configured_concurrency(job))
            pause = record_failure(retry, failure_code, lane, int(now.timestamp() * 1000), retry_after)
            run.retry_state_json = retry
            if pause or failure_code != "inference_result_unknown":
                # A tolerated unknown result stays on the item; it is not a run-level reason.
                run.last_failure_code = failure_code
                run.last_failure_message = item.error_message
            run.last_heartbeat_at = now
            if pause:
                _advance_control_version(run)
                run.state = "paused"
                run.next_run_at = None
                run.lease_token_hash = ""
                run.lease_expires_at = None
            elif failure_code == "provider_rate_limit":
                run.next_run_at = now + timedelta(milliseconds=max(0, retry["globalRateLimitUntil"] - int(now.timestamp() * 1000)))
            run.save()
        _refresh_job(item.job_id)
        return {"ok": True, "failed": True, "failureCode": failure_code}
    result = payload.get("result")
    reused_item_id = _text(payload.get("reusedItemId", ""), "reusedItemId", 128)
    if reused_item_id:
        # The values always come from this database, never from the Worker.
        reuse_prompt = MarketAnnotationPromptVersion.objects.get(id=job.prompt_version_id)
        reuse_fixed = _fixed_segment(item, reuse_prompt)
        previous = previous_image_result(item, reuse_prompt, reuse_fixed, source_id=reused_item_id)
        if result is not None or previous is None:
            raise _error("可沿用的上一张主图结果已变化", code="version_conflict", status=409)
        source = previous[2]
        result = {"segment": reuse_fixed or source.ai_segment, "imagePriceCents": source.ai_image_price_cents,
                  "priceType": source.ai_price_type, "priceLowCents": source.ai_price_low_cents,
                  "priceHighCents": source.ai_price_high_cents, "confidenceBps": source.ai_confidence_bps,
                  "reason": (source.ai_reason if source.ai_reason.startswith(SIMILAR_IMAGE_REASON) else SIMILAR_IMAGE_REASON + source.ai_reason)[:1_000],
                  "rawDigest": source.ai_raw_digest, "resolvedImageUrl": item.source_image_url,
                  "imageSource": source.image_source, "timing": payload.get("timing", {})}
        if not reuse_fixed:
            item.reviewed_by = MODEL_REUSE_SIMILAR
    if not isinstance(result, dict):
        raise _error("标注结果必须是对象")
    if "price_type" in result or "image_price_yuan" in result:
        def cents(value: object, label: str) -> int | None:
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise _error(f"{label} 无效")
            try:
                amount = Decimal(str(value))
            except InvalidOperation as error:
                raise _error(f"{label} 无效") from error
            if not amount.is_finite() or amount < 0 or amount > 1_000_000:
                raise _error(f"{label} 无效")
            return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

        confidence_value = result.get("confidence")
        if isinstance(confidence_value, bool) or not isinstance(confidence_value, (int, float, str)):
            raise _error("confidence 无效")
        try:
            confidence_decimal = Decimal(str(confidence_value))
        except InvalidOperation as error:
            raise _error("confidence 无效") from error
        if not confidence_decimal.is_finite() or confidence_decimal < 0 or confidence_decimal > 1:
            raise _error("confidence 无效")
        result = {
            "segment": result.get("segment"),
            "imagePriceCents": cents(result.get("image_price_yuan"), "image_price_yuan"),
            "priceType": result.get("price_type", "无法判断"),
            "priceLowCents": cents(result.get("price_low_yuan"), "price_low_yuan"),
            "priceHighCents": cents(result.get("price_high_yuan"), "price_high_yuan"),
            "confidenceBps": int((confidence_decimal * 10_000).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            "reason": result.get("reason", ""),
            "rawDigest": _digest(canonical_json(result)),
            "resolvedImageUrl": payload.get("resolvedImageUrl", ""),
            "imageSource": payload.get("imageSource", "none"),
            "timing": payload.get("timing", {}),
        }
    prompt = MarketAnnotationPromptVersion.objects.get(id=job.prompt_version_id)
    segment = _text(result.get("segment"), "segment", 200, required=True)
    if segment not in prompt.segments_json:
        raise _error("标注结果细分品类不在 Prompt 枚举中")
    fixed_segment = _fixed_segment(item, prompt)
    if fixed_segment and segment != fixed_segment:
        raise _error("价格专用识别不得修改已有分类")
    price = _integer(result.get("imagePriceCents"), "imagePriceCents", nullable=True)
    price_type = _text(result.get("priceType", ""), "priceType", 32)
    if price_type not in VALID_PRICE_TYPES:
        raise _error("标注价格类型无效")
    low = _integer(result.get("priceLowCents"), "priceLowCents", nullable=True)
    high = _integer(result.get("priceHighCents"), "priceHighCents", nullable=True)
    if price_type == "无法判断":
        price = None if price == 0 else price
        low = None if low == 0 else low
        high = None if high == 0 else high
    confidence = _integer(result.get("confidenceBps"), "confidenceBps", nullable=True, maximum=10_000)
    reason = _text(result.get("reason", ""), "reason", 1_000)
    if price_type == "明确无标价" and (price is not None or low is not None or high is not None or not no_price_is_proven(reason, confidence)):
        raise _error("明确无标价的价格必须为空，并写明“没有售价”或有至少90%置信度")
    raw_digest = _text(result.get("rawDigest", ""), "rawDigest", 64)
    if raw_digest and (len(raw_digest) != 64 or any(char not in "0123456789abcdef" for char in raw_digest)):
        raise _error("模型原始响应摘要无效")
    item.status = "review_pending"
    item.ai_segment = segment
    item.ai_image_price_cents = price
    item.ai_price_type = price_type
    item.ai_price_low_cents = low
    item.ai_price_high_cents = high
    item.ai_confidence_bps = confidence
    item.ai_reason = reason
    item.ai_raw_digest = raw_digest
    timing = _save_inference_timing(item, result.get("timing", {}))
    item.resolved_image_url = _text(result.get("resolvedImageUrl", ""), "resolvedImageUrl", 2_048)
    item.image_source = _text(result.get("imageSource", "none"), "imageSource", 32)
    item.reviewed_segment = segment
    item.reviewed_image_price_cents = price
    item.reviewed_price_type = price_type
    item.reviewed_price_low_cents = low
    item.reviewed_price_high_cents = high
    item.lease_token_hash = ""
    item.lease_agent_id = ""
    item.lease_expires_at = None
    item.version += 1
    item.save()
    followers = _recognition_items(MarketAnnotationItem.objects.filter(**_inference_identity(item))).filter(
        Q(status="queued") | Q(status="failed", attempt_count__lt=3),
    ).exclude(id=item.id)
    if fixed_segment:
        # A price-only result was constrained to its own fixed classification;
        # siblings that still need a full classification keep waiting for theirs.
        followers = followers.exclude(fixed_segment="")
    follower_ids = list(followers.values_list("id", flat=True))
    copied = {field: getattr(item, field) for field in (
        "ai_segment", "ai_image_price_cents", "ai_price_type", "ai_price_low_cents", "ai_price_high_cents",
        "ai_confidence_bps", "ai_reason", "ai_raw_digest", "reviewed_segment", "reviewed_image_price_cents",
        "reviewed_price_type", "reviewed_price_low_cents", "reviewed_price_high_cents", "resolved_image_url", "image_source",
    )}
    # A full recognition may satisfy a price-only sibling's price, never its classification.
    for field in ("ai_segment", "reviewed_segment"):
        copied[field] = Case(When(~Q(fixed_segment=""), then=F("fixed_segment")), default=Value(segment), output_field=CharField())
    reused = followers.update(**copied, status="review_pending", error_message="", selected=False,
                             version=F("version") + 1, updated_at=timezone.now())
    _audit(principal, "market_annotation_model_completed", "market_annotation_execution", job.id, {},
           {"itemId": item.id, "attemptId": _digest(token), "attemptCount": item.attempt_count, "recognitionMode": "price_only" if fixed_segment else "full",
            "reusedCount": reused, "previousImageItemId": reused_item_id, "timing": timing, "receivedAt": iso(received_at),
            "resultRecordedAt": iso(timezone.now()), "lockWaitMs": lock_wait_ms})
    # All months publish together. Rollback leaves the original lease valid for replaying
    # the same completion payload; the caller must never re-run the model to retry this write.
    affected_all = MarketAnnotationItem.objects.filter(id__in=[item.id, *follower_ids])
    cache_hash = MarketImageCache.objects.filter(source_url=OuterRef("image_url"), status="ready").exclude(
        content_sha256="",
    ).values("content_sha256")[:1]
    # One image may be shown by several market identities; publish each of them.
    for scope, sku_code, dimension in list(affected_all.values_list("scope", "sku_code", "ranking_dimension").distinct()):
        affected = affected_all.filter(scope=scope, sku_code=sku_code, ranking_dimension=dimension)
        matching_result = affected.filter(month=OuterRef("month")).values("id")[:1]
        ranking = MarketRankingEntry.objects.filter(
            category=item.category, scope=scope, sku_code=sku_code, ranking_dimension=dimension,
        ).annotate(snapshot_month=Substr("period_end", 1, 7)).filter(snapshot_month=OuterRef("month"))
        snapshot_updates = {"ai_image_price_cents": price, "ai_price_type": price_type,
                            "ai_confidence_bps": confidence, "ai_reason": reason, "confirmation_status": "ai_pending",
                            "source_job_item_id": Subquery(matching_result), "prompt_version_id": prompt.id,
                            "updated_at": timezone.now()}
        if low is not None:
            snapshot_updates["price_low_cents"] = low
        if high is not None:
            snapshot_updates["price_high_cents"] = high
        MarketPriceSnapshot.objects.filter(
            category=item.category, scope=scope, sku_code=sku_code, ranking_dimension=dimension,
            month__in=affected.values("month"), confirmed_market_price_cents__isnull=True,
        ).annotate(current_hash=Coalesce(Subquery(cache_hash), F("image_content_sha256"))).filter(
            Exists(ranking), current_hash=item.image_content_sha256,
        ).update(**snapshot_updates)
    if job.executor == "cloud":
        run = MarketAnnotationCloudRun.objects.select_for_update().get(job_id=job.id)
        retry = _run_retry_snapshot(run, _configured_concurrency(job))
        record_success(retry)
        run.retry_state_json = retry
        run.last_heartbeat_at = timezone.now()
        run.save(update_fields=["retry_state_json", "last_heartbeat_at", "updated_at"])
    _refresh_job(item.job_id)
    return {"ok": True, "itemId": item.id, "reusedCount": reused}


def _update_review(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    job_id = _text(payload.get("jobId"), "jobId", 128, required=True)
    updates = payload.get("updates")
    if not isinstance(updates, list) or not updates or len(updates) > 500:
        raise _error("updates 必须是有界对象数组")
    changed = 0
    with transaction.atomic():
        job = MarketAnnotationJob.objects.select_for_update().get(id=job_id)
        if job.status in {"deleted", "cancelled", "committed"}:
            raise _error("标注任务已结束或归档", code="version_conflict", status=409)
        prompt = MarketAnnotationPromptVersion.objects.get(id=job.prompt_version_id)
        for value in updates:
            if not isinstance(value, dict):
                raise _error("updates 必须是对象数组")
            item = MarketAnnotationItem.objects.select_for_update().filter(
                id=_text(value.get("id"), "id", 128, required=True), job_id=job_id
            ).first()
            if not item or item.status not in {"review_pending", "approved", "rejected"}:
                raise _error("标注候选状态已变化", code="version_conflict", status=409)
            expected_version = _integer(value.get("version"), "version", minimum=0)
            if item.version != expected_version:
                raise _error("标注候选版本已变化", code="version_conflict", status=409)
            if value.get("selected") is True and _current_snapshot(item, lock=True) is None:
                raise _error("此候选的图片或对应月份数据已变化，不能勾选入库；请刷新复核列表", code="version_conflict", status=409)
            segment = _text(value.get("segment"), "segment", 200, required=True)
            if segment not in prompt.segments_json or segment not in _taxonomy(item.category):
                raise _error("标注细分品类不在 Prompt 枚举中")
            price_type = _text(value.get("priceType", item.reviewed_price_type or item.ai_price_type), "priceType", 32)
            if price_type not in VALID_PRICE_TYPES:
                raise _error("标注价格类型无效")
            item.reviewed_segment = segment
            item.reviewed_image_price_cents = _integer(value.get("imagePriceCents"), "imagePriceCents", nullable=True, minimum=0)
            if price_type == "明确无标价" and item.reviewed_image_price_cents is not None:
                raise _error("“明确无标价”不能同时填写价格，请修改价格类型或清空价格")
            item.reviewed_price_type = price_type
            item.reviewed_price_low_cents = _integer(value.get("priceLowCents", item.reviewed_price_low_cents), "priceLowCents", nullable=True)
            item.reviewed_price_high_cents = _integer(value.get("priceHighCents", item.reviewed_price_high_cents), "priceHighCents", nullable=True)
            item.selected = value.get("selected") is True
            item.status = "approved" if item.selected else "review_pending"
            item.reviewed_by = principal.email.lower()
            item.reviewed_at = timezone.now()
            item.version += 1
            item.save()
            record_human_reviews([item], principal, prompt.id)
            changed += 1
        _refresh_job(job_id)
    return {"ok": True, "changed": changed}


@transaction.atomic
def _select_filtered(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    selected = payload.get("selected") is True
    scope_query = _review_scope(payload)
    # Queue completion also locks a job before its items; keep this order.
    list(MarketAnnotationJob.objects.select_for_update().filter(
        id__in=_filter_review_items(scope_query, payload).filter(
            status__in=["review_pending", "approved"]
        ).values("job_id")
    ).order_by("id").values_list("id", flat=True))
    eligibility, _contexts = _review_eligibility(scope_query, require_snapshot=selected)
    query = _filter_review_items(scope_query, payload).filter(eligibility)
    total = query.count()
    if selected and total > MAX_FILTERED_SELECTION:
        raise _error(f"当前筛选结果超过 {MAX_FILTERED_SELECTION} 条")
    query = query.exclude(selected=selected)
    affected_jobs = list(query.values_list("job_id", flat=True).distinct())
    changed_ids = list(query.values_list("id", flat=True)) if selected else []
    changed = query.update(selected=selected, status="approved" if selected else "review_pending", reviewed_by=principal.email.lower(), reviewed_at=timezone.now(), version=F("version") + 1, updated_at=timezone.now())
    if selected:
        record_selected_reviews(changed_ids, principal)
    for job_id in affected_jobs:
        _refresh_job(job_id)
    return {"ok": True, "changed": changed, "selected": selected}


@transaction.atomic
def _commit(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    job_id = _text(payload.get("jobId", ""), "jobId", 128)
    aggregate = payload.get("aggregateJobs") is True
    candidate_ids = _texts(payload.get("candidateIds"), "candidateIds", 5_000)
    idempotency_key = _text(payload.get("idempotencyKey"), "idempotencyKey", 128, required=True)
    request_digest = _digest(canonical_json({"jobId": job_id, "aggregate": aggregate, "candidateIds": sorted(candidate_ids), "categories": payload.get("categories", [])}))
    existing = MarketAnnotationCommitReceipt.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        if existing.request_digest != request_digest:
            raise _error("入库幂等键已绑定其他候选集合", code="version_conflict", status=409)
        return {"ok": True, "committed": 0, "duplicate": True, "duplicates": int(existing.after_json.get("committed", 0)), "batchId": existing.batch_id, "hasMore": existing.after_json.get("hasMore") is True, "skippedStaleCount": int(existing.after_json.get("skippedStaleCount", 0))}
    scope_query = _review_scope(payload)
    eligibility, _contexts = _review_eligibility(scope_query, require_snapshot=False)
    selected_query = scope_query.filter(eligibility, status="approved", selected=True)
    if candidate_ids:
        selected_query = selected_query.filter(id__in=candidate_ids)
    query = selected_query.filter(Exists(_matching_snapshot()))
    batch_ids = list(query.order_by("job_id", "id").values_list("id", flat=True)[:500])
    lock_jobs = list(query.filter(id__in=batch_ids).values_list("job_id", flat=True).distinct())
    if not lock_jobs:
        # Even an all-stale no-op gets one stable job lock, so simultaneous
        # retries cannot race to create the same business receipt.
        lock_jobs = list(selected_query.order_by("job_id", "id").values_list("job_id", flat=True)[:1])
    list(MarketAnnotationJob.objects.select_for_update().filter(
        id__in=lock_jobs
    ).order_by("id").values_list("id", flat=True))
    # Another request for the same batch may have completed while this request
    # waited for its job locks. Return that receipt instead of reapplying it.
    existing = MarketAnnotationCommitReceipt.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        if existing.request_digest != request_digest:
            raise _error("入库幂等键已绑定其他候选集合", code="version_conflict", status=409)
        return {"ok": True, "committed": 0, "duplicate": True, "duplicates": int(existing.after_json.get("committed", 0)), "batchId": existing.batch_id, "hasMore": existing.after_json.get("hasMore") is True, "skippedStaleCount": int(existing.after_json.get("skippedStaleCount", 0))}
    selected_query = selected_query.exclude(job_id__in=MarketAnnotationJob.objects.filter(
        status__in=["deleted", "cancelled", "committed"]
    ).values("id"))
    query = selected_query.filter(Exists(_matching_snapshot()))
    batch_id = f"market-annotation-commit-{uuid.uuid4()}"
    committed = 0
    with transaction.atomic():
        items = list(query.filter(id__in=batch_ids).select_for_update().order_by("job_id", "id"))
        for item in items:
            snapshot = _current_snapshot(item, lock=True)
            if snapshot is None:
                # Imports/cache completion may change the image after selection.
                # Preserve this candidate and continue the remaining valid items.
                continue
            prompt = MarketAnnotationPromptVersion.objects.get(id=MarketAnnotationJob.objects.get(id=item.job_id).prompt_version_id)
            segment = item.reviewed_segment or item.ai_segment
            if segment not in prompt.segments_json or segment not in set(_taxonomy(item.category)):
                raise _error("候选项细分品类不在当前字典", code="version_conflict", status=409)
            annotation_identity = {
                "category": item.category,
                "scope": item.scope,
                "ranking_dimension": item.ranking_dimension,
                "sku_code": item.sku_code,
                "image_content_sha256": item.image_content_sha256,
            }
            before_row = MarketSkuAnnotation.objects.filter(**annotation_identity).values().first() or {}
            # Existing annotations include native DateTimeField values. Keep the
            # complete audit snapshot, using the same ISO timestamps as the API.
            before = {key: iso(value) if isinstance(value, datetime) else value for key, value in before_row.items()}
            annotation, created = MarketSkuAnnotation.objects.get_or_create(
                **annotation_identity,
                defaults={
                    "id": f"market-sku-annotation-{uuid.uuid4()}",
                    "segment": segment,
                    "image_price_cents": item.reviewed_image_price_cents,
                    "image_url": item.resolved_image_url or item.source_image_url,
                    "image_source": item.image_source,
                    "confidence_bps": item.ai_confidence_bps,
                    "source_job_item_id": item.id,
                    "prompt_version_id": prompt.id,
                    "reviewed_by": principal.email.lower(),
                    "reviewed_at": timezone.now(),
                },
            )
            if not created:
                annotation.segment = segment
                if item.reviewed_image_price_cents is not None or (item.reviewed_price_type or item.ai_price_type) not in {"明确无标价", "无法判断"}:
                    annotation.image_price_cents = item.reviewed_image_price_cents
                annotation.image_url = item.resolved_image_url or item.source_image_url
                annotation.image_source = item.image_source
                annotation.confidence_bps = item.ai_confidence_bps
                annotation.source_job_item_id = item.id
                annotation.prompt_version_id = prompt.id
                annotation.reviewed_by = principal.email.lower()
                annotation.reviewed_at = timezone.now()
                annotation.version += 1
                annotation.save()
            MarketRankingEntry.objects.filter(category=item.category, scope=item.scope, ranking_dimension=item.ranking_dimension, sku_code=item.sku_code).update(subcategory=segment, updated_at=timezone.now())
            price_type = item.reviewed_price_type or item.ai_price_type
            price = item.reviewed_image_price_cents
            if price is not None and price_type in FORMAL_PRICE_TYPES:
                snapshot.confirmed_market_price_cents = price
                snapshot.price_low_cents = item.reviewed_price_low_cents
                snapshot.price_high_cents = item.reviewed_price_high_cents
                snapshot.ai_price_type = price_type
                snapshot.confirmation_status = "confirmed"
                snapshot.confirmed_by = principal.email.lower()
                snapshot.confirmed_at = timezone.now()
                snapshot.source_job_item_id = item.id
                snapshot.prompt_version_id = prompt.id
                snapshot.save()
            item.status = "committed"
            item.selected = False
            item.reviewed_by = principal.email.lower()
            item.reviewed_at = timezone.now()
            item.version += 1
            item.save()
            after = {"annotationId": annotation.id, "segment": segment, "priceCents": price, "snapshotId": snapshot.id}
            MarketAnnotationCommitReceipt.objects.create(
                id=f"market-annotation-receipt-{uuid.uuid4()}",
                job_item_id=item.id,
                annotation_id=annotation.id,
                idempotency_key=f"{idempotency_key}:{item.id}",
                before_json=before,
                after_json=after,
                committed_by=principal.email.lower(),
                batch_id=batch_id,
                request_digest=request_digest,
            )
            committed += 1
        closed_jobs = close_committed_copies(items)
        skipped_stale = selected_query.exclude(Exists(_matching_snapshot())).count()
        if not committed and not skipped_stale:
            raise _error("没有可入库的已选候选项", code="version_conflict", status=409)
        has_more = query.exists()
        MarketAnnotationCommitReceipt.objects.create(
            id=f"market-annotation-receipt-{uuid.uuid4()}",
            job_item_id=f"batch:{batch_id}",
            annotation_id="",
            idempotency_key=idempotency_key,
            before_json={},
            after_json={"committed": committed, "hasMore": has_more, "skippedStaleCount": skipped_stale},
            committed_by=principal.email.lower(),
            batch_id=batch_id,
            request_digest=request_digest,
        )
        for affected in sorted({item.job_id for item in items} | closed_jobs):
            _refresh_job(affected)
        _audit(principal, "commit_market_annotations", "market_annotation_commit", batch_id, {}, {"committed": committed, "skippedStaleCount": skipped_stale})
        if committed:
            bump_revision({"kind": "annotation_commit", "batchId": batch_id, "committed": committed})
    return {"ok": True, "committed": committed, "batchId": batch_id, "hasMore": has_more, "skippedStaleCount": skipped_stale}


@transaction.atomic
def _activate_prompt(payload: dict[str, object], principal: Principal, *, rollback: bool = False) -> dict[str, object]:
    prompt_id = _text(payload.get("promptId"), "promptId", 128, required=True)
    reason = _text(payload.get("reason", ""), "reason", 500)
    prompt = MarketAnnotationPromptVersion.objects.select_for_update().filter(id=prompt_id).first()
    if not prompt or prompt.status == "deleted":
        raise _error("Prompt 不存在", code="not_found", status=404)
    if set(prompt.segments_json) != set(_taxonomy(prompt.category)) and _taxonomy(prompt.category):
        raise _error("Prompt 枚举与当前细分品类字典不一致", code="version_conflict", status=409)
    # Returning to a version that already ran is the way back and stays possible.
    issues = [] if rollback else prompt_issues(prompt.prompt_body, prompt.segments_json)
    if issues:
        raise _error("Prompt 未通过启用检查：" + "；".join(issues), code="version_conflict", status=409)
    if not rollback and passed_run(prompt.id) is None and (payload.get("explicitOverride") is not True or len(reason) < 6):
        raise _error("该版本还没有通过准确率验证；管理员确认仍要启用时，须填写至少 6 个字的原因", code="version_conflict", status=409)
    with transaction.atomic():
        MarketAnnotationPromptVersion.objects.filter(category=prompt.category, status="active").update(status="archived")
        prompt.status = "active"
        prompt.activated_by = principal.email.lower()
        prompt.activated_at = timezone.now()
        prompt.save()
        MarketAnnotationPromptAudit.objects.create(id=f"market-prompt-audit-{uuid.uuid4()}", prompt_id=prompt.id, category=prompt.category, action="rollback" if rollback else "activate", reason=reason, actor=principal.email.lower())
        _audit(principal, "rollback_market_annotation_prompt" if rollback else "activate_market_annotation_prompt", "market_annotation_prompt", prompt.id, {}, {"status": "active", "reason": reason})
    return _prompt_value(prompt)


def _create_agent(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    name = _text(payload.get("name"), "name", 120, required=True)
    if len(name) < 2:
        raise _error("本地 agent 名称至少需要 2 个字符")
    token = "teruisi_ma_" + secrets.token_hex(32)
    row = MarketAnnotationLocalAgent.objects.create(
        id=f"market-agent-{uuid.uuid4()}",
        name=name,
        token_hash=_digest(token),
        status="enabled",
        capabilities_json={"scope": "market_annotation_worker", "protocols": ["ollama"]},
        created_by=principal.email.lower(),
    )
    return {"id": row.id, "name": name, "token": token, "status": "enabled", "note": "token 只在本次响应显示，请立即复制到本机环境变量"}


def _authenticated_agent(payload: dict[str, object]) -> MarketAnnotationLocalAgent:
    token = _text(payload.get("agentToken"), "agentToken", 160, required=True)
    if not token.startswith("teruisi_ma_") or len(token) < 40:
        raise _error("本地标注 agent 凭据无效", code="access_denied", status=403)
    agent = MarketAnnotationLocalAgent.objects.filter(
        token_hash=_digest(token), status="enabled"
    ).first()
    if not agent:
        raise _error("本地标注 agent 凭据无效或已撤销", code="access_denied", status=403)
    agent.last_seen_at = timezone.now()
    agent.save(update_fields=["last_seen_at"])
    return agent


def execute_annotation_command(payload: dict[str, object], principal: Principal) -> object:
    action = _text(payload.get("action"), "action", 64, required=True)
    if action == "agent_heartbeat":
        agent = _authenticated_agent(payload)
        return {"agent": {"id": agent.id, "name": agent.name}}
    if action == "agent_claim":
        agent = _authenticated_agent(payload)
        claimed = _claim_job_item(
            {**payload, "executor": "local"},
            principal,
            agent_id=agent.id,
        )
        task = claimed.get("task") if isinstance(claimed, dict) else None
        category = str(task.get("category", "")) if isinstance(task, dict) else ""
        configured = MarketAnnotationConcurrencySetting.objects.filter(
            category=category, executor="local"
        ).values_list("concurrency", flat=True).first() or 1
        return {**claimed, "workerConcurrency": int(configured)}
    if action == "agent_complete":
        agent = _authenticated_agent(payload)
        item_id = _text(payload.get("itemId"), "itemId", 128, required=True)
        item = MarketAnnotationItem.objects.filter(id=item_id).first()
        if not item or item.lease_agent_id != agent.id:
            raise _error("本地标注任务不属于当前 agent", code="access_denied", status=403)
        return _complete_job_item(payload, principal)
    if action == "create_job":
        if payload.get("concurrency") is not None:
            _set_concurrency(payload, principal)
        return _create_job(payload, principal)
    if action == "set_concurrency":
        return _set_concurrency(payload, principal)
    if action == "set_cloud_run_state":
        return _set_cloud_run(payload, principal)
    if action == "start_category_recognition":
        return _start_category_recognition(payload, principal)
    if action == "set_auto_annotation":
        return _set_auto_annotation(payload, principal)
    if action == "ensure_auto_annotation":
        return _ensure_auto_annotation(payload, principal)
    if action in {"begin_dispatch", "end_dispatch"}:
        return _dispatch_lease(payload, release=action == "end_dispatch")
    if action in {"claim_task", "run_next", "run_batch"}:
        return _claim_job_item({**payload, "executor": "cloud"}, principal)
    if action == "complete_task":
        return _complete_job_item(payload, principal)
    if action == "review":
        return _update_review(payload, principal)
    if action == "select_filtered":
        return _select_filtered(payload, principal)
    if action == "reject_reviews":
        return reject_reviews(payload, principal)
    if action == "hide_duplicate_reviews":
        return hide_duplicate_reviews(payload, principal)
    if action == "restore_hidden_reviews":
        return restore_hidden_reviews(payload, principal)
    if action == "commit":
        return _commit(payload, principal)
    if action == "commit_selected":
        return _commit({**payload, "candidateIds": []}, principal)
    if action in {"create_prompt", "record_generated_prompt"}:
        return _create_prompt(payload, principal)
    if action == "activate_prompt":
        return _activate_prompt(payload, principal)
    if action == "rollback_prompt":
        return _activate_prompt(payload, principal, rollback=True)
    if action == "delete_prompt":
        prompt = MarketAnnotationPromptVersion.objects.filter(id=_text(payload.get("promptId"), "promptId", 128, required=True)).first()
        if not prompt or prompt.status == "active" or MarketAnnotationJob.objects.filter(prompt_version_id=prompt.id).exclude(status__in=["deleted", "cancelled"]).exists():
            raise _error("激活中或仍被任务引用的 Prompt 不能删除", code="version_conflict", status=409)
        prompt.status = "deleted"
        prompt.save()
        return {"ok": True, "promptId": prompt.id}
    if action == "delete_job":
        job = _locked_job(_text(payload.get("jobId"), "jobId", 128, required=True))
        if not job or job.status not in {"review_ready", "committed", "cancelled", "failed"}:
            raise _error("只能归档已结束的标注任务", code="version_conflict", status=409)
        job.status = "deleted"
        job.save()
        run = MarketAnnotationCloudRun.objects.select_for_update().filter(job_id=job.id).first()
        if run:
            _advance_control_version(run)
            run.save(update_fields=["retry_state_json", "updated_at"])
        return {"ok": True, "jobId": job.id}
    if action == "save_validation_samples":
        return save_validation_samples(payload, principal)
    if action == "remove_validation_sample":
        return remove_validation_sample(payload, principal)
    if action == "create_validation":
        return create_validation(payload, principal)
    if action == "claim_validation":
        return claim_validation(payload, principal)
    if action == "complete_validation":
        return complete_validation(payload, principal)
    if action == "set_auto_classification":
        return set_auto_classification(payload, principal)
    if action == "mark_gold":
        ids = _texts(payload.get("annotationIds"), "annotationIds", 500)
        created = 0
        for annotation in MarketSkuAnnotation.objects.filter(id__in=ids):
            sample, sample_created = MarketAnnotationValidationSample.objects.get_or_create(
                category=annotation.category,
                scope=annotation.scope,
                sku_code=annotation.sku_code,
                ranking_dimension=annotation.ranking_dimension,
                image_content_sha256=annotation.image_content_sha256,
                defaults={"id": f"market-validation-sample-{uuid.uuid4()}", "gold_segment": annotation.segment, "gold_image_price_cents": annotation.image_price_cents, "image_url": annotation.image_url, "source_annotation_id": annotation.id, "created_by": principal.email.lower()},
            )
            if not sample_created:
                sample.gold_segment = annotation.segment
                sample.gold_image_price_cents = annotation.image_price_cents
                sample.image_url = annotation.image_url
                sample.source_annotation_id = annotation.id
                sample.created_by = principal.email.lower()
                sample.save()
            created += 1
        return {"ok": True, "created": created}
    if action == "create_agent":
        return _create_agent(payload, principal)
    if action == "revoke_agent":
        changed = MarketAnnotationLocalAgent.objects.filter(id=_text(payload.get("agentId"), "agentId", 128, required=True), status="enabled").update(status="revoked", revoked_at=timezone.now())
        return {"ok": True, "revoked": bool(changed)}
    if action in {"generate_prompt", "evolve_prompt", "run_validation_next", "rebuild_stale_selected", "rebuild_stale_item"}:
        raise _error("该 AI 操作必须使用市场任务 claim/complete 契约", code="version_conflict", status=409)
    raise _error("不支持的标注操作")
