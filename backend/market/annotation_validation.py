"""Classification accuracy on images a person labelled, and what may follow from it.

A person labels samples without seeing the model's answer. A run freezes them, asks the model with
one prompt version, and measures the subcategory only: prices are always confirmed by a person, so
they have no accuracy gate. A passed run lets a prompt be activated without an override; a better
one lets the category's classifications take effect before review (see annotation_auto_classify).
"""
from __future__ import annotations

import hashlib
import secrets
import uuid
from collections import defaultdict
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from sales.auth import Principal

from .errors import MarketApiError
from .models import (
    MarketAnnotationItem, MarketAnnotationPromptVersion, MarketAnnotationValidationResult, MarketAnnotationValidationRun,
    MarketAnnotationValidationSample, MarketImageCache, MarketMasterAuditLog, MarketSubcategoryTaxonomy,
)
from .revisions import canonical_json


MINIMUM_SAMPLES = 50
ACTIVATION_ACCURACY_BPS = 8_000
AUTO_EFFECT_ACCURACY_BPS = 9_000
MAXIMUM_FAILURE_BPS = 500
MAX_SAMPLES = 200
LEASE = timedelta(minutes=3)
MAX_ATTEMPTS = 3
# Newest recognized images a proposal is drawn from; enough for every subcategory, bounded in cost.
PROPOSAL_POOL = 4_000
SAMPLE_FIELDS = ("category", "scope", "ranking_dimension", "sku_code", "image_content_sha256")


def _error(message: str, *, code: str = "invalid_request", status: int = 400) -> MarketApiError:
    return MarketApiError(message, code=code, status=status)


def _text(value: object, label: str, maximum: int, *, required: bool = True) -> str:
    if not isinstance(value, str) or len(value.strip()) > maximum or (required and not value.strip()):
        raise _error(f"{label} 无效")
    return value.strip()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _active_segments(category: str) -> list[str]:
    return list(MarketSubcategoryTaxonomy.objects.filter(category=category, status="active")
                .order_by("sort_order", "subcategory").values_list("subcategory", flat=True))


def _audit(principal: Principal, action: str, entity_id: str, after: dict[str, object]) -> None:
    MarketMasterAuditLog.objects.create(actor_email=principal.email.lower(), actor_role=principal.role, action=action,
        entity_type="market_annotation_validation", entity_id=entity_id, after_json=after)


def validation_samples(params: dict[str, object]) -> dict[str, object]:
    """Labelled samples of a category, and new images to label until the target is reached.

    Proposals follow the category's real mix, with at least two of every subcategory seen, and
    never repeat an image or a listing title. The model's answer is deliberately not returned.
    """
    category = _text(params.get("category"), "category", 200)
    segments = _active_segments(category)
    labelled = list(MarketAnnotationValidationSample.objects.filter(category=category).order_by("-created_at", "id")[:MAX_SAMPLES])
    usable = [row for row in labelled if row.gold_segment in segments]
    missing = max(0, MINIMUM_SAMPLES - len(usable))
    proposals = []
    if missing and segments:
        seen_images = {row.image_content_sha256 for row in labelled}
        seen_titles = {row.product_name[:28] for row in labelled if row.product_name}
        groups: dict[str, list[MarketAnnotationItem]] = defaultdict(list)
        pool = MarketAnnotationItem.objects.filter(
            category=category, ranking_dimension="SKU", status__in=["review_pending", "approved", "committed"],
        ).exclude(image_content_sha256="").exclude(source_image_url="").only(
            "id", "sku_code", "product_name", "brand", "image_content_sha256", "source_image_url", "ai_segment", "reviewed_segment",
        ).order_by("-created_at", "id")[:PROPOSAL_POOL]
        for row in pool:
            title = row.product_name[:28]
            if row.image_content_sha256 in seen_images or (title and title in seen_titles):
                continue
            seen_images.add(row.image_content_sha256)
            seen_titles.add(title)
            groups[row.reviewed_segment or row.ai_segment].append(row)
        total = sum(len(rows) for rows in groups.values())
        ranked = {name: sorted(rows, key=lambda row: _digest(f"{category}:{row.id}")) for name, rows in groups.items()}
        chosen = [row for rows in ranked.values() for row in rows[:2]]
        for rows in ranked.values():
            chosen.extend(rows[2:max(2, round(missing * len(rows) / total))] if total else [])
        # A stable order unrelated to the model's answer, so neighbours give nothing away.
        chosen = sorted(chosen, key=lambda row: _digest(f"order:{row.id}"))[:missing]
        hashes = dict(MarketImageCache.objects.filter(source_url__in=[row.source_image_url for row in chosen], status="ready")
                      .values_list("source_url", "content_sha256"))
        proposals = [{"itemId": row.id, "skuCode": row.sku_code, "productName": row.product_name, "brand": row.brand,
                      "imageUrl": row.source_image_url, "imageCached": hashes.get(row.source_image_url) == row.image_content_sha256,
                      } for row in chosen]
    return {
        "category": category, "segments": segments, "minimum": MINIMUM_SAMPLES, "usable": len(usable), "proposals": proposals,
        "samples": [{"id": row.id, "skuCode": row.sku_code, "productName": row.product_name, "imageUrl": row.image_url,
                     "goldSegment": row.gold_segment, "usable": row.gold_segment in segments, "createdBy": row.created_by} for row in labelled],
    }


def save_validation_samples(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    if set(payload) != {"action", "category", "samples"}:
        raise _error("样本参数无效")
    category, values = _text(payload["category"], "category", 200), payload["samples"]
    segments = set(_active_segments(category))
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_SAMPLES:
        raise _error(f"samples 必须是 1–{MAX_SAMPLES} 项的数组")
    labels = {}
    for value in values:
        if not isinstance(value, dict) or set(value) != {"itemId", "segment"}:
            raise _error("样本项无效")
        if value["segment"] not in segments:
            raise _error("样本的细分品类不在当前字典", code="version_conflict", status=409)
        labels[_text(value["itemId"], "itemId", 128)] = value["segment"]
    items = list(MarketAnnotationItem.objects.filter(id__in=labels, category=category).exclude(image_content_sha256=""))
    if len(items) != len(labels):
        raise _error("部分样本图片已不存在，请重新读取", code="version_conflict", status=409)
    for item in items:
        MarketAnnotationValidationSample.objects.update_or_create(
            **{field: getattr(item, field) for field in SAMPLE_FIELDS},
            defaults={"product_name": item.product_name, "brand": item.brand, "image_url": item.source_image_url,
                      "gold_segment": labels[item.id], "source_annotation_id": "", "created_by": principal.email.lower()},
            create_defaults={"id": f"market-validation-sample-{uuid.uuid4()}", "product_name": item.product_name, "brand": item.brand,
                             "image_url": item.source_image_url, "gold_segment": labels[item.id], "created_by": principal.email.lower()},
        )
    _audit(principal, "save_market_validation_samples", category, {"saved": len(items)})
    return {"saved": len(items)}


def remove_validation_sample(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Completed runs keep their own frozen copy, so removing a sample never changes a past result."""
    if set(payload) != {"action", "sampleId"}:
        raise _error("样本参数无效")
    sample = MarketAnnotationValidationSample.objects.filter(id=_text(payload["sampleId"], "sampleId", 128)).first()
    if sample is None:
        raise _error("样本不存在", code="not_found", status=404)
    _audit(principal, "remove_market_validation_sample", sample.category, {
        "skuCode": sample.sku_code, "imageContentSha256": sample.image_content_sha256, "goldSegment": sample.gold_segment})
    sample.delete()
    return {"removed": True}


def create_validation(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    prompt = MarketAnnotationPromptVersion.objects.filter(id=_text(payload.get("promptId"), "promptId", 128)).exclude(status="deleted").first()
    if prompt is None:
        raise _error("Prompt 不存在", code="not_found", status=404)
    model_id = _text(payload.get("modelId"), "modelId", 128)
    if set(prompt.segments_json) != set(_active_segments(prompt.category)):
        raise _error("Prompt 的细分品类与当前字典不一致，不能验证", code="version_conflict", status=409)
    running = MarketAnnotationValidationRun.objects.filter(
        candidate_prompt_id=prompt.id, model_id=model_id, status="running").order_by("-created_at").first()
    if running:
        return {**run_value(running), "reused": True}
    samples = list(MarketAnnotationValidationSample.objects.filter(
        category=prompt.category, gold_segment__in=prompt.segments_json).exclude(image_url="").order_by("id")[:MAX_SAMPLES])
    if len(samples) < MINIMUM_SAMPLES:
        raise _error(f"“{prompt.category}”只有 {len(samples)} 条已确认样本，至少需要 {MINIMUM_SAMPLES} 条才能验证", code="version_conflict", status=409)
    active = MarketAnnotationPromptVersion.objects.filter(category=prompt.category, status="active").exclude(id=prompt.id).first()
    run = MarketAnnotationValidationRun.objects.create(
        id=f"market-validation-run-{uuid.uuid4()}", category=prompt.category, candidate_prompt_id=prompt.id,
        baseline_prompt_id=active.id if active else None, model_id=model_id, status="running", seed="all-samples",
        requested_sample_count=len(samples), sample_count=len(samples), created_by=principal.email.lower(),
        sample_hash=_digest(canonical_json([[row.id, row.image_content_sha256, row.gold_segment] for row in samples])),
    )
    MarketAnnotationValidationResult.objects.bulk_create([MarketAnnotationValidationResult(
        id=f"market-validation-result-{uuid.uuid4()}", run_id=run.id, sample_id=row.id, prompt_version_id=prompt.id,
        sample_snapshot_json={"skuCode": row.sku_code, "productName": row.product_name, "brand": row.brand,
                              "imageUrl": row.image_url, "imageContentSha256": row.image_content_sha256, "goldSegment": row.gold_segment},
    ) for row in samples])
    _audit(principal, "create_market_validation_run", run.id, {"promptId": prompt.id, "modelId": model_id, "samples": len(samples)})
    return {**run_value(run), "reused": False}


def claim_validation(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Lease one sample to the Worker, which calls the model and reports with the returned token."""
    run = MarketAnnotationValidationRun.objects.select_for_update().filter(id=_text(payload.get("runId"), "runId", 128)).first()
    if run is None:
        raise _error("验证运行不存在", code="not_found", status=404)
    if run.status != "running":
        return {"done": True, "run": run_value(run)}
    now = timezone.now()
    results = MarketAnnotationValidationResult.objects.filter(run_id=run.id)
    results.filter(status="claimed", lease_expires_at__lte=now, attempt_count__gte=MAX_ATTEMPTS).update(
        status="failed", error_message="识别超时")
    row = results.filter(Q(status="queued") | Q(status="claimed", lease_expires_at__lte=now)).order_by("attempt_count", "id").first()
    if row is None:
        if results.filter(status="claimed").exists():
            return {"waiting": True, "run": run_value(run)}
        _finish(run)
        return {"done": True, "run": run_value(run)}
    token = secrets.token_hex(32)
    row.status, row.claim_token_hash, row.lease_expires_at = "claimed", _digest(token), now + LEASE
    row.attempt_count += 1
    row.save()
    prompt = MarketAnnotationPromptVersion.objects.get(id=row.prompt_version_id)
    sample = row.sample_snapshot_json
    cache = MarketImageCache.objects.filter(source_url=sample["imageUrl"], status="ready", content_sha256=sample["imageContentSha256"]).first()
    return {"run": run_value(run), "task": {
        "resultId": row.id, "token": token, "modelId": run.model_id, "promptBody": prompt.prompt_body, "segments": prompt.segments_json,
        "skuCode": sample["skuCode"], "productName": sample["productName"], "brand": sample["brand"], "imageUrl": sample["imageUrl"],
        "imageContentSha256": sample["imageContentSha256"],
        "imageCache": {"objectKey": cache.object_key, "contentSha256": cache.content_sha256, "mimeType": cache.mime_type,
                       "sizeBytes": cache.size_bytes} if cache else None,
    }}


def complete_validation(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    run = MarketAnnotationValidationRun.objects.select_for_update().filter(id=_text(payload.get("runId"), "runId", 128)).first()
    row = MarketAnnotationValidationResult.objects.select_for_update().filter(
        id=_text(payload.get("resultId"), "resultId", 128), run_id=run.id if run else "").first()
    if row is None or row.status != "claimed" or row.claim_token_hash != _digest(_text(payload.get("token"), "token", 128)):
        raise _error("验证样本的领取已失效", code="version_conflict", status=409)
    error = _text(payload.get("error", ""), "error", 500, required=False)
    row.claim_token_hash, row.lease_expires_at = "", None
    if error:
        limited = payload.get("rateLimited") is True
        row.attempt_count -= int(limited)  # A supplier limit says nothing about the image or the prompt.
        row.status, row.error_message = "queued" if limited or row.attempt_count < MAX_ATTEMPTS else "failed", error
    else:
        row.predicted_segment = _text(payload.get("segment"), "segment", 200)
        confidence = payload.get("confidenceBps")
        row.confidence_bps = confidence if isinstance(confidence, int) and not isinstance(confidence, bool) and 0 <= confidence <= 10_000 else None
        row.is_correct = row.predicted_segment == row.sample_snapshot_json["goldSegment"]
        row.status, row.error_message = "completed", _text(payload.get("reason", ""), "reason", 1_000, required=False)
    row.save()
    if not MarketAnnotationValidationResult.objects.filter(run_id=run.id, status__in=["queued", "claimed"]).exists():
        _finish(run)
    return {"done": run.status != "running", "run": run_value(run)}


def _finish(run: MarketAnnotationValidationRun) -> None:
    per_class: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    total = correct = failed = 0
    for row in MarketAnnotationValidationResult.objects.filter(run_id=run.id):
        bucket = per_class[row.sample_snapshot_json["goldSegment"]]
        total, bucket[0] = total + 1, bucket[0] + 1
        correct, bucket[1] = correct + row.is_correct, bucket[1] + row.is_correct
        failed += row.status != "completed"
    accuracy, failure = round(correct * 10_000 / total) if total else 0, round(failed * 10_000 / total) if total else 10_000
    run.metrics_json = {
        "sampleCount": total, "correctCount": correct, "failureCount": failed, "accuracyBps": accuracy, "failureRateBps": failure,
        "perClass": [{"label": label, "total": values[0], "correct": values[1]} for label, values in sorted(per_class.items())],
    }
    reasons = []
    if total < MINIMUM_SAMPLES:
        reasons.append(f"样本不足 {MINIMUM_SAMPLES} 条")
    if accuracy < ACTIVATION_ACCURACY_BPS:
        reasons.append(f"准确率 {accuracy / 100:.0f}%，低于 {ACTIVATION_ACCURACY_BPS // 100}%")
    if failure > MAXIMUM_FAILURE_BPS:
        reasons.append("识别失败率高于 5%")
    baseline = MarketAnnotationValidationRun.objects.filter(
        candidate_prompt_id=run.baseline_prompt_id, model_id=run.model_id, sample_hash=run.sample_hash, status="completed",
    ).order_by("-completed_at").first() if run.baseline_prompt_id else None
    if baseline and accuracy < baseline.metrics_json.get("accuracyBps", 0):
        reasons.append(f"低于现用版本的 {baseline.metrics_json['accuracyBps'] / 100:.0f}%")
    run.gate_json = {"passed": not reasons, "reasons": reasons}
    run.status, run.completed_at = "completed", timezone.now()
    run.save()


def run_value(run: MarketAnnotationValidationRun) -> dict[str, object]:
    finished = MarketAnnotationValidationResult.objects.filter(run_id=run.id, status__in=["completed", "failed"]).count()
    return {"id": run.id, "category": run.category, "candidatePromptId": run.candidate_prompt_id, "modelId": run.model_id,
            "status": run.status, "sampleCount": run.sample_count, "finishedCount": finished, "metrics": run.metrics_json, "gate": run.gate_json}


def passed_run(prompt_id: str, *, model_id: str = "", accuracy_bps: int = 0):
    """The latest completed run of this prompt, if it passed; an older pass does not outlive a newer failure."""
    runs = MarketAnnotationValidationRun.objects.filter(candidate_prompt_id=prompt_id, status="completed")
    run = (runs.filter(model_id=model_id) if model_id else runs).order_by("-completed_at").first()
    return run if run and run.gate_json.get("passed") is True and run.metrics_json.get("accuracyBps", 0) >= accuracy_bps else None
