from __future__ import annotations

import hashlib
import math
import re
import secrets
import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from sales.auth import Principal

from .errors import MarketApiError
from .models import (
    MarketImageCache,
    MarketImageCacheClaim,
    MarketImageCacheJob,
    MarketImageCacheJobItem,
    MarketImportBatch,
    MarketMasterIdentity,
    MarketMasterAuditLog,
    MarketPriceSnapshot,
    MarketRankingEntry,
)
from .revisions import bump_revision, iso


MAX_PAGE = 10_000
MAX_PAGE_SIZE = 200
MAX_FILL_PAGE_SIZE = 1_000
FILL_SKU_CHUNK = 1_000
MAX_CLAIMS = 16
HEX64 = frozenset("0123456789abcdef")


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


def _integer(value: object, label: str, fallback: int, minimum: int, maximum: int) -> int:
    if value is None:
        return fallback
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise _error(f"{label} 参数无效")
    return value


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _audit(principal: Principal, action: str, entity_id: str, before: object, after: object) -> None:
    MarketMasterAuditLog.objects.create(
        actor_email=principal.email.lower(),
        actor_role=principal.role,
        action=action,
        entity_type="market_image_cache",
        entity_id=entity_id,
        before_json=before if isinstance(before, (dict, list)) else {"value": before},
        after_json=after if isinstance(after, (dict, list)) else {"value": after},
    )


def _job_value(job: MarketImageCacheJob) -> dict[str, object]:
    counts = {
        row["status"]: row["count"]
        for row in MarketImageCacheJobItem.objects.filter(job_id=job.id)
        .values("status")
        .annotate(count=Count("id"))
    }
    total = sum(int(value) for value in counts.values())
    cached = int(counts.get("ready", 0))
    failed = int(counts.get("failed", 0))
    pending = max(0, total - cached - failed)
    return {
        "id": job.id,
        "batchId": job.batch_id,
        "status": job.status,
        "total": total,
        "discoveredCount": int(job.discovered_count),
        "discoveryComplete": bool(job.discovery_complete),
        "cached": cached,
        "failed": failed,
        "pending": pending,
        "propagationPending": int(job.propagation_pending_count),
        "processedCount": cached + failed,
        "runCount": int(job.run_count),
        "errorMessage": job.error_message,
        "createdAt": iso(job.created_at),
        "updatedAt": iso(job.updated_at),
        "completedAt": iso(job.completed_at),
    }


def get_job(params: dict[str, object]) -> dict[str, object]:
    job_id = _text(params.get("jobId", ""), "jobId", 128)
    batch_id = _text(params.get("batchId", ""), "batchId", 128)
    query = MarketImageCacheJob.objects.all()
    if job_id:
        query = query.filter(id=job_id)
    elif batch_id:
        query = query.filter(scope_key=f"batch:{batch_id}")
    else:
        query = query.filter(scope_key="global")
    job = query.first()
    if not job:
        raise _error("图片缓存任务不存在", code="not_found", status=404)
    return {"ok": True, "job": _job_value(job)}


def image_metadata(content_hash: str) -> dict[str, object]:
    normalized = content_hash.lower()
    if len(normalized) != 64 or any(char not in HEX64 for char in normalized):
        raise _error("图片内容哈希无效")
    rows = list(
        MarketImageCache.objects.filter(status="ready", content_sha256=normalized)
        .exclude(object_key="")
        .order_by("object_key")[:2]
    )
    if not rows:
        raise _error("图片缓存不存在", code="not_found", status=404)
    if len({row.object_key for row in rows}) != 1:
        raise _error("图片内容哈希对应多个对象", code="version_conflict", status=409)
    row = rows[0]
    return {
        "contentSha256": normalized,
        "objectKey": row.object_key,
        "mimeType": row.mime_type,
        "sizeBytes": int(row.size_bytes),
    }


def repair_candidates(params: dict[str, object]) -> dict[str, object]:
    page = _integer(params.get("page"), "page", 1, 1, MAX_PAGE)
    page_size = _integer(params.get("pageSize"), "pageSize", 100, 1, MAX_PAGE_SIZE)
    query = MarketRankingEntry.objects.filter(
        id__in=MarketMasterIdentity.objects.values("latest_entry_id"), image_url=""
    ).order_by("category", "scope", "ranking_dimension", "sku_code", "-period_end", "-id")
    # Keep one latest row per complete market identity.  A SKU code by itself is
    # never sufficient because it can legally exist in another scope/dimension.
    identities: dict[tuple[str, str, str, str], MarketRankingEntry] = {}
    for row in query.iterator(chunk_size=1_000):
        key = (row.category, row.scope, row.ranking_dimension, row.sku_code)
        if key not in identities:
            identities[key] = row
    values = list(identities.values())
    total = len(values)
    items = [
        {
            "category": row.category,
            "scope": row.scope,
            "rankingDimension": row.ranking_dimension,
            "skuCode": row.sku_code,
            "productName": row.product_name,
            "brand": row.brand,
            "productUrl": row.product_url,
            "periodEnd": row.period_end,
        }
        for row in values[(page - 1) * page_size : page * page_size]
    ]
    return {
        "items": items,
        "pagination": {"page": page, "pageSize": page_size, "total": total, "pageCount": max(1, math.ceil(total / page_size))},
    }


def fill_candidates(params: dict[str, object]) -> dict[str, object]:
    """SKU identities whose sku_code has no non-empty image_url in ANY row.

    Two cheap steps instead of one correlated NOT EXISTS over every ranking row:
    1) the latest row of each SKU identity (one row per identity through the
       unique master identity) whose image is empty, as narrow rows without
       raw_json;
    2) for only those sku_codes, the ones that have an image in any row, read in
       bounded IN chunks through the sku_code index.
    """
    page = _integer(params.get("page"), "page", 1, 1, MAX_PAGE)
    page_size = _integer(params.get("pageSize"), "pageSize", 100, 1, MAX_FILL_PAGE_SIZE)
    latest_empty = list(
        MarketRankingEntry.objects.filter(
            id__in=MarketMasterIdentity.objects.values("latest_entry_id"),
            image_url="",
            ranking_dimension="SKU",
        )
        .order_by("category", "scope", "ranking_dimension", "sku_code", "-period_end", "-id")
        .values("category", "scope", "ranking_dimension", "sku_code", "product_name", "brand", "product_url", "period_end")
    )
    sku_codes = sorted({row["sku_code"] for row in latest_empty})
    imaged: set[str] = set()
    for start in range(0, len(sku_codes), FILL_SKU_CHUNK):
        chunk = sku_codes[start : start + FILL_SKU_CHUNK]
        imaged.update(
            MarketRankingEntry.objects.filter(sku_code__in=chunk)
            .exclude(image_url="")
            .values_list("sku_code", flat=True)
            .distinct()
        )
    identities: dict[tuple[str, str, str, str], dict[str, object]] = {}
    for row in latest_empty:
        if row["sku_code"] in imaged:
            continue
        key = (row["category"], row["scope"], row["ranking_dimension"], row["sku_code"])
        identities.setdefault(key, row)
    values = list(identities.values())
    total = len(values)
    items = [
        {
            "category": row["category"],
            "scope": row["scope"],
            "rankingDimension": row["ranking_dimension"],
            "skuCode": row["sku_code"],
            "productName": row["product_name"],
            "brand": row["brand"],
            "productUrl": row["product_url"],
            "periodEnd": row["period_end"],
        }
        for row in values[(page - 1) * page_size : page * page_size]
    ]
    return {
        "items": items,
        "pagination": {"page": page, "pageSize": page_size, "total": total, "pageCount": max(1, math.ceil(total / page_size))},
    }


def execute_image_query(payload: dict[str, object]) -> dict[str, object]:
    operation = payload.get("operation")
    if operation == "image_cache_job" and set(payload) == {"operation", "params"} and isinstance(payload["params"], dict):
        return get_job(payload["params"])
    if operation == "image_metadata" and set(payload) == {"operation", "contentHash"}:
        return image_metadata(_text(payload.get("contentHash"), "contentHash", 64, required=True))
    if operation == "image_repair_candidates" and set(payload) == {"operation", "params"} and isinstance(payload["params"], dict):
        return repair_candidates(payload["params"])
    if operation == "image_fill_candidates" and set(payload) == {"operation", "params"} and isinstance(payload["params"], dict):
        return fill_candidates(payload["params"])
    raise _error("市场图片查询字段无效")


def _create_job(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    batch_id = _text(payload.get("batchId", ""), "batchId", 128)
    scope_key = f"batch:{batch_id}" if batch_id else "global"
    job = MarketImageCacheJob.objects.filter(scope_key=scope_key).first()
    if job is None:
        job = MarketImageCacheJob.objects.create(
            id=f"market-image-cache-{uuid.uuid4()}",
            scope_key=scope_key,
            batch_id=batch_id,
            status="queued",
            requested_by=principal.email.lower(),
        )
    elif job.status in {"failed", "completed"} and not batch_id:
        job.status = "queued"
        job.discovery_cursor = ""
        job.discovery_complete = False
        job.discovered_count = 0
        job.completed_count = 0
        job.failed_count = 0
        job.pending_count = 0
        job.propagation_pending_count = 0
        job.processed_count = 0
        job.failure_count = 0
        job.error_code = ""
        job.error_message = ""
        job.completed_at = None
        job.save()
        MarketImageCacheJobItem.objects.filter(job_id=job.id).delete()
    job.requested_by = principal.email.lower()
    job.save()
    _audit(principal, "create_market_image_cache_job", job.id, {}, {"batchId": batch_id})
    return {"ok": True, "job": _job_value(job)}


def _discover(job: MarketImageCacheJob, limit: int = 1_000) -> int:
    query = MarketRankingEntry.objects.exclude(image_url="").filter(image_url__gt=job.discovery_cursor)
    if job.batch_id:
        query = query.filter(last_import_batch_id=job.batch_id)
    urls = list(query.order_by("image_url").values_list("image_url", flat=True).distinct()[:limit])
    created = 0
    for source_url in urls:
        _, inserted = MarketImageCacheJobItem.objects.get_or_create(
            job_id=job.id,
            source_url=source_url,
        )
        created += int(inserted)
    job.discovery_cursor = urls[-1] if urls else job.discovery_cursor
    job.discovery_complete = len(urls) < limit
    job.discovered_count = F("discovered_count") + created
    job.save()
    job.refresh_from_db()
    return created


@transaction.atomic
def _claim(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    requested_job = _text(payload.get("jobId", ""), "jobId", 128)
    limit = _integer(payload.get("limit"), "limit", 8, 1, MAX_CLAIMS)
    now = timezone.now()
    MarketImageCacheClaim.objects.filter(lease_expires_at__lte=now).delete()
    jobs = MarketImageCacheJob.objects.select_for_update().filter(
        Q(status="queued")
        | Q(status="running", lease_expires_at__isnull=True)
        | Q(status="running", lease_expires_at__lte=now)
    )
    if requested_job:
        jobs = jobs.filter(id=requested_job)
    job = jobs.order_by("updated_at", "id").first()
    if not job:
        return {"job": None, "claims": []}
    if not job.discovery_complete:
        _discover(job)
    token = secrets.token_hex(32)
    token_hash = _digest(token)
    job.status = "running"
    job.lease_token_hash = token_hash
    job.lease_epoch += 1
    job.lease_expires_at = now + timedelta(minutes=2)
    job.run_count += 1
    job.started_at = job.started_at or now
    job.error_code = ""
    job.error_message = ""
    job.save()
    claims = []
    items = MarketImageCacheJobItem.objects.filter(job_id=job.id, status="queued").order_by("source_url")[:limit]
    for item in items:
        cache = MarketImageCache.objects.filter(source_url=item.source_url).first()
        if cache and cache.status == "ready" and cache.content_sha256:
            item.status = "ready"
            item.content_sha256 = cache.content_sha256
            item.completed_at = now
            item.save()
            continue
        claim_token = secrets.token_hex(32)
        attempt_count = int(cache.attempt_count) + 1 if cache else 1
        try:
            with transaction.atomic():
                MarketImageCacheClaim.objects.create(
                    source_url=item.source_url,
                    job_id=job.id,
                    claim_token_hash=_digest(claim_token),
                    job_lease_token_hash=token_hash,
                    job_epoch=job.lease_epoch,
                    attempt_count=attempt_count,
                    lease_expires_at=now + timedelta(minutes=2),
                )
        except IntegrityError:
            continue
        claims.append(
            {
                "sourceUrl": item.source_url,
                "claimToken": claim_token,
                "attemptCount": attempt_count,
            }
        )
    return {
        "job": {**_job_value(job), "leaseToken": token, "leaseEpoch": job.lease_epoch, "leaseExpiresAt": iso(job.lease_expires_at)},
        "claims": claims,
    }


@transaction.atomic
def _complete_claim(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    job_id = _text(payload.get("jobId"), "jobId", 128, required=True)
    source_url = _text(payload.get("sourceUrl"), "sourceUrl", 2_048, required=True)
    job_token = _text(payload.get("jobLeaseToken"), "jobLeaseToken", 128, required=True)
    claim_token = _text(payload.get("claimToken"), "claimToken", 128, required=True)
    epoch = _integer(payload.get("jobEpoch"), "jobEpoch", 0, 1, 2**63 - 1)
    job = MarketImageCacheJob.objects.select_for_update().filter(id=job_id).first()
    claim = MarketImageCacheClaim.objects.select_for_update().filter(source_url=source_url).first()
    if (
        not job
        or not claim
        or job.status != "running"
        or job.lease_token_hash != _digest(job_token)
        or job.lease_epoch != epoch
        or job.lease_expires_at is None
        or job.lease_expires_at <= timezone.now()
        or claim.job_id != job.id
        or claim.claim_token_hash != _digest(claim_token)
        or claim.job_lease_token_hash != job.lease_token_hash
        or claim.job_epoch != epoch
    ):
        raise _error("图片缓存 claim 所有权已失效", code="version_conflict", status=409)
    error_code = _text(payload.get("errorCode", ""), "errorCode", 64)
    if error_code:
        message = _text(payload.get("errorMessage", ""), "errorMessage", 500)
        cache, _ = MarketImageCache.objects.get_or_create(source_url=source_url)
        cache.status = "failed"
        cache.attempt_count = claim.attempt_count
        cache.error_code = error_code
        cache.error_message = message
        cache.save()
        item = MarketImageCacheJobItem.objects.get(job_id=job.id, source_url=source_url)
        item.attempt_count = claim.attempt_count
        item.error_code = error_code
        item.error_message = message
        if claim.attempt_count >= 3:
            item.status = "failed"
            item.completed_at = timezone.now()
        item.save()
        claim.delete()
        return {"ok": True, "failed": True, "terminal": item.status == "failed"}
    content_hash = _text(payload.get("contentSha256"), "contentSha256", 64, required=True).lower()
    if len(content_hash) != 64 or any(char not in HEX64 for char in content_hash):
        raise _error("图片内容哈希无效")
    object_key = _text(payload.get("objectKey"), "objectKey", 1_024, required=True)
    if not object_key.startswith(f"market-images/v1/{content_hash}."):
        raise _error("图片对象键不符合内容寻址契约")
    mime_type = _text(payload.get("mimeType"), "mimeType", 100, required=True)
    if mime_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise _error("图片 MIME 类型无效")
    size_bytes = _integer(payload.get("sizeBytes"), "sizeBytes", 0, 1, 6 * 1024 * 1024)
    cache, _ = MarketImageCache.objects.get_or_create(source_url=source_url)
    cache.status = "ready"
    cache.object_key = object_key
    cache.content_sha256 = content_hash
    cache.mime_type = mime_type
    cache.size_bytes = size_bytes
    cache.image_source = _text(payload.get("imageSource", "remote"), "imageSource", 32)
    cache.attempt_count = claim.attempt_count
    cache.error_code = ""
    cache.error_message = ""
    cache.save()
    item = MarketImageCacheJobItem.objects.get(job_id=job.id, source_url=source_url)
    item.status = "ready"
    item.content_sha256 = content_hash
    item.attempt_count = claim.attempt_count
    item.error_code = ""
    item.error_message = ""
    item.completed_at = timezone.now()
    item.save()
    MarketPriceSnapshot.objects.filter(image_url=source_url).update(image_content_sha256=content_hash, updated_at=timezone.now())
    claim.delete()
    return {"ok": True, "contentSha256": content_hash}


@transaction.atomic
def _finish(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    job_id = _text(payload.get("jobId"), "jobId", 128, required=True)
    token = _text(payload.get("jobLeaseToken"), "jobLeaseToken", 128, required=True)
    epoch = _integer(payload.get("jobEpoch"), "jobEpoch", 0, 1, 2**63 - 1)
    job = MarketImageCacheJob.objects.select_for_update().filter(id=job_id).first()
    if not job or job.lease_token_hash != _digest(token) or job.lease_epoch != epoch:
        raise _error("图片缓存任务租约已失效", code="version_conflict", status=409)
    if MarketImageCacheClaim.objects.filter(job_id=job.id, job_epoch=epoch).exists():
        raise _error("图片缓存任务仍有未完成 claim", code="conflict", status=409)
    if not job.discovery_complete:
        _discover(job)
    pending = MarketImageCacheJobItem.objects.filter(job_id=job.id, status="queued").exists()
    job.status = "queued" if pending or not job.discovery_complete else "completed"
    job.lease_token_hash = ""
    job.lease_expires_at = None
    job.next_run_at = timezone.now() + timedelta(seconds=5) if job.status == "queued" else None
    job.completed_at = timezone.now() if job.status == "completed" else None
    job.save()
    if job.status == "completed" and job.scope_key == f"{RANKING_IMAGE_SCOPE}{job.batch_id}":
        _adopt_changed_ranking_images(job.batch_id, principal)
    return {"ok": True, "job": _job_value(job)}


def _repairs(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    repairs = payload.get("repairs")
    if not isinstance(repairs, list) or len(repairs) > 1_000:
        raise _error("repairs 必须是有界数组")
    changed = 0
    with transaction.atomic():
        for value in repairs:
            if not isinstance(value, dict):
                raise _error("图片修复项无效")
            category = _text(value.get("category"), "category", 200, required=True)
            scope = _text(value.get("scope"), "scope", 200, required=True)
            dimension = _text(value.get("rankingDimension"), "rankingDimension", 8, required=True)
            if dimension not in {"SKU", "SPU"}:
                raise _error("图片修复维度无效")
            sku = _text(value.get("skuCode"), "skuCode", 200, required=True)
            image_url = _text(value.get("imageUrl"), "imageUrl", 2_048, required=True)
            if not image_url.startswith("https://"):
                raise _error("图片修复地址必须是 HTTPS")
            rows = MarketRankingEntry.objects.filter(category=category, scope=scope, ranking_dimension=dimension, sku_code=sku)
            old_urls = set(rows.values_list("image_url", flat=True))
            if old_urls - {"", image_url}:
                raise _error("商品当前图片已变化，请刷新修复清单", code="version_conflict", status=409)
            changed += rows.update(image_url=image_url, updated_at=timezone.now())
            # A changed image invalidates formal price and AI price only for the
            # exact market identity.  Classification can be reused later only
            # if it remains in the current taxonomy.
            MarketPriceSnapshot.objects.filter(category=category, scope=scope, ranking_dimension=dimension, sku_code=sku).update(
                image_url=image_url,
                image_content_sha256="",
                ai_image_price_cents=None,
                ai_price_type="",
                ai_confidence_bps=None,
                ai_reason="",
                confirmed_market_price_cents=None,
                confirmation_status="missing",
                confirmed_by="",
                confirmed_at=None,
                source_job_item_id="",
                prompt_version_id="",
                updated_at=timezone.now(),
            )
        if changed:
            _audit(principal, "apply_market_image_repairs", "batch", {}, {"changed": changed})
            bump_revision({"kind": "image_repairs", "changed": changed})
    return {"updated": changed, "queued": changed}


SNAPSHOT_IMAGE_CHUNK = 500
SNAPSHOT_CACHE_CHUNK = 500
SYNC_MAX_LIMIT = 5_000
SYNC_MAX_MONTHS = 6
SYNC_SAMPLE_SIZE = 20
SYNC_SOURCE_CHUNK = 2_000
MONTH_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

SnapshotImagePair = tuple[str, str, str, str, "str | None", str]


def _chunks(values: list, size: int):
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _snapshot_predicate(keys: list[tuple]) -> Q:
    """Exact snapshot identities (optionally one month) as a few SKU IN groups.

    Grouping by (category, scope, dimension, month) keeps the predicate small and
    lets the database use the unique identity index instead of scanning.
    """
    groups: dict[tuple, list[str]] = {}
    for category, scope, dimension, sku, month in keys:
        groups.setdefault((category, scope, dimension, month), []).append(sku)
    predicate = Q(pk__in=[])
    for (category, scope, dimension, month), skus in groups.items():
        clause = Q(category=category, scope=scope, ranking_dimension=dimension, sku_code__in=skus)
        if month is not None:
            clause &= Q(month=month)
        predicate |= clause
    return predicate


def _fill_snapshot_images(
    pairs: list[SnapshotImagePair],
    *,
    write: bool = True,
    limit: int | None = None,
) -> dict[str, object]:
    """Fill-empty-only copy of a ranking image onto price snapshots.

    pairs are (category, scope, ranking_dimension, sku_code, month | None, url);
    month None means every month of that identity.  Per matching snapshot:
    - empty image_url  -> write the URL (and the hash if its cache is ready);
    - same URL, empty hash, READY cache with a hash -> write only the hash;
    - a different non-empty URL -> counted as a conflict and left alone.
    Only image_url, image_content_sha256 and updated_at are ever written; price,
    AI and confirmation fields are never touched.  Every write is guarded by the
    values that were read, so a concurrent change turns it into a no-op.
    Snapshots that need nothing written are not plans, so a second run is a no-op.
    """
    wanted: dict[tuple, str] = {}
    for category, scope, dimension, sku, month, url in pairs:
        wanted[(category, scope, dimension, sku, month)] = url
    keys = sorted(wanted, key=lambda key: (key[0], key[1], key[2], key[3], key[4] or ""))
    snapshots: list[MarketPriceSnapshot] = []
    for chunk in _chunks(keys, SNAPSHOT_IMAGE_CHUNK):
        snapshots.extend(MarketPriceSnapshot.objects.filter(_snapshot_predicate(chunk)))
    ready: dict[str, str] = {}
    for chunk in _chunks(sorted(set(wanted.values())), SNAPSHOT_CACHE_CHUNK):
        ready.update(
            MarketImageCache.objects.filter(source_url__in=chunk, status="ready")
            .exclude(content_sha256="")
            .values_list("source_url", "content_sha256")
        )
    conflicts = 0
    hash_pending = 0
    plans: list[dict[str, object]] = []
    for snapshot in snapshots:
        identity = (snapshot.category, snapshot.scope, snapshot.ranking_dimension, snapshot.sku_code)
        pair = (*identity, snapshot.month) if (*identity, snapshot.month) in wanted else (*identity, None)
        url = wanted.get(pair)
        if url is None:
            continue
        if snapshot.image_url == "":
            kind = "filled"
        elif snapshot.image_url == url:
            kind = "hashed"
        else:
            conflicts += 1
            continue
        new_hash = snapshot.image_content_sha256 or ready.get(url, "")
        if kind == "hashed" and new_hash == snapshot.image_content_sha256:
            if not snapshot.image_content_sha256:
                hash_pending += 1
            continue
        plans.append({"snapshot": snapshot, "kind": kind, "url": url, "sha": new_hash, "pair": pair})
    plans.sort(key=lambda plan: (
        plan["snapshot"].category, plan["snapshot"].scope, plan["snapshot"].ranking_dimension,
        plan["snapshot"].sku_code, plan["snapshot"].month))
    candidates = len(plans)
    if limit is not None:
        plans = plans[:limit]
    filled = hashed = 0
    changes: list[dict[str, object]] = []
    written_pairs: dict[tuple, int] = {}
    not_ready: set[str] = set()
    samples: list[dict[str, object]] = []
    for plan in plans:
        snapshot = plan["snapshot"]
        if len(samples) < SYNC_SAMPLE_SIZE:
            samples.append({
                "category": snapshot.category, "scope": snapshot.scope, "rankingDimension": snapshot.ranking_dimension,
                "skuCode": snapshot.sku_code, "month": snapshot.month, "kind": plan["kind"],
                "imageUrl": plan["url"], "hashReady": bool(plan["sha"]),
            })
        if not write:
            continue
        updated = MarketPriceSnapshot.objects.filter(
            id=snapshot.id, image_url=snapshot.image_url, image_content_sha256=snapshot.image_content_sha256
        ).update(image_url=plan["url"], image_content_sha256=plan["sha"], updated_at=timezone.now())
        if not updated:
            continue
        changes.append({"id": snapshot.id, "imageUrl": snapshot.image_url, "imageContentSha256": snapshot.image_content_sha256})
        written_pairs[plan["pair"]] = written_pairs.get(plan["pair"], 0) + 1
        if plan["kind"] == "filled":
            filled += 1
        else:
            hashed += 1
        if not plan["sha"]:
            not_ready.add(plan["url"])
    return {
        "candidates": candidates,
        "processed": len(plans),
        "remaining": candidates - len(plans),
        "filled": filled,
        "hashed": hashed,
        "conflicts": conflicts,
        "hashPending": hash_pending,
        "notReady": sorted(not_ready),
        "changes": changes,
        "writtenPairs": written_pairs,
        "samples": samples,
    }


MAX_FILLS = 1_000


def _fill_missing_images(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Fill ONLY empty image_url values of exact market identities.

    Unlike apply_image_repairs this never overwrites a non-empty URL and never
    touches prices, AI fields or confirmation state; it only creates a cache job
    so the newly known images get downloaded.
    """
    fills = payload.get("fills")
    if not isinstance(fills, list) or not fills or len(fills) > MAX_FILLS:
        raise _error("fills 必须是 1–1000 项的数组")
    normalized: list[tuple[str, str, str, str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for value in fills:
        if not isinstance(value, dict):
            raise _error("图片补全项无效")
        category = _text(value.get("category"), "category", 200, required=True)
        scope = _text(value.get("scope"), "scope", 200, required=True)
        dimension = _text(value.get("rankingDimension"), "rankingDimension", 8, required=True)
        if dimension not in {"SKU", "SPU"}:
            raise _error("图片补全维度无效")
        sku = _text(value.get("skuCode"), "skuCode", 200, required=True)
        image_url = _text(value.get("imageUrl"), "imageUrl", 2_048, required=True)
        if not image_url.startswith("https://"):
            raise _error("图片补全地址必须是 HTTPS")
        key = (category, scope, dimension, sku)
        if key in seen:
            raise _error("图片补全批次包含重复商品身份")
        seen.add(key)
        normalized.append((*key, image_url))
    entries_filled = 0
    snapshots_filled = 0
    skipped = 0
    filled_url_set: set[str] = set()
    now = timezone.now()
    with transaction.atomic():
        entry_updates: dict[tuple[str, str, str, str], int] = {}
        for category, scope, dimension, sku, image_url in normalized:
            rows = MarketRankingEntry.objects.filter(
                category=category, scope=scope, ranking_dimension=dimension, sku_code=sku, image_url=""
            )
            entry_updates[(category, scope, dimension, sku)] = rows.update(image_url=image_url, updated_at=now)
        # Snapshots go through the shared fill-empty-only helper so a URL whose
        # cache is already ready also gets its content hash right away.
        snapshot_result = _fill_snapshot_images(
            [(category, scope, dimension, sku, None, image_url) for category, scope, dimension, sku, image_url in normalized]
        )
        written = snapshot_result["writtenPairs"]
        for category, scope, dimension, sku, image_url in normalized:
            updated = entry_updates[(category, scope, dimension, sku)]
            snapshot_updated = written.get((category, scope, dimension, sku, None), 0)
            if not updated and not snapshot_updated:
                skipped += 1
            else:
                filled_url_set.add(image_url)
            entries_filled += updated
        snapshots_filled = int(snapshot_result["filled"])
        job_id = ""
        if entries_filled or snapshots_filled:
            scope_key = f"fill:{uuid.uuid4()}"
            # Seed exactly the filled URLs and mark discovery complete so this job
            # never rescans every ranking image the way a global job does.
            filled_urls = sorted(filled_url_set)
            job = MarketImageCacheJob.objects.create(
                id=f"market-image-cache-{uuid.uuid4()}",
                scope_key=scope_key,
                batch_id="",
                status="queued",
                requested_by=principal.email.lower(),
                discovery_complete=True,
                discovered_count=len(filled_urls),
            )
            MarketImageCacheJobItem.objects.bulk_create(
                [MarketImageCacheJobItem(job_id=job.id, source_url=url) for url in filled_urls]
            )
            job_id = job.id
            _audit(
                principal,
                "fill_market_missing_images",
                job.id,
                {},
                {"identities": len(normalized), "entriesFilled": entries_filled, "snapshotsFilled": snapshots_filled},
            )
            bump_revision({"kind": "image_fill", "entriesFilled": entries_filled, "snapshotsFilled": snapshots_filled})
    return {
        "identities": len(normalized),
        "entriesFilled": entries_filled,
        "snapshotsFilled": snapshots_filled,
        "skipped": skipped,
        "jobId": job_id,
    }


# Cache jobs of images written by _apply_ranking_images; the rest of the key is the import batch.
RANKING_IMAGE_SCOPE = "ranking-images:"


def _batch_period(batch_id: str) -> dict[str, str]:
    """The single category and day an import batch covers; images are only ever written inside it."""
    batch = MarketImportBatch.objects.filter(id=batch_id, status="completed").first()
    if batch is None:
        raise _error("市场导入批次不存在", code="not_found", status=404)
    ranges = batch.scope_json.get("ranges") if isinstance(batch.scope_json, dict) else None
    if not isinstance(ranges, list) or len(ranges) != 1 or ranges[0].get("periodStart") != ranges[0].get("periodEnd"):
        raise _error("只支持单一类目、单个自然日的导入批次")
    return ranges[0]


def _apply_ranking_images(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Write one day's main images onto that day's ranking rows and that month's price snapshots.

    The caller names the import batch, and category, scope and day come from the batch itself, so
    an image can never reach another day or month. Only empty rows and empty snapshots are written
    here. A snapshot that already has another image is settled after the new one has been
    downloaded, by content (_adopt_changed_ranking_images).
    """
    if set(payload) != {"action", "batchId", "images"}:
        raise _error("当日主图参数无效")
    batch_id = _text(payload.get("batchId"), "batchId", 128, required=True)
    images = payload.get("images")
    if not isinstance(images, list) or not images or len(images) > MAX_FILLS:
        raise _error("images 必须是 1–1000 项的数组")
    wanted: dict[str, str] = {}
    for value in images:
        if not isinstance(value, dict) or set(value) != {"skuCode", "imageUrl"}:
            raise _error("当日主图项无效")
        sku = _text(value.get("skuCode"), "skuCode", 200, required=True)
        url = _text(value.get("imageUrl"), "imageUrl", 2_048, required=True)
        if not url.startswith("https://"):
            raise _error("当日主图地址必须是 HTTPS")
        if wanted.setdefault(sku, url) != url:
            raise _error("同一 SKU 出现不同的当日主图")
    period = _batch_period(batch_id)
    identity = (period["category"], period["scope"], period["rankingDimension"])
    month = period["periodEnd"][:7]
    with transaction.atomic():
        day = MarketRankingEntry.objects.filter(
            last_import_batch_id=batch_id, category=identity[0], scope=identity[1], ranking_dimension=identity[2],
            period_start=period["periodStart"], period_end=period["periodEnd"],
        )
        rows = list(day.values("id", "sku_code", "image_url"))
        now = timezone.now()
        filled: dict[str, str] = {}
        for row in rows:
            url = wanted.get(row["sku_code"])
            if url and not row["image_url"] and MarketRankingEntry.objects.filter(
                id=row["id"], image_url="",
            ).update(image_url=url, updated_at=now):
                filled[row["sku_code"]] = url
        snapshots = _fill_snapshot_images([(*identity, sku, month, url) for sku, url in sorted(filled.items())])
        if filled:
            job, created = MarketImageCacheJob.objects.get_or_create(
                scope_key=f"{RANKING_IMAGE_SCOPE}{batch_id}",
                # The batch id lets finished downloads start automatic recognition for this category.
                defaults={"id": f"market-image-cache-{uuid.uuid4()}", "batch_id": batch_id,
                          "requested_by": principal.email.lower(), "discovery_complete": True},
            )
            known = set(MarketImageCacheJobItem.objects.filter(job_id=job.id).values_list("source_url", flat=True))
            urls = sorted(set(filled.values()) - known)
            MarketImageCacheJobItem.objects.bulk_create([MarketImageCacheJobItem(job_id=job.id, source_url=url) for url in urls])
            job.discovered_count = len(known) + len(urls)
            if not created and job.status in {"completed", "failed"}:
                job.status, job.completed_at, job.next_run_at = "queued", None, None
            job.save(update_fields=["discovered_count", "status", "completed_at", "next_run_at", "updated_at"])
            _audit(principal, "apply_market_ranking_images", job.id, {}, {
                "batchId": batch_id, "entriesFilled": len(filled), "snapshotsFilled": snapshots["filled"],
            })
            bump_revision({"kind": "ranking_images", "batchId": batch_id, "entriesFilled": len(filled)})
    return {
        "rows": len(rows), "entriesFilled": len(filled), "snapshotsFilled": snapshots["filled"],
        "withImage": sum(1 for row in rows if row["image_url"] or row["sku_code"] in filled),
        "unmatchedImages": len(set(wanted) - {row["sku_code"] for row in rows}),
    }


def _adopt_changed_ranking_images(batch_id: str, principal: Principal) -> int:
    """Move this month's snapshots to the day's image when the picture itself changed.

    The same content under another address changes nothing, so a confirmed price survives. A really
    different picture resets the price evidence exactly as an import with a new image does. Only
    the newest imaged day of the month may replace an image, so a late backfill never does.
    """
    period = _batch_period(batch_id)
    scoped = dict(category=period["category"], scope=period["scope"], ranking_dimension=period["rankingDimension"])
    month = period["periodEnd"][:7]
    day = dict(MarketRankingEntry.objects.filter(
        **scoped, last_import_batch_id=batch_id, period_end=period["periodEnd"],
    ).exclude(image_url="").values_list("sku_code", "image_url"))
    if not day:
        return 0
    newer = set(MarketRankingEntry.objects.filter(
        **scoped, sku_code__in=day, period_end__gt=period["periodEnd"], period_end__lte=f"{month}-31",
    ).exclude(image_url="").values_list("sku_code", flat=True))
    snapshots = [row for row in MarketPriceSnapshot.objects.select_for_update().filter(
        **scoped, month=month, sku_code__in=set(day) - newer,
    ).exclude(image_url="") if row.image_url != day[row.sku_code]]
    hashes = dict(MarketImageCache.objects.filter(
        source_url__in={day[row.sku_code] for row in snapshots} | {row.image_url for row in snapshots}, status="ready",
    ).exclude(content_sha256="").values_list("source_url", "content_sha256"))
    before = []
    for row in snapshots:
        url = day[row.sku_code]
        new_hash, old_hash = hashes.get(url, ""), row.image_content_sha256 or hashes.get(row.image_url, "")
        # An old picture that cannot be compared never costs a confirmed price.
        if not new_hash or new_hash == old_hash or (not old_hash and row.confirmed_market_price_cents is not None):
            continue
        before.append({
            "id": row.id, "imageUrl": row.image_url, "imageContentSha256": row.image_content_sha256,
            "confirmedMarketPriceCents": row.confirmed_market_price_cents, "aiPriceType": row.ai_price_type,
            "confirmedBy": row.confirmed_by, "confirmedAt": iso(row.confirmed_at), "sourceJobItemId": row.source_job_item_id,
        })
        row.image_url, row.image_content_sha256 = url, new_hash
        row.ai_image_price_cents, row.ai_price_type, row.ai_confidence_bps, row.ai_reason = None, "", None, ""
        row.confirmed_market_price_cents, row.confirmed_by, row.confirmed_at = None, "", None
        row.source_job_item_id, row.prompt_version_id = "", ""
        row.confirmation_status = "source_table" if row.source_price_cents is not None else "missing"
        row.save()
    if before:
        _audit(principal, "adopt_changed_market_ranking_images", batch_id, {"snapshots": before}, {"changed": len(before)})
        bump_revision({"kind": "ranking_image_changes", "batchId": batch_id, "changed": len(before)})
    return len(before)


def _sync_snapshot_images_from_ranking(payload: dict[str, object], principal: Principal) -> dict[str, object]:
    """Copy same-identity, same-month ranking images onto empty price snapshots.

    Fill-empty-only (see _fill_snapshot_images): prices, AI and confirmation
    state are never touched.  Bounded by `limit` snapshots per call; callers loop
    until `remaining` is 0.  dryRun reads only.
    """
    months = payload.get("months")
    if not isinstance(months, list) or not 1 <= len(months) <= SYNC_MAX_MONTHS:
        raise _error(f"months 必须是 1–{SYNC_MAX_MONTHS} 个 YYYY-MM 月份的数组")
    for month in months:
        if not isinstance(month, str) or not MONTH_PATTERN.fullmatch(month):
            raise _error("months 必须是 YYYY-MM 格式")
    if len(set(months)) != len(months):
        raise _error("months 包含重复月份")
    dry_run = payload.get("dryRun", False)
    if not isinstance(dry_run, bool):
        raise _error("dryRun 必须是布尔值")
    limit = _integer(payload.get("limit"), "limit", SYNC_MAX_LIMIT, 1, SYNC_MAX_LIMIT)
    months = sorted(months)

    month_filter = Q(pk__in=[])
    for month in months:
        month_filter |= Q(period_end__gte=f"{month}-01", period_end__lte=f"{month}-31")
    # Newest row first, so the first URL seen for an identity+month is the one
    # that wins; a different URL in an older row of the same group is a conflict.
    source: dict[tuple[str, str, str, str, str], str] = {}
    source_conflicts: set[tuple[str, str, str, str, str]] = set()
    rows = (
        MarketRankingEntry.objects.filter(month_filter, image_url__startswith="https://")
        .order_by("-period_end", "-id")
        .values_list("category", "scope", "ranking_dimension", "sku_code", "period_end", "image_url")
    )
    for category, scope, dimension, sku, period_end, image_url in rows.iterator(chunk_size=SYNC_SOURCE_CHUNK):
        key = (category, scope, dimension, sku, period_end[:7])
        if key not in source:
            source[key] = image_url
        elif source[key] != image_url:
            source_conflicts.add(key)
    pairs = [(*key, url) for key, url in source.items() if key not in source_conflicts]

    with transaction.atomic():
        result = _fill_snapshot_images(pairs, write=not dry_run, limit=limit)
        changes = result.pop("changes")
        result.pop("writtenPairs")
        written = int(result["filled"]) + int(result["hashed"])
        job_id = ""
        if not dry_run and written:
            not_ready = list(result["notReady"])
            if not_ready:
                # Same pattern as _fill_missing_images: seed exactly these URLs and
                # skip discovery; _complete_claim writes the hash once cached.
                job = MarketImageCacheJob.objects.create(
                    id=f"market-image-cache-{uuid.uuid4()}",
                    scope_key=f"snapshot-sync:{uuid.uuid4()}",
                    batch_id="",
                    status="queued",
                    requested_by=principal.email.lower(),
                    discovery_complete=True,
                    discovered_count=len(not_ready),
                )
                MarketImageCacheJobItem.objects.bulk_create(
                    [MarketImageCacheJobItem(job_id=job.id, source_url=url) for url in not_ready]
                )
                job_id = job.id
            summary = {
                "months": months,
                "filled": result["filled"],
                "hashed": result["hashed"],
                "conflicts": result["conflicts"] + len(source_conflicts),
                "notReadyUrls": len(not_ready),
                "jobId": job_id,
            }
            _audit(
                principal,
                "sync_market_snapshot_images",
                job_id or f"snapshot-sync-{uuid.uuid4()}",
                {"snapshots": changes},
                summary,
            )
            bump_revision({"kind": "snapshot_image_sync", "filled": result["filled"], "hashed": result["hashed"]})
    result["notReadyUrls"] = len(result.pop("notReady"))
    result["conflicts"] = int(result["conflicts"]) + len(source_conflicts)
    result.update({
        "months": months,
        "dryRun": dry_run,
        "limit": limit,
        "sourceIdentities": len(source),
        "jobId": job_id,
    })
    return result


def execute_image_command(payload: dict[str, object], principal: Principal) -> object:
    action = payload.get("action")
    if action == "create_image_cache_job":
        return _create_job(payload, principal)
    if action == "claim_image_cache":
        return _claim(payload, principal)
    if action == "complete_image_cache_claim":
        return _complete_claim(payload, principal)
    if action == "finish_image_cache_job":
        return _finish(payload, principal)
    if action == "apply_image_repairs":
        return _repairs(payload, principal)
    if action == "fill_missing_images":
        return _fill_missing_images(payload, principal)
    if action == "apply_ranking_images":
        return _apply_ranking_images(payload, principal)
    if action == "sync_snapshot_images_from_ranking":
        return _sync_snapshot_images_from_ranking(payload, principal)
    raise _error("不支持的市场图片操作")
