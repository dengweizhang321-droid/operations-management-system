"""Bounded operation-specific reads for non-netshop consumers."""

from __future__ import annotations

from datetime import date
import re

from django.db.models import (
    BigIntegerField,
    Case,
    Exists,
    F,
    Max,
    OuterRef,
    Q,
    Subquery,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Coalesce

from sales.auth import Principal

from .errors import NetshopApiError
from .models import NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow


OPERATIONS = frozenset(
    {
        "row_search",
        "import_batch_search",
        "brand_options",
        "product_master_lookup",
        "market_projection_page",
        "market_projection_revision",
        "link_check_summary",
        "daily_sales_report",
    }
)
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _platform_scope(principal: Principal) -> list[str] | None:
    if principal.scope is None:
        return None
    platforms = sorted({item.strip() for item in principal.scope["platforms"] if item.strip()})
    return platforms


def _latest_rows(principal: Principal):
    from django.db import connection
    from django.db.models import F

    scope_fields = ("source", "dataset", "platform", "shop_name")
    if connection.vendor == "postgresql":
        latest_batch_ids = (
            NetshopImportBatch.objects.filter(status="completed")
            .exclude(id__startswith="excl-batch:")
            .exclude(source__in=["jd_promotion", "tmall_promotion"])
            .annotate(head_date=Coalesce("snapshot_date", "date_max", Value("")))
            .order_by(*scope_fields, "-head_date", "-completed_at", "-created_at", "-id")
            .distinct(*scope_fields)
            .values("id")
        )
        # Select heads once, then let PostgreSQL semi-join rows to that small set.
        # A scalar ORDER BY/LIMIT correlated to every fact row repeats the batch
        # lookup during both the exact count and page query, exceeding search's
        # deadline on historical imports. Match all scope fields as well as the ID
        # so malformed cross-shop/source references cannot become visible.
        head_for_row = NetshopImportBatch.objects.filter(
            id__in=Subquery(latest_batch_ids),
            id=OuterRef("last_import_batch_id"),
            **{field: OuterRef(field) for field in scope_fields},
        )
        rows = (
            NetshopRow.objects.exclude(source__in=["jd_promotion", "tmall_promotion"])
            .exclude(source_row_key__startswith="EXCL|")
            .filter(Exists(head_for_row))
        )
    else:
        latest_head = (
            NetshopImportBatch.objects.filter(
                **{field: OuterRef(field) for field in scope_fields},
                status="completed",
            )
            .exclude(id__startswith="excl-batch:")
            .exclude(source__in=["jd_promotion", "tmall_promotion"])
            .annotate(head_date=Coalesce("snapshot_date", "date_max", Value("")))
            .order_by("-head_date", "-completed_at", "-created_at", "-id")
            .values("id")[:1]
        )
        rows = (
            NetshopRow.objects.exclude(source__in=["jd_promotion", "tmall_promotion"])
            .exclude(source_row_key__startswith="EXCL|")
            .annotate(_latest_head_id=Subquery(latest_head))
            .filter(last_import_batch_id=F("_latest_head_id"))
        )
    platforms = _platform_scope(principal)
    return rows.filter(platform__in=platforms) if platforms is not None else rows


def _row_search(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    query = str(request["query"])
    rows = _latest_rows(principal).filter(
        Q(sku_id__icontains=query)
        | Q(spu_id__icontains=query)
        | Q(product_code__icontains=query)
        | Q(product_name__icontains=query)
        | Q(shop_name__icontains=query)
        | Q(platform__icontains=query)
        | Q(dataset__icontains=query)
    )
    grouped = (
        rows.values(
            "sku_id", "spu_id", "product_code", "product_name", "shop_name", "platform"
        )
        .annotate(
            dataset_value=Max("dataset"),
            latest_date=Max(
                Coalesce(
                    "business_date",
                    "snapshot_date",
                    "updated_at",
                    Value(""),
                    output_field=TextField(),
                )
            ),
        )
        .order_by("-latest_date", "sku_id", "spu_id", "product_code", "product_name")
    )
    total = grouped.count()
    offset = int(request["offset"])
    limit = int(request["limit"])
    page = list(grouped[offset : offset + limit])
    return {
        "items": [
            {
                "id": f"{row['sku_id'] or row['spu_id'] or row['product_code'] or row['product_name']}:{row['shop_name']}",
                "title": row["product_name"] or row["product_code"] or row["sku_id"] or row["spu_id"] or "未命名商品",
                "subtitle": " · ".join(
                    value
                    for value in (
                        f"SKU {row['sku_id']}" if row["sku_id"] else "",
                        f"SPU {row['spu_id']}" if row["spu_id"] else "",
                        str(row["product_code"] or ""),
                    )
                    if value
                ),
                "detail": " · ".join(
                    value
                    for value in (
                        str(row["platform"] or ""),
                        str(row["shop_name"] or ""),
                        str(row["dataset_value"] or ""),
                    )
                    if value
                ),
                "updatedAt": str(row["latest_date"] or "")[:48],
                "amountCents": None,
            }
            for row in page
        ],
        "total": total,
        "truncated": offset + len(page) < total,
    }


def _batch_search(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    query = str(request["query"])
    rows = NetshopImportBatch.objects.exclude(id__startswith="excl-batch:")
    platforms = _platform_scope(principal)
    if platforms is not None:
        rows = rows.filter(platform__in=platforms)
    if query:
        rows = rows.filter(
            Q(id__icontains=query)
            | Q(file_name__icontains=query)
            | Q(source__icontains=query)
            | Q(dataset__icontains=query)
            | Q(platform__icontains=query)
            | Q(shop_name__icontains=query)
            | Q(status__icontains=query)
        )
    rows = rows.order_by("-created_at", "-id")
    total = rows.count()
    offset = int(request["offset"])
    limit = int(request["limit"])
    page = list(rows[offset : offset + limit])
    return {
        "items": [
            {
                "id": row.id,
                "source": row.source,
                "dataset": row.dataset,
                "platform": row.platform,
                "shopName": row.shop_name,
                "fileName": row.file_name,
                "status": row.status,
                "rowCount": row.row_count,
                "createdAt": row.created_at,
                "completedAt": row.completed_at,
            }
            for row in page
        ],
        "total": total,
        "truncated": offset + len(page) < total,
    }


def _brand_options(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    query = str(request["query"])
    rows = _latest_rows(principal).filter(dataset="product_master").exclude(brand="")
    if query:
        rows = rows.filter(brand__icontains=query)
    values = list(rows.order_by("brand").values_list("brand", flat=True).distinct()[: int(request["limit"]) + 1])
    limit = int(request["limit"])
    return {"items": values[:limit], "truncated": len(values) > limit}


def _product_master_lookup(
    principal: Principal, request: dict[str, object]
) -> dict[str, object]:
    lookup_codes = list(request["lookupCodes"])
    spu_ids = list(request["spuIds"])
    rows = _latest_rows(principal).filter(
        source="jd_product_master", dataset="product_master"
    )
    filters = Q()
    if lookup_codes:
        filters |= Q(sku_id__in=lookup_codes)
        filters |= Q(**{"raw_json__商家SKU__in": lookup_codes})
    if spu_ids:
        filters |= Q(spu_id__in=spu_ids) | Q(product_code__in=spu_ids)
    if lookup_codes or spu_ids:
        rows = rows.filter(filters)
    limit = int(request["limit"])
    page = list(
        rows.order_by(
            "sku_id", "spu_id", "product_code", "platform", "shop_name", "-snapshot_date", "-id"
        )[: limit + 1]
    )
    return {
        "rows": [
            {
                "skuId": row.sku_id,
                "spuId": row.spu_id,
                "productCode": row.product_code,
                "onlineSpecCode": str(row.raw_json.get("商家SKU") or "")[:200],
                "raw": row.raw_json,
            }
            for row in page[:limit]
        ],
        "truncated": len(page) > limit,
    }


def _projection_key(kind: str, *values: object) -> str:
    import hashlib

    payload = "\x1f".join([kind, *(str(value or "") for value in values)])
    return f"{kind}:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


PROJECTION_SNAPSHOT_FAILURE_BACKOFF_SECONDS = 600


def _is_statement_timeout(error: BaseException) -> bool:
    from django.db import OperationalError

    cause = error.__cause__
    return (
        isinstance(error, OperationalError)
        and getattr(cause, "sqlstate", None) == "57014"
        and "statement timeout" in str(cause)
    )


def _projection_snapshot(
    revision: str,
    platforms: list[str] | None,
    *,
    metric_rows,
    identity_values,
    brand_values,
) -> tuple[int, list[tuple[str, str, str, str]], int]:
    """Return (metric_count, sorted identity list, brand_count) for one revision.

    The identity term is a DISTINCT over four columns of the whole
    netshop_rows table. It costs far more than the reader's statement_timeout
    allows, yet the projection sync pages through the whole projection and
    needs the same total on every page. The identity list is a constant for a
    given revision and platform scope, so compute it once (sorted in SQL, so
    the order matches PostgreSQL collation) under a wider per-statement budget
    and serve later pages by slicing the memo. The identity count is the
    length of that list, so the total can never disagree with the pages.
    """
    from django.conf import settings
    from django.core.cache import cache
    from django.db import connection, transaction

    scope = "*" if platforms is None else "\x1f".join(platforms)
    cache_key = _projection_key("market-projection-snapshot:v1", revision, scope)
    failure_key = _projection_key("market-projection-snapshot-failure:v1", scope)
    seconds = settings.NETSHOP_PROJECTION_TOTAL_CACHE_SECONDS
    if seconds > 0:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        # The failure marker is keyed by scope only: imports change the
        # revision often, and a per-revision key would bypass the backoff.
        if cache.get(failure_key) is not None:
            raise NetshopApiError(
                "网店市场投影正在等待重算，请稍后重试",
                status=503,
                code="source_not_ready",
            )

    def compute() -> tuple[int, list[tuple[str, str, str, str]], int]:
        identities = [
            tuple(item)
            for item in identity_values.order_by(
                "platform", "sku_id", "spu_id", "product_code"
            ).values_list("platform", "sku_id", "spu_id", "product_code")
        ]
        return (metric_rows.count(), identities, brand_values.count())

    # SET LOCAL needs a transaction, and only PostgreSQL has statement_timeout.
    # Inside an existing atomic block the caller already owns the budget, so
    # leave its setting alone rather than widening someone else's transaction.
    try:
        if connection.vendor != "postgresql" or connection.in_atomic_block:
            value = compute()
        else:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, true)",
                        [str(settings.NETSHOP_PROJECTION_TOTAL_TIMEOUT_MS)],
                    )
                value = compute()
    except Exception as error:
        if seconds > 0 and _is_statement_timeout(error):
            cache.set(failure_key, True, timeout=PROJECTION_SNAPSHOT_FAILURE_BACKOFF_SECONDS)
        raise
    if seconds > 0:
        cache.delete(failure_key)
    if seconds > 0:
        cache.set(cache_key, value, timeout=seconds)
    return value


def _market_projection_page(
    principal: Principal, request: dict[str, object]
) -> dict[str, object]:
    expected_revision = request["expectedRevision"]
    from .query import revision_value

    current_revision = revision_value()
    if expected_revision is not None and expected_revision != current_revision:
        raise NetshopApiError(
            "网店市场投影版本已变化，请重新同步",
            status=409,
            code="version_conflict",
        )
    platforms = _platform_scope(principal)
    metric_rows = NetshopRow.objects.filter(
        source="jd_sku_daily", dataset__in=["sku_daily", "spu_daily"]
    )
    identity_rows = NetshopRow.objects.exclude(
        source_row_key__startswith="EXCL|"
    ).exclude(
        Q(sku_id="") & Q(spu_id="") & Q(product_code="")
    )
    brand_rows = _latest_rows(principal).filter(dataset="product_master").exclude(brand="")
    if platforms is not None:
        metric_rows = metric_rows.filter(platform__in=platforms)
        identity_rows = identity_rows.filter(platform__in=platforms)

    identity_values = identity_rows.values(
        "platform", "sku_id", "spu_id", "product_code"
    ).order_by().distinct()
    brand_values = brand_rows.values("brand").order_by().distinct()
    metric_count, identity_list, brand_count = _projection_snapshot(
        current_revision,
        platforms,
        metric_rows=metric_rows,
        identity_values=identity_values,
        brand_values=brand_values,
    )
    identity_count = len(identity_list)
    total = metric_count + identity_count + brand_count
    offset = int(request["offset"])
    limit = int(request["limit"])
    remaining = limit
    rows: list[dict[str, object]] = []

    if offset < metric_count and remaining:
        # OFFSET over wide rows is too slow at the tail. Find the start key
        # with a key-only query (index-only scan on the partial index), then
        # read just the needed columns from that key onward. source_row_key
        # is unique, so ">=" boundary paging is exact.
        ordered = metric_rows.order_by("source_row_key")
        if offset:
            boundary = list(
                ordered.values_list("source_row_key", flat=True)[offset : offset + 1]
            )
        else:
            boundary = [None]
        page = []
        if boundary:
            if boundary[0] is not None:
                ordered = ordered.filter(source_row_key__gte=boundary[0])
            page = list(
                ordered.values(
                    "source_row_key", "source", "dataset", "platform", "shop_name",
                    "business_date", "sku_id", "spu_id", "product_code",
                    "transaction_amount_cents",
                )[:remaining]
            )
        for row in page:
            rows.append(
                {
                    "projectionKey": f"metric:{row['source_row_key']}",
                    "kind": "metric",
                    "source": row["source"],
                    "dataset": row["dataset"],
                    "platform": row["platform"],
                    "shopName": row["shop_name"],
                    "businessDate": row["business_date"] or "",
                    "skuId": row["sku_id"],
                    "spuId": row["spu_id"],
                    "productCode": row["product_code"],
                    "transactionAmountCents": row["transaction_amount_cents"],
                    "brand": "",
                }
            )
        remaining -= len(rows)
    identity_offset = max(0, offset - metric_count)
    if identity_offset < identity_count and remaining:
        page = identity_list[identity_offset : identity_offset + remaining]
        for platform, sku_id, spu_id, product_code in page:
            rows.append(
                {
                    "projectionKey": _projection_key(
                        "identity", platform, sku_id, spu_id, product_code
                    ),
                    "kind": "identity",
                    "source": "",
                    "dataset": "",
                    "platform": platform,
                    "shopName": "",
                    "businessDate": "",
                    "skuId": sku_id,
                    "spuId": spu_id,
                    "productCode": product_code,
                    "transactionAmountCents": 0,
                    "brand": "",
                }
            )
        remaining -= len(page)
    brand_offset = max(0, offset - metric_count - identity_count)
    if brand_offset < brand_count and remaining:
        page = list(brand_values.order_by("brand")[brand_offset : brand_offset + remaining])
        for row in page:
            rows.append(
                {
                    "projectionKey": _projection_key("brand", row["brand"]),
                    "kind": "brand",
                    "source": "",
                    "dataset": "product_master",
                    "platform": "",
                    "shopName": "",
                    "businessDate": "",
                    "skuId": "",
                    "spuId": "",
                    "productCode": "",
                    "transactionAmountCents": 0,
                    "brand": row["brand"],
                }
            )
    return {
        "rows": rows,
        "total": total,
        "truncated": offset + len(rows) < total,
    }


def _link_check_summary(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    """Return bounded SQL-DISTINCT netshop master mappings and window active rows for 00:45 link check."""
    if principal.role not in {"operator", "admin"} or principal.scope is not None:
        raise NetshopApiError("仅无数据范围限制的运营或管理员可执行断链核查聚合", status=403, code="access_denied")
    start_date = str(request["startDate"])
    end_date = str(request["endDate"])
    max_rows = 50_000

    master_sources = ["jackyun_shop_goods", "jd_product_master", "tmall_product_master"]
    ns_master_batches = list(
        NetshopImportBatch.objects.filter(source__in=master_sources, status="completed")
        .exclude(id__startswith="excl-batch:")
        .order_by("-completed_at", "-created_at", "-id")
        .values("id", "source", "dataset", "shop_name")[:2000]
    )
    latest_master_by_scope: dict[tuple[str, str, str], str] = {}
    for b in ns_master_batches:
        scope = (str(b.get("source") or ""), str(b.get("dataset") or ""), str(b.get("shop_name") or ""))
        if scope not in latest_master_by_scope and b.get("id"):
            latest_master_by_scope[scope] = str(b["id"])
    latest_master_ids = sorted(set(latest_master_by_scope.values()))

    mapped_qs = (
        NetshopRow.objects.filter(source__in=master_sources)
        .exclude(product_code="")
        .exclude(source_row_key__startswith="EXCL|")
        .exclude(last_import_batch_id__startswith="excl-batch:")
    )
    if latest_master_ids:
        mapped_qs = mapped_qs.filter(last_import_batch_id__in=latest_master_ids)
    mapped_raw = list(
        mapped_qs.values("platform", "shop_name", "warehouse_type", "sku_id", "spu_id", "product_code")
        .distinct()[: max_rows + 1]
    )
    truncated = len(mapped_raw) > max_rows
    mapped_rows = mapped_raw[:max_rows]

    target_sources = [
        "jd_sku_daily",
        "jd_promotion",
        "jd_product_master",
        "tmall_product_daily",
        "tmall_promotion",
        "tmall_product_master",
        "jackyun_shop_goods",
    ]
    completed_batches = NetshopImportBatch.objects.filter(
        id=OuterRef("last_import_batch_id"),
        source__in=target_sources,
        status="completed",
    ).exclude(id__startswith="excl-batch:")
    window_qs = (
        NetshopRow.objects.filter(source__in=target_sources)
        .filter(
            Q(business_date__gte=start_date, business_date__lte=end_date)
            | Q(business_date__isnull=True, snapshot_date__gte=start_date, snapshot_date__lte=end_date)
            | Q(business_date="", snapshot_date__gte=start_date, snapshot_date__lte=end_date)
        )
        .exclude(source_row_key__startswith="EXCL|")
        .exclude(last_import_batch_id__startswith="excl-batch:")
        .filter(Exists(completed_batches))
    )
    window_raw = list(
        window_qs.values("source", "platform", "shop_name", "product_code", "sku_id", "spu_id")
        .distinct()[: max_rows + 1]
    )
    if len(window_raw) > max_rows:
        truncated = True
    netshop_rows = window_raw[:max_rows]
    return {
        "mappedRows": mapped_rows,
        "netshopRows": netshop_rows,
        "truncated": truncated,
    }


def _daily_sales_report(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    """Return bounded SQL-aggregated promotion and visitor metrics for daily sales report."""
    if principal.role not in {"operator", "admin"} or principal.scope is not None:
        raise NetshopApiError(
            "日报网店聚合仅允许无数据范围限制的管理员或运营读取",
            status=403,
            code="access_denied",
        )
    start_s = str(request["startDate"])
    report_s = str(request["reportDate"])

    promo_daily_qs = (
        NetshopPromotionShopDaily.objects.filter(
            business_date__gte=start_s,
            business_date__lte=report_s,
        )
        .values("platform", "shop_name")
        .annotate(
            day_spend_cents=Coalesce(
                Sum(
                    Case(
                        When(business_date=report_s, then=F("spend_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            mtd_spend_cents=Coalesce(
                Sum("spend_cents"),
                Value(0),
                output_field=BigIntegerField(),
            ),
            mtd_order_cents=Coalesce(
                Sum("net_transaction_amount_cents"),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("platform", "shop_name")[:501]
    )
    promo_daily_rows = list(promo_daily_qs)

    completed_batches = NetshopImportBatch.objects.filter(
        id=OuterRef("last_import_batch_id"),
        status="completed",
    )
    promo_raw_qs = (
        NetshopRow.objects.filter(
            source__in=["jd_promotion", "tmall_promotion"],
            dataset__in=["ad", "promotion_daily"],
            business_date__gte=start_s,
            business_date__lte=report_s,
        )
        .filter(Exists(completed_batches))
        .values("platform", "shop_name")
        .annotate(
            day_spend_cents=Coalesce(
                Sum(
                    Case(
                        When(business_date=report_s, then=F("spend_cents")),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
            mtd_spend_cents=Coalesce(
                Sum("spend_cents"),
                Value(0),
                output_field=BigIntegerField(),
            ),
            mtd_order_cents=Coalesce(
                Sum("net_transaction_amount_cents"),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("platform", "shop_name")[:501]
    )
    promo_raw_rows = list(promo_raw_qs)

    non_excl_completed_batches = completed_batches.exclude(id__startswith="excl-batch:")

    tmall_visitor_rows = list(
        NetshopRow.objects.filter(
            platform="天猫",
            source="tmall_product_daily",
            dataset="spu_daily",
            business_date__gte=start_s,
            business_date__lte=report_s,
        )
        .filter(Exists(completed_batches))
        .values("platform", "shop_name", "business_date")
        .annotate(
            total_visitors=Coalesce(Sum("visitors"), Value(0), output_field=BigIntegerField()),
            total_buyers=Coalesce(Sum("transaction_customers"), Value(0), output_field=BigIntegerField()),
            real_row_count=Coalesce(
                Sum(
                    Case(
                        When(
                            ~Q(source_row_key__startswith="EXCL|")
                            & ~Q(last_import_batch_id__startswith="excl-batch:"),
                            then=Value(1),
                        ),
                        default=Value(0),
                        output_field=BigIntegerField(),
                    )
                ),
                Value(0),
                output_field=BigIntegerField(),
            ),
        )
        .order_by("platform", "shop_name", "business_date")[:5001]
    )

    jd_overview_rows = list(
        NetshopRow.objects.filter(
            platform="京东",
            source="jd_shop_overview",
            dataset="trade_overview",
            business_date__gte=start_s,
            business_date__lte=report_s,
            visitors__isnull=False,
        )
        .exclude(source_row_key__startswith="EXCL|")
        .filter(Exists(non_excl_completed_batches))
        .values("platform", "shop_name", "business_date")
        .annotate(
            total_visitors=Coalesce(Sum("visitors"), Value(0), output_field=BigIntegerField()),
            total_buyers=Coalesce(Sum("transaction_customers"), Value(0), output_field=BigIntegerField()),
        )
        .order_by("platform", "shop_name", "business_date")[:5001]
    )

    jd_excl_rows = list(
        NetshopRow.objects.filter(
            platform="京东",
            source="jd_sku_daily",
            dataset="sku_daily",
            source_row_key__startswith="EXCL|",
            business_date__gte=start_s,
            business_date__lte=report_s,
        )
        .filter(Exists(completed_batches))
        .values("platform", "shop_name", "business_date")
        .annotate(
            total_visitors=Coalesce(Sum("visitors"), Value(0), output_field=BigIntegerField()),
            total_buyers=Coalesce(Sum("transaction_customers"), Value(0), output_field=BigIntegerField()),
        )
        .order_by("platform", "shop_name", "business_date")[:5001]
    )

    visitor_daily_all: list[dict[str, object]] = [
        {
            "kind": "tmall_spu",
            "platform": str(row.get("platform") or ""),
            "shopName": str(row.get("shop_name") or ""),
            "businessDate": str(row.get("business_date") or ""),
            "visitors": int(row.get("total_visitors") or 0),
            "buyers": int(row.get("total_buyers") or 0),
            "hasRealDay": int(row.get("real_row_count") or 0) > 0,
        }
        for row in tmall_visitor_rows
    ]
    visitor_daily_all.extend(
        {
            "kind": "jd_overview",
            "platform": str(row.get("platform") or ""),
            "shopName": str(row.get("shop_name") or ""),
            "businessDate": str(row.get("business_date") or ""),
            "visitors": int(row.get("total_visitors") or 0),
            "buyers": int(row.get("total_buyers") or 0),
            "hasRealDay": True,
        }
        for row in jd_overview_rows
    )
    visitor_daily_all.extend(
        {
            "kind": "jd_excl",
            "platform": str(row.get("platform") or ""),
            "shopName": str(row.get("shop_name") or ""),
            "businessDate": str(row.get("business_date") or ""),
            "visitors": int(row.get("total_visitors") or 0),
            "buyers": int(row.get("total_buyers") or 0),
            "hasRealDay": False,
        }
        for row in jd_excl_rows
    )

    truncated = (
        len(promo_daily_rows) > 500
        or len(promo_raw_rows) > 500
        or len(visitor_daily_all) > 5000
    )
    if truncated:
        return {
            "promotionDaily": [],
            "promotionRaw": [],
            "visitorDaily": [],
            "truncated": True,
        }
    return {
        "promotionDaily": [
            {
                "platform": str(row.get("platform") or ""),
                "shopName": str(row.get("shop_name") or ""),
                "daySpendCents": int(row.get("day_spend_cents") or 0),
                "mtdSpendCents": int(row.get("mtd_spend_cents") or 0),
                "mtdOrderCents": int(row.get("mtd_order_cents") or 0),
            }
            for row in promo_daily_rows[:500]
        ],
        "promotionRaw": [
            {
                "platform": str(row.get("platform") or ""),
                "shopName": str(row.get("shop_name") or ""),
                "daySpendCents": int(row.get("day_spend_cents") or 0),
                "mtdSpendCents": int(row.get("mtd_spend_cents") or 0),
                "mtdOrderCents": int(row.get("mtd_order_cents") or 0),
            }
            for row in promo_raw_rows[:500]
        ],
        "visitorDaily": visitor_daily_all[:5000],
        "truncated": truncated,
    }


def execute_consumer_query(principal: Principal, request: dict[str, object]) -> dict[str, object]:
    operation = str(request["operation"])
    if operation == "row_search":
        return _row_search(principal, request)
    if operation == "import_batch_search":
        if principal.role not in {"operator", "admin"}:
            raise NetshopApiError("当前角色无权读取网店导入批次", status=403, code="access_denied")
        return _batch_search(principal, request)
    if operation == "product_master_lookup":
        return _product_master_lookup(principal, request)
    if operation == "market_projection_revision":
        from .query import revision_value

        return {"revision": revision_value()}
    if operation == "market_projection_page":
        return _market_projection_page(principal, request)
    if operation == "link_check_summary":
        return _link_check_summary(principal, request)
    if operation == "daily_sales_report":
        return _daily_sales_report(principal, request)
    return _brand_options(principal, request)


def validate_consumer_request(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict) or payload.get("operation") not in OPERATIONS:
        raise NetshopApiError("网店消费查询操作无效")
    operation = str(payload["operation"])
    if operation == "market_projection_revision":
        expected = {"operation"}
    elif operation == "market_projection_page":
        expected = {"operation", "offset", "limit", "expectedRevision"}
    elif operation == "product_master_lookup":
        expected = {"operation", "lookupCodes", "spuIds", "limit"}
    elif operation == "brand_options":
        expected = {"operation", "query", "limit"}
    elif operation == "link_check_summary":
        expected = {"operation", "startDate", "endDate"}
    elif operation == "daily_sales_report":
        expected = {"operation", "startDate", "reportDate"}
    else:
        expected = {"operation", "query", "offset", "limit"}
    if set(payload) != expected:
        raise NetshopApiError("网店消费查询字段与契约不一致")
    if operation == "daily_sales_report":
        start_s = payload.get("startDate")
        report_s = payload.get("reportDate")
        if (
            not isinstance(start_s, str)
            or not isinstance(report_s, str)
            or not ISO_DATE_RE.fullmatch(start_s)
            or not ISO_DATE_RE.fullmatch(report_s)
        ):
            raise NetshopApiError("日报网店聚合日期必须是 YYYY-MM-DD 格式")
        try:
            s_d = date.fromisoformat(start_s)
            r_d = date.fromisoformat(report_s)
        except ValueError as err:
            raise NetshopApiError("日报网店聚合日期无效") from err
        if s_d > r_d or (r_d - s_d).days > 45:
            raise NetshopApiError("日报网店聚合日期要求 startDate <= reportDate 且跨度不超过 45 天")
        return {"operation": operation, "startDate": start_s, "reportDate": report_s}
    if operation == "link_check_summary":
        from datetime import date as _date

        start_s = payload.get("startDate")
        end_s = payload.get("endDate")
        if not isinstance(start_s, str) or not isinstance(end_s, str):
            raise NetshopApiError("网店断链核查日期范围无效")
        try:
            s_d = _date.fromisoformat(start_s)
            e_d = _date.fromisoformat(end_s)
        except ValueError as err:
            raise NetshopApiError("网店断链核查日期格式无效") from err
        if s_d > e_d or (e_d - s_d).days > 120:
            raise NetshopApiError("网店断链核查日期跨度无效")
        return {"operation": operation, "startDate": start_s, "endDate": end_s}
    if operation == "market_projection_revision":
        return {"operation": operation}
    if operation == "market_projection_page":
        expected_revision = payload.get("expectedRevision")
        if expected_revision is not None and (
            not isinstance(expected_revision, str)
            or len(expected_revision) > 96
            or not expected_revision
        ):
            raise NetshopApiError("网店市场投影 expectedRevision 无效")
        offset = payload.get("offset")
        limit = payload.get("limit")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 1_000_000:
            raise NetshopApiError("网店市场投影 offset 无效")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise NetshopApiError("网店市场投影 limit 无效")
        return {
            "operation": operation,
            "offset": offset,
            "limit": limit,
            "expectedRevision": expected_revision,
        }
    if operation == "product_master_lookup":
        result: dict[str, object] = {"operation": operation}
        for field in ("lookupCodes", "spuIds"):
            values = payload.get(field)
            if (
                not isinstance(values, list)
                or len(values) > 5_000
                or any(
                    not isinstance(value, str)
                    or not value.strip()
                    or len(value.strip()) > 200
                    for value in values
                )
            ):
                raise NetshopApiError(f"网店消费查询 {field} 无效")
            result[field] = list(dict.fromkeys(value.strip() for value in values))
        limit = payload.get("limit")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10_000:
            raise NetshopApiError("网店消费查询 limit 无效")
        result["limit"] = limit
        return result
    query = payload.get("query")
    if not isinstance(query, str) or len(query.strip()) > 80:
        raise NetshopApiError("网店消费查询词无效")
    query = query.strip()
    if operation == "row_search" and len(query) < 2:
        raise NetshopApiError("网店商品搜索至少需要 2 个字符")
    limit = payload.get("limit")
    maximum = 500 if operation == "brand_options" else 100
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= maximum:
        raise NetshopApiError("网店消费查询 limit 无效")
    result: dict[str, object] = {"operation": operation, "query": query, "limit": limit}
    if operation != "brand_options":
        offset = payload.get("offset")
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 80_000:
            raise NetshopApiError("网店消费查询 offset 无效")
        result["offset"] = offset
    return result
