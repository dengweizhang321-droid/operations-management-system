"""Inheritance of an already confirmed subcategory, at import and as a one-off backfill.

The daily ranking file carries no subcategory. Committing a review and the master editor
both write the confirmed value to every ranking row of the exact identity, so the newest
non-empty row holds the latest decision, including values edited by hand without any
annotation row. The annotation table is only a fallback for identities whose ranking rows
were replaced. Nothing crosses category, scope or SKU/SPU dimension, a value missing from
the active dictionary is never used, and source_subcategory is never written: it belongs
to the import fingerprint.
"""
from __future__ import annotations

import re
from collections import defaultdict

from django.db.models import F, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from sales.auth import Principal

from .errors import MarketApiError
from .models import MarketMasterAuditLog, MarketRankingEntry, MarketSkuAnnotation, MarketSubcategoryTaxonomy
from .revisions import bump_revision


Identity = tuple[str, str, str, str]  # category, scope, ranking_dimension, sku_code
SKU_CHUNK = 500
BACKFILL_MAX_LIMIT = 5_000
BACKFILL_AUDIT = "market_subcategory_backfill"
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _latest_values(rows, value_field: str, order_by) -> dict[str, str]:
    ranked = rows.order_by().annotate(_row=Window(
        expression=RowNumber(), partition_by=[F("sku_code")], order_by=order_by,
    )).filter(_row=1)
    return dict(ranked.values_list("sku_code", value_field))


def inherited_subcategories(identities) -> tuple[dict[Identity, str], set[Identity]]:
    """(usable value per identity, identities whose latest value is no longer in the dictionary)."""
    groups: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for category, scope, dimension, sku in identities:
        groups[(category, scope, dimension)].add(sku)
    active: dict[str, set[str]] = defaultdict(set)
    for category, value in MarketSubcategoryTaxonomy.objects.filter(
        category__in={key[0] for key in groups}, status="active",
    ).values_list("category", "subcategory"):
        active[category].add(value)
    values: dict[Identity, str] = {}
    inactive: set[Identity] = set()
    for (category, scope, dimension), skus in groups.items():
        ordered = sorted(skus)
        for start in range(0, len(ordered), SKU_CHUNK):
            chunk = ordered[start:start + SKU_CHUNK]
            scoped = dict(category=category, scope=scope, ranking_dimension=dimension, sku_code__in=chunk)
            found = _latest_values(
                MarketRankingEntry.objects.filter(**scoped).exclude(subcategory=""),
                "subcategory", [F("period_end").desc(), F("id").desc()],
            )
            missing = [sku for sku in chunk if sku not in found]
            if missing:
                found.update(_latest_values(
                    MarketSkuAnnotation.objects.filter(**{**scoped, "sku_code__in": missing}).exclude(segment=""),
                    "segment", [F("updated_at").desc(), F("id").desc()],
                ))
            for sku, value in found.items():
                identity = (category, scope, dimension, sku)
                if value in active[category]:
                    values[identity] = value
                else:
                    inactive.add(identity)
    return values, inactive


def _error(message: str, *, code: str = "invalid_request", status: int = 400) -> MarketApiError:
    return MarketApiError(message, code=code, status=status)


def _identity(row) -> Identity:
    return (row["category"], row["scope"], row["ranking_dimension"], row["sku_code"])


def backfill_ranking_subcategories(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Fill blank subcategories of existing ranking rows in one date range, one bounded page per call.

    dryRun is the default and only reads. Callers repeat with the returned nextAfterId until it
    is null. Every write records the exact row ids per value, so it can be reverted by auditId.
    """
    if not set(payload) <= {"action", "startDate", "endDate", "dryRun", "afterId", "limit"}:
        raise _error("补齐分类参数无效")
    start, end = payload.get("startDate"), payload.get("endDate")
    if not all(isinstance(value, str) and ISO_DATE.fullmatch(value) for value in (start, end)) or start > end:
        raise _error("startDate、endDate 必须是有效的日期范围")
    dry_run = payload.get("dryRun", True)
    after_id, limit = payload.get("afterId", 0), payload.get("limit", BACKFILL_MAX_LIMIT)
    if not isinstance(dry_run, bool):
        raise _error("dryRun 必须是布尔值")
    if (not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0
            or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= BACKFILL_MAX_LIMIT):
        raise _error("afterId 或 limit 无效")
    rows = list(MarketRankingEntry.objects.filter(
        period_end__gte=start, period_end__lte=end, subcategory="", id__gt=after_id,
    ).order_by("id").values("id", "category", "scope", "ranking_dimension", "sku_code")[:limit])
    values, inactive = inherited_subcategories({_identity(row) for row in rows})
    by_value: dict[tuple[str, str], list[int]] = defaultdict(list)
    categories: dict[str, dict[str, set | int]] = {}
    for row in rows:
        identity = _identity(row)
        summary = categories.setdefault(row["category"], {"blank": 0, "filled": 0, "skus": set(), "inactive": set()})
        summary["blank"] += 1
        if identity in values:
            summary["filled"] += 1
            summary["skus"].add(identity)
            by_value[(row["category"], values[identity])].append(row["id"])
        elif identity in inactive:
            summary["inactive"].add(identity)
    filled, audit_id = 0, ""
    if not dry_run and by_value:
        written = []
        for (category, value), ids in sorted(by_value.items()):
            # The blank guard turns a concurrent review or edit into a no-op.
            kept = list(MarketRankingEntry.objects.select_for_update().filter(id__in=ids, subcategory="").values_list("id", flat=True))
            MarketRankingEntry.objects.filter(id__in=kept).update(subcategory=value, updated_at=timezone.now())
            filled += len(kept)
            if kept:
                written.append({"category": category, "subcategory": value, "entryIds": sorted(kept)})
        if filled:
            audit = MarketMasterAuditLog.objects.create(
                actor_email=principal.email.lower(), actor_role=principal.role, action="backfill_ranking_subcategories",
                entity_type=BACKFILL_AUDIT, entity_id=f"{start}|{end}",
                before_json={"subcategory": ""}, after_json={"rows": filled, "values": written},
            )
            audit_id = str(audit.id)
            bump_revision({"kind": "subcategory_backfill", "rows": filled, "auditId": audit_id})
    return {
        "dryRun": dry_run, "startDate": start, "endDate": end, "scanned": len(rows), "filled": filled,
        "fillable": sum(len(ids) for ids in by_value.values()), "auditId": audit_id,
        "nextAfterId": rows[-1]["id"] if len(rows) == limit else None,
        "categories": [{
            "category": category, "blankRows": item["blank"], "fillableRows": item["filled"],
            "fillableSkus": len(item["skus"]), "inactiveSkus": len(item["inactive"]),
        } for category, item in sorted(categories.items())],
    }


def revert_subcategory_backfill(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Blank again exactly the rows one backfill call filled, unless they were changed since."""
    if set(payload) != {"action", "auditId"} or not isinstance(payload["auditId"], str):
        raise _error("撤回补齐参数无效")
    audit = MarketMasterAuditLog.objects.filter(entity_type=BACKFILL_AUDIT, action__in=["backfill_ranking_subcategories", "auto_classify_market_skus"],
        id=payload["auditId"]).first() if re.fullmatch(r"[0-9a-f-]{36}", payload["auditId"]) else None
    if audit is None:
        raise _error("补齐记录不存在", code="not_found", status=404)
    reverted = sum(
        MarketRankingEntry.objects.filter(id__in=item["entryIds"], category=item["category"], subcategory=item["subcategory"])
        .update(subcategory="", updated_at=timezone.now())
        for item in audit.after_json["values"]
    )
    MarketMasterAuditLog.objects.create(
        actor_email=principal.email.lower(), actor_role=principal.role, action="revert_subcategory_backfill",
        entity_type=BACKFILL_AUDIT, entity_id=str(audit.id), after_json={"rows": reverted},
    )
    if reverted:
        bump_revision({"kind": "subcategory_backfill_revert", "rows": reverted, "auditId": str(audit.id)})
    return {"auditId": str(audit.id), "reverted": reverted, "recorded": audit.after_json["rows"]}
