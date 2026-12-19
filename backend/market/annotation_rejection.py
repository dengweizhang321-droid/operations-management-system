"""Reject a wrong result so that the same image is recognized again.

Known images are never recognized twice, whatever prompt or model is active. A person's rejection
is the one way to ask for it. ``classification`` also drops the subcategory, so the next
recognition chooses it anew even when an earlier one was already committed; ``price`` keeps it.
"""
from __future__ import annotations

from django.db.models import F, Q
from django.utils import timezone

from sales.auth import Principal

from .annotation_auto_classify import withdraw_auto_classification
from .annotation_cleanup import OPEN_STATUSES, _lock_jobs, _refresh_counts
from .annotation_planning import IMAGE_FIELDS, _key, _predicate
from .errors import MarketApiError
from .models import MarketAnnotationItem, MarketAnnotationJob, MarketMasterAuditLog, MarketPriceSnapshot
from .revisions import bump_revision


MAX_REJECTIONS = 200
SIBLING_NOTE = "同一张图的结果已被驳回，等待重新识别"


def _error(message: str, *, code: str = "invalid_request", status: int = 400) -> MarketApiError:
    return MarketApiError(message, code=code, status=status)


def reject_reviews(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    if set(payload) != {"action", "items", "scope"} or payload["scope"] not in {"classification", "price"}:
        raise _error("驳回参数无效")
    values = payload["items"]
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_REJECTIONS:
        raise _error(f"items 必须是 1–{MAX_REJECTIONS} 项的数组")
    versions: dict[str, int] = {}
    for value in values:
        if (not isinstance(value, dict) or set(value) != {"id", "version"} or not isinstance(value["id"], str)
                or not isinstance(value["version"], int) or isinstance(value["version"], bool)):
            raise _error("驳回项无效")
        versions[value["id"]] = value["version"]
    chosen = list(MarketAnnotationItem.objects.filter(id__in=versions))
    same_image = _predicate({_key(item, IMAGE_FIELDS) for item in chosen}, IMAGE_FIELDS) if chosen else Q(pk__in=[])
    siblings = MarketAnnotationItem.objects.filter(same_image, status__in=OPEN_STATUSES).exclude(
        id__in=versions).exclude(image_content_sha256="")
    job_ids = {item.job_id for item in chosen} | set(siblings.values_list("job_id", flat=True))
    _lock_jobs(job_ids)
    closed = set(MarketAnnotationJob.objects.filter(
        id__in=job_ids, status__in=["deleted", "cancelled", "committed"]).values_list("id", flat=True))
    items = list(MarketAnnotationItem.objects.select_for_update().filter(id__in=versions))
    if (len(items) != len(versions) or any(item.status not in OPEN_STATUSES or item.version != versions[item.id]
            or item.job_id in closed or not item.image_content_sha256 for item in items)):
        raise _error("待审记录已变化，请刷新后再驳回", code="version_conflict", status=409)
    now = timezone.now()
    changes = {"status": "rejected", "selected": False, "reviewed_by": principal.email.lower(), "reviewed_at": now,
               "version": F("version") + 1, "updated_at": now, "error_message": ""}
    if payload["scope"] == "classification":
        changes["reviewed_segment"] = ""
        withdraw_auto_classification(items)
    sibling_ids = list(siblings.values_list("id", flat=True))
    MarketAnnotationItem.objects.filter(id__in=versions).update(**changes)
    # Any other open copy of this image carries the same wrong result.
    MarketAnnotationItem.objects.filter(id__in=sibling_ids).update(status="superseded", selected=False, error_message=SIBLING_NOTE)
    MarketPriceSnapshot.objects.filter(same_image, confirmed_market_price_cents__isnull=True).update(
        ai_image_price_cents=None, ai_price_type="", ai_confidence_bps=None, ai_reason="", source_job_item_id="",
        prompt_version_id="", confirmation_status="missing", updated_at=now)
    _refresh_counts(job_ids)
    MarketMasterAuditLog.objects.create(
        actor_email=principal.email.lower(), actor_role=principal.role, action="reject_market_reviews",
        entity_type="market_annotation_rejection", entity_id=items[0].id,
        before_json={"items": [{"id": item.id, "segment": item.reviewed_segment or item.ai_segment,
                                "priceType": item.reviewed_price_type or item.ai_price_type} for item in items]},
        after_json={"scope": payload["scope"], "rejected": len(items), "closedCopies": len(sibling_ids)})
    bump_revision({"kind": "reject_reviews", "rejected": len(items)})
    return {"rejected": len(items), "closedCopies": len(sibling_ids), "scope": payload["scope"],
            "categories": sorted({item.category for item in items})}
