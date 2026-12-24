"""Brand of ranking rows whose source file has no brand column (the daily JD boards).

Order: the newest brand already on rows of the exact identity (this includes a brand a
person confirmed, which is written to every row of the identity), then the brand
dictionary against the product title. A POP title may carry the brand anywhere, any
other title only at its start. source_brand is never written: it belongs to the import
fingerprint. A product that matches nothing stays blank and is listed for a person.
"""
from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping

from django.db.models import F, Max, Min
from django.utils import timezone

from sales.auth import Principal

from .classification import SKU_CHUNK, Identity, _latest_values
from .errors import MarketApiError
from .models import MarketBrandSeed, MarketMasterAuditLog, MarketMasterMappingRule, MarketRankingEntry
from .revisions import bump_revision

MATCH_LIMIT = 2_000
NOT_A_BRAND = {"配件", "赠品", "包材", "邮费", "其他", "无品牌", "暂无", "不适用"}
PUNCTUATION = re.compile(r"[\s\u00a0·•・|｜/\\()\[\]{}（）【】《》〈〉“”‘’\"',，。.：:；;！!？?+_—–-]+")
ASCII_SEED = re.compile(r"[a-z0-9 ]+")
Seed = tuple[str, str, str]  # normalized, without spaces, canonical brand


def _normalize(value: str) -> str:
    return PUNCTUATION.sub(" ", unicodedata.normalize("NFKC", value).lower()).strip()


def _find(title: str, seed: str) -> int:
    """Position of the seed as a word of its own: CK is not in BLACK, 得力 is not in 帅得力."""
    latin = ASCII_SEED.fullmatch(seed)
    start = title.find(seed)
    while start >= 0:
        before, after = title[max(start - 1, 0):start], title[start + len(seed):start + len(seed) + 1]
        if not (re.search(r"[a-z0-9]", before + after) if latin else re.search(r"[\u4e00-\u9fff]", before)):
            return start
        start = title.find(seed, start + 1)
    return -1


def load_brand_seeds() -> list[Seed]:
    """The dictionary, then brands already used in the market data. A disabled entry blocks its word."""
    seeds: dict[str, Seed] = {}
    blocked: set[str] = set()

    def add(text: str, brand: str) -> None:
        normalized = _normalize(text)
        compact = normalized.replace(" ", "")
        # One letter or character is no evidence of a brand.
        if len(compact) >= 2 and brand.strip() and brand.strip() not in NOT_A_BRAND and compact not in blocked:
            seeds.setdefault(compact, (normalized, compact, brand.strip()))

    dictionary = sorted(
        MarketBrandSeed.objects.values_list("source", "status", "seed_text", "canonical_brand"),
        key=lambda item: item[0] != "manual",
    )
    blocked.update(_normalize(text).replace(" ", "") for _source, status, text, _brand in dictionary if status != "enabled")
    for _source, status, text, brand in dictionary:
        if status == "enabled":
            add(text, brand)
    confirmed = MarketMasterMappingRule.objects.filter(kind__in=["brand_alias", "brand_override"], status="published")
    for brand in confirmed.order_by().values_list("target_value", flat=True).distinct():
        add(brand, brand)
    for brand in MarketRankingEntry.objects.exclude(brand="").order_by().values_list("brand", flat=True).distinct():
        add(brand, brand)
    return list(seeds.values())


def match_policy(scope: str, operation_mode: str) -> str:
    words = _normalize(f"{scope} {operation_mode}").split()
    return "title_anywhere" if "pop" in words else "title_prefix"


def match_title(title: str, seeds: list[Seed], policy: str) -> str:
    """Earliest brand in the title; of two at the same place, the longer one."""
    normalized = _normalize(title)
    compact_title = normalized.replace(" ", "")
    best: tuple[int, int, str] | None = None
    brand = ""
    for seed, compact, canonical in seeds:
        if compact not in compact_title:
            continue
        index = _find(normalized, seed)
        if index < 0 and _find(compact_title, compact) == 0:
            index = 0
        if index < 0 or (policy == "title_prefix" and index):
            continue
        key = (index, -len(compact), compact)
        if best is None or key < best:
            best, brand = key, canonical
    return brand


def resolve_brands(products: Mapping[Identity, tuple[str, str]]) -> dict[Identity, tuple[str, str]]:
    """{identity: (title, operation mode)} -> {identity: (brand, "inherited" or match policy)}."""
    result: dict[Identity, tuple[str, str]] = {}
    groups: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for category, scope, dimension, sku in products:
        groups[(category, scope, dimension)].append(sku)
    for (category, scope, dimension), skus in groups.items():
        skus.sort()
        for start in range(0, len(skus), SKU_CHUNK):
            known = MarketRankingEntry.objects.filter(
                category=category, scope=scope, ranking_dimension=dimension, sku_code__in=skus[start:start + SKU_CHUNK],
            ).exclude(brand="")
            for sku, brand in _latest_values(known, "brand", [F("period_end").desc(), F("id").desc()]).items():
                result[(category, scope, dimension, sku)] = (brand, "inherited")
    left = [identity for identity in products if identity not in result]
    seeds = load_brand_seeds() if left else []
    for identity in left:
        title, operation_mode = products[identity]
        policy = match_policy(identity[1], operation_mode)
        brand = match_title(title, seeds, policy)
        if brand:
            result[identity] = (brand, policy)
    return result


def fill_missing_brands(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Fill rows without a brand, one bounded page of products per call.

    Callers repeat with nextAfterId until it is null. Rows that have a brand are never changed.
    """
    category, after_id = payload.get("category", ""), payload.get("afterId", 0)
    if not isinstance(category, str) or len(category) > 200:
        raise MarketApiError("category 无效")
    if not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0:
        raise MarketApiError("afterId 无效")
    blank = MarketRankingEntry.objects.filter(brand="").order_by()
    if category:
        blank = blank.filter(category=category)
    page = list(
        blank.values("category", "scope", "ranking_dimension", "sku_code")
        .annotate(first=Min("id"), latest=Max("id")).filter(first__gt=after_id).order_by("first")[:MATCH_LIMIT]
    )
    titles = {
        entry_id: (title, mode) for entry_id, title, mode in MarketRankingEntry.objects.filter(
            id__in=[item["latest"] for item in page]).values_list("id", "product_name", "operation_mode")
    }
    products = {
        (item["category"], item["scope"], item["ranking_dimension"], item["sku_code"]): titles[item["latest"]]
        for item in page if item["latest"] in titles
    }
    found = resolve_brands(products)
    by_brand: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    how = {"inherited": 0, "title_prefix": 0, "title_anywhere": 0}
    for (item_category, scope, dimension, sku), (brand, reason) in found.items():
        by_brand[(item_category, scope, dimension, brand)].append(sku)
        how[reason] += 1
    changed = sum(
        MarketRankingEntry.objects.filter(
            category=item_category, scope=scope, ranking_dimension=dimension, sku_code__in=skus, brand="",
        ).update(brand=brand, updated_at=timezone.now())
        for (item_category, scope, dimension, brand), skus in sorted(by_brand.items())
    )
    result = {
        "scanned": len(page), "matchedSkuCount": len(found), "changedRows": changed,
        "remainingSkuCount": len(page) - len(found), "inherited": how["inherited"],
        "prefixMatched": how["title_prefix"], "anywhereMatched": how["title_anywhere"],
        "nextAfterId": page[-1]["first"] if len(page) == MATCH_LIMIT else None,
    }
    if changed:
        MarketMasterAuditLog.objects.create(
            actor_email=principal.email.lower(), actor_role=principal.role, action="match_market_brand_seeds",
            entity_type="market_ranking_entries", entity_id=category or "*", after_json=result,
        )
        bump_revision({"kind": "match_brand_seeds", "category": category, "changed": changed})
    return result
