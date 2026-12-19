"""Let accurate classifications take effect before a person reviews them. Off unless switched on.

Only the subcategory is ever written, only onto ranking rows that have none, and no formal
annotation is created: the value is not "confirmed", so a review, a rejection or a new image can
still change it. Prices always wait for a person.
"""
from __future__ import annotations

import uuid
from collections import defaultdict

from django.utils import timezone

from sales.auth import Principal

from .annotation_planning import IDENTITY_FIELDS, IMAGE_FIELDS, MODEL_REUSE_FULL, MODEL_REUSE_SIMILAR, _key, _predicate
from .annotation_validation import AUTO_EFFECT_ACCURACY_BPS, passed_run
from .classification import BACKFILL_AUDIT, inherited_subcategories
from .errors import MarketApiError
from .models import (
    AUTO_CLASSIFICATION_RULE_KIND, MarketAnnotationItem, MarketAnnotationJob, MarketAnnotationPromptVersion, MarketMasterAuditLog,
    MarketMasterMappingRule, MarketRankingEntry, MarketSkuAnnotation,
)
from .revisions import bump_revision


# The review page treats this like an already confirmed subcategory: no separate decision needed.
AUTO_CLASSIFIED = "auto_classification"
MINIMUM_CONFIDENCE_BPS = 8_500
FALLBACK_SEGMENT = "其他"


def _eligible_run(category: str):
    prompt = MarketAnnotationPromptVersion.objects.filter(category=category, status="active").first()
    return passed_run(prompt.id, accuracy_bps=AUTO_EFFECT_ACCURACY_BPS) if prompt else None


def auto_classification_rules() -> list[dict[str, object]]:
    """Per category: whether it is on, and whether the active prompt still qualifies."""
    rules = {rule.category: rule for rule in MarketMasterMappingRule.objects.filter(kind=AUTO_CLASSIFICATION_RULE_KIND)[:200]}
    values = []
    for category in sorted(set(rules) | set(MarketAnnotationPromptVersion.objects.filter(status="active").values_list("category", flat=True))):
        rule, run = rules.get(category), _eligible_run(category)
        enabled = bool(rule and rule.status == "published")
        values.append({
            "category": category, "enabled": enabled, "eligible": run is not None,
            "effective": bool(enabled and run and rule.target_value == run.id),
            "accuracyBps": run.metrics_json["accuracyBps"] if run else None, "updatedBy": rule.created_by if rule else "",
        })
    return values


def set_auto_classification(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    category, enabled = payload.get("category"), payload.get("enabled")
    if set(payload) != {"action", "category", "enabled"} or not isinstance(category, str) or not category or not isinstance(enabled, bool):
        raise MarketApiError("分类自动生效参数无效")
    run = _eligible_run(category)
    if enabled and run is None:
        raise MarketApiError(f"“{category}”现用提示词还没有达到 {AUTO_EFFECT_ACCURACY_BPS // 100}% 的验证准确率，不能开启分类自动生效",
                             code="version_conflict", status=409)
    rule = MarketMasterMappingRule.objects.select_for_update().filter(kind=AUTO_CLASSIFICATION_RULE_KIND, category=category).first()
    if rule is None:
        rule = MarketMasterMappingRule(id=f"market-auto-classification-{uuid.uuid4()}", kind=AUTO_CLASSIFICATION_RULE_KIND,
                                       category=category, source_value="classification")
    # Bound to the exact run: a new prompt or a newer run needs a new decision.
    rule.target_value = run.id if run else rule.target_value
    rule.status, rule.created_by = "published" if enabled else "disabled", principal.email.lower()
    rule.save()
    MarketMasterAuditLog.objects.create(actor_email=principal.email.lower(), actor_role=principal.role,
        action="set_market_auto_classification", entity_type="market_auto_classification", entity_id=category,
        after_json={"enabled": enabled, "runId": rule.target_value})
    return next(item for item in auto_classification_rules() if item["category"] == category)


def apply_auto_classification(job) -> int:
    """Called once when a task has nothing left to recognize. Returns the number of SKUs classified."""
    rule = MarketMasterMappingRule.objects.filter(kind=AUTO_CLASSIFICATION_RULE_KIND, category=job.category, status="published").first()
    run = passed_run(job.prompt_version_id, model_id=job.model_id or "", accuracy_bps=AUTO_EFFECT_ACCURACY_BPS) if rule else None
    if run is None or rule.target_value != run.id:
        return 0
    items = list(MarketAnnotationItem.objects.filter(
        job_id=job.id, status="review_pending", reviewed_by__in=["", MODEL_REUSE_FULL, MODEL_REUSE_SIMILAR],
        ai_confidence_bps__gte=MINIMUM_CONFIDENCE_BPS,
    ).exclude(ai_segment__in=["", FALLBACK_SEGMENT]).exclude(image_content_sha256=""))
    if not items:
        return 0
    # An image a person once rejected always goes back to a person.
    rejected = {_key(row, IMAGE_FIELDS) for row in MarketAnnotationItem.objects.filter(
        _predicate({_key(item, IMAGE_FIELDS) for item in items}, IMAGE_FIELDS), status="rejected").only(*IMAGE_FIELDS)}
    items = [item for item in items if _key(item, IMAGE_FIELDS) not in rejected]
    # inherited_subcategories has its own field order (dimension before SKU).
    identity = lambda item: (item.category, item.scope, item.ranking_dimension, item.sku_code)
    current, inactive = inherited_subcategories({identity(item) for item in items})
    settled, fresh = [], defaultdict(set)
    for item in items:
        value = current.get(identity(item))
        if value == item.ai_segment:
            settled.append(item.id)
        # Only what this very prompt and model just recognized may introduce a value.
        elif value is None and identity(item) not in inactive and item.reviewed_by == "":
            settled.append(item.id)
            fresh[(item.category, item.ai_segment)].add(_key(item))
    written = []
    for (category, segment), identities in sorted(fresh.items()):
        rows = MarketRankingEntry.objects.filter(_predicate(identities, IDENTITY_FIELDS), subcategory="")
        ids = list(rows.select_for_update().values_list("id", flat=True))
        MarketRankingEntry.objects.filter(id__in=ids).update(subcategory=segment, updated_at=timezone.now())
        written.append({"category": category, "subcategory": segment, "entryIds": ids})
    MarketAnnotationItem.objects.filter(id__in=settled).update(reviewed_by=AUTO_CLASSIFIED)
    if written:
        # Same shape as the backfill, so revert_subcategory_backfill can undo it by audit id.
        audit = MarketMasterAuditLog.objects.create(
            actor_email=job.created_by, actor_role="system", action="auto_classify_market_skus", entity_type=BACKFILL_AUDIT, entity_id=job.id,
            before_json={"subcategory": ""}, after_json={"rows": sum(len(item["entryIds"]) for item in written), "values": written, "runId": run.id})
        bump_revision({"kind": "auto_classification", "category": job.category, "jobId": job.id, "auditId": str(audit.id)})
    return sum(len(identities) for identities in fresh.values())


def withdraw_auto_classification(items) -> int:
    """A rejected automatic classification stops being shown; a confirmed one is never touched.

    The same marker is also set when the value was already there, so the write records decide
    whether it came from automation, and a formal annotation always means a person confirmed it.
    """
    cleared = 0
    marked = [item for item in items if item.reviewed_by == AUTO_CLASSIFIED]
    if not marked:
        return 0
    written = {entry_id for audit in MarketMasterAuditLog.objects.filter(
        entity_type=BACKFILL_AUDIT, action="auto_classify_market_skus", entity_id__in=MarketAnnotationJob.objects.filter(
            category__in={item.category for item in marked}).values("id"),
    ) for value in audit.after_json["values"] for entry_id in value["entryIds"]}
    for item in marked:
        identity = {field: getattr(item, field) for field in IDENTITY_FIELDS}
        automatic = MarketRankingEntry.objects.filter(**identity, id__in=written).exists()
        if automatic and not MarketSkuAnnotation.objects.filter(**identity, segment=item.ai_segment).exists():
            cleared += MarketRankingEntry.objects.filter(
                **identity, subcategory=item.ai_segment, source_subcategory="",
            ).update(subcategory="", updated_at=timezone.now())
    return cleared
