"""Market benchmark groups CRUD, embedded-thumbnail Excel export, and the weekly competitor sentinel."""
from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import io
import re
from statistics import median
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo
import zipfile

from django.db import IntegrityError, transaction
from django.db.models import Count, F, Max, Q
from django.utils import timezone

from .errors import MarketApiError
from .models import (
    MarketBenchmarkGroup,
    MarketBenchmarkMember,
    MarketImageCache,
    MarketMasterAuditLog,
    MarketPriceSnapshot,
    MarketRankingEntry,
)
from .own_sales import owned_codes
from .revisions import bump_revision, iso

SHANGHAI = ZoneInfo("Asia/Shanghai")
VALID_DIMENSIONS = {"SKU", "SPU"}
VALID_ROLES = {"own", "competitor"}
MAX_GROUPS_LIST = 200
MAX_MEMBERS_PER_GROUP = 50
# 周比较：本期是榜单最新一天往前 7 天，上期再往前 7 天；两期各有 5 天以上才判断。
WINDOW_DAYS = 7
MIN_BOARD_DAYS = 5
MIN_MEMBER_DAYS = 5
MAX_BOARD_LAG_DAYS = 2
NEWCOMER_TOP, NEWCOMER_DAYS, PREVIOUS_TOP, MAX_NEWCOMERS = 20, 3, 50, 3
CATEGORY_MOVED = "换了类目，没比"
DEFAULT_RANK_THRESHOLD, DEFAULT_GMV_PCT = 20, Decimal("30.00")
CANDIDATE_DAYS = 21
MAX_CANDIDATES = 30
MAX_CANDIDATE_SKUS = 50
MAX_DIGEST_CHARS = 2800  # 钉钉超过 3000 字会截掉结尾。
MAX_DIGEST_BYTES = 10 * 1024
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _safe_cell(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = _ILLEGAL_XML_CHARS_RE.sub("", str(value))
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text[0] in FORMULA_PREFIXES or (stripped and stripped[0] in FORMULA_PREFIXES):
        return f"'{text}"
    return text


def _text(value: object, label: str, maximum: int, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise MarketApiError(f"{label}不能为空")
        return ""
    if not isinstance(value, str):
        raise MarketApiError(f"{label}必须是字符串")
    cleaned = value.strip()
    if (required and not cleaned) or len(cleaned) > maximum:
        raise MarketApiError(f"{label}无效或超过 {maximum} 字符")
    return cleaned


def _decimal(value: object, label: str, default: Decimal, *, minimum: Decimal, maximum: Decimal) -> Decimal:
    if value is None or value == "":
        return default
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as error:
        raise MarketApiError(f"{label}必须是合法小数") from error
    if not parsed.is_finite() or parsed < minimum or parsed > maximum:
        raise MarketApiError(f"{label}超出允许范围")
    return parsed.quantize(Decimal("0.01"))


def _pos_int(value: object, label: str, default: int, *, minimum: int = 1, maximum: int = 200) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise MarketApiError(f"{label}必须是 {minimum}~{maximum} 之间的整数")
    return value


def _normalize_members(raw_members: object) -> list[dict[str, str]]:
    if raw_members is None:
        return []
    if not isinstance(raw_members, list) or len(raw_members) > MAX_MEMBERS_PER_GROUP:
        raise MarketApiError(f"对标组成员数量不能超过 {MAX_MEMBERS_PER_GROUP} 个")
    seen: set[str] = set()
    members: list[dict[str, str]] = []
    for idx, item in enumerate(raw_members, 1):
        if not isinstance(item, Mapping):
            raise MarketApiError(f"第 {idx} 个对标组成员格式无效")
        sku_code = _text(item.get("skuCode"), f"第 {idx} 个成员 SKU 编码", 128)
        if sku_code in seen:
            raise MarketApiError(f"对标组成员 SKU {sku_code} 重复")
        seen.add(sku_code)
        role = _text(item.get("role", "competitor"), f"第 {idx} 个成员角色", 16)
        if role not in VALID_ROLES:
            raise MarketApiError("对标组成员角色只能为 own 或 competitor")
        note = _text(item.get("note", ""), f"第 {idx} 个成员备注", 500, required=False)
        members.append({"skuCode": sku_code, "role": role, "note": note})
    return members


def _price_band_queryset(qs, price_band_filter: str):
    if price_band_filter and price_band_filter != "全部":
        return qs.filter(price_band_filter=price_band_filter)
    if qs.filter(price_band_filter="全部").exists():
        return qs.filter(price_band_filter="全部")
    return qs.filter(price_band_filter="")


def _validate_optional_as_of_date(as_of_date: str | None) -> str | None:
    if as_of_date is None:
        return None
    if not isinstance(as_of_date, str):
        raise MarketApiError("asOfDate 必须是 YYYY-MM-DD 日期字符串")
    cleaned = as_of_date.strip()
    if not cleaned:
        return None
    if not _ISO_DATE_RE.fullmatch(cleaned):
        raise MarketApiError("asOfDate 必须是 YYYY-MM-DD 日期字符串")
    try:
        if datetime.strptime(cleaned, "%Y-%m-%d").strftime("%Y-%m-%d") != cleaned:
            raise ValueError
    except ValueError as err:
        raise MarketApiError("asOfDate 必须是有效的 YYYY-MM-DD 日期") from err
    return cleaned


def _latest_two_periods(
    group: MarketBenchmarkGroup,
    *,
    as_of_date: str | None = None,
) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    qs = MarketRankingEntry.objects.filter(
        category=group.category,
        scope=group.scope,
        ranking_dimension=group.ranking_dimension,
        period_start=F("period_end"),
    )
    qs = _price_band_queryset(qs, group.price_band_filter)
    if as_of_date:
        qs = qs.filter(period_end__lte=as_of_date)
    periods = list(
        qs.values_list("period_start", "period_end")
        .distinct()
        .order_by("-period_end", "-period_start")[:2]
    )
    curr = (periods[0][0], periods[0][1]) if len(periods) >= 1 else None
    prev = (periods[1][0], periods[1][1]) if len(periods) >= 2 else None
    return curr, prev


# 定位价按下面的顺序取；来源要跟着数值走，没确认的 AI 识别价可能只是定金。
PRICE_SOURCE_LABELS = {
    "manual_confirmed": "人工确认", "unconfirmed": "未确认", "ai_suggestion": "AI 识别，未确认",
    "source_table": "源表标价", "source_estimated": "源表估算价", "price_range": "价格区间中值", "missing": "",
}


def _effective_price(entry: MarketRankingEntry, snapshot: MarketPriceSnapshot | None) -> tuple[int | None, str]:
    """``(定位价, 来源)``。"""
    if snapshot and snapshot.confirmed_market_price_cents is not None:
        source = "manual_confirmed" if snapshot.confirmation_status == "confirmed" else "unconfirmed"
        return int(snapshot.confirmed_market_price_cents), source
    if snapshot and snapshot.ai_image_price_cents is not None:
        return int(snapshot.ai_image_price_cents), "ai_suggestion"
    if snapshot and snapshot.source_price_cents is not None:
        return int(snapshot.source_price_cents), "source_table"
    if entry.price_cents is not None:
        return int(entry.price_cents), "source_estimated" if entry.price_estimated else "source_table"
    if entry.price_low_cents is not None and entry.price_high_cents is not None:
        return int((entry.price_low_cents + entry.price_high_cents) // 2), "price_range"
    return None, "missing"


def _entry_map_for_period(
    group: MarketBenchmarkGroup,
    period: tuple[str, str] | None,
    sku_codes: Sequence[str] | None = None,
) -> dict[str, MarketRankingEntry]:
    if period is None:
        return {}
    qs = MarketRankingEntry.objects.filter(
        category=group.category,
        scope=group.scope,
        ranking_dimension=group.ranking_dimension,
        period_start=period[0],
        period_end=period[1],
    )
    qs = _price_band_queryset(qs, group.price_band_filter)
    if sku_codes is not None:
        if not sku_codes:
            return {}
        qs = qs.filter(sku_code__in=list(sku_codes))
    entries: dict[str, MarketRankingEntry] = {}
    for row in qs.order_by("rank", "id"):
        entries.setdefault(row.sku_code, row)
    return entries


def _snapshot_map_for_period(
    group: MarketBenchmarkGroup,
    period: tuple[str, str] | None,
    sku_codes: Sequence[str],
) -> dict[str, MarketPriceSnapshot]:
    if period is None or not sku_codes:
        return {}
    month = period[1][:7]
    rows = MarketPriceSnapshot.objects.filter(
        category=group.category,
        scope=group.scope,
        ranking_dimension=group.ranking_dimension,
        month=month,
        sku_code__in=list(sku_codes),
    )
    return {row.sku_code: row for row in rows}


def _serialize_member_with_metrics(
    member: MarketBenchmarkMember,
    curr_entry: MarketRankingEntry | None,
    prev_entry: MarketRankingEntry | None,
    curr_snap: MarketPriceSnapshot | None,
    cache_by_url: Mapping[str, MarketImageCache],
    days21: int = 0,
) -> dict[str, object]:
    rank_now = int(curr_entry.rank) if curr_entry and curr_entry.rank is not None else None
    rank_prev = int(prev_entry.rank) if prev_entry and prev_entry.rank is not None else None
    rank_change = (rank_prev - rank_now) if (rank_now is not None and rank_prev is not None) else None
    market_price, price_source = _effective_price(curr_entry, curr_snap) if curr_entry else (None, "missing")
    image_url = curr_entry.image_url if curr_entry else ""
    cache = cache_by_url.get(image_url) if image_url else None
    return {
        "id": member.id,
        "skuCode": member.sku_code,
        "role": member.role,
        "note": member.note,
        "days21": days21,
        "createdAt": iso(member.created_at),
        "productName": curr_entry.product_name if curr_entry else "",
        "brand": curr_entry.brand if curr_entry else "",
        "rank": rank_now,
        "previousRank": rank_prev,
        "rankChange": rank_change,
        "priceCents": curr_entry.price_cents if curr_entry else None,
        "marketPriceCents": market_price,
        "marketPriceSource": price_source,
        "marketPriceSourceLabel": PRICE_SOURCE_LABELS[price_source],
        "gmvCents": int(curr_entry.gmv_cents) if curr_entry else None,
        "previousGmvCents": int(prev_entry.gmv_cents) if prev_entry else None,
        "quantity": int(curr_entry.quantity) if curr_entry else None,
        "visitors": int(curr_entry.visitors) if curr_entry else None,
        "conversionBps": curr_entry.conversion_bps if curr_entry else None,
        "imageUrl": image_url,
        "imageObjectKey": cache.object_key if cache and cache.status == "ready" else "",
        "imageMimeType": cache.mime_type if cache and cache.status == "ready" else "",
        "imageSha256": cache.content_sha256 if cache and cache.status == "ready" else "",
        "productUrl": curr_entry.product_url if curr_entry else "",
    }


def _serialize_group(
    group: MarketBenchmarkGroup,
    *,
    include_metrics: bool = True,
    as_of_date: str | None = None,
) -> dict[str, object]:
    members = sorted(group.members.all(), key=lambda m: (0 if m.role == "own" else 1, m.id))
    curr_period, prev_period = _latest_two_periods(group, as_of_date=as_of_date) if include_metrics else (None, None)
    skus = [m.sku_code for m in members]
    curr_map = _entry_map_for_period(group, curr_period, skus) if include_metrics else {}
    prev_map = _entry_map_for_period(group, prev_period, skus) if include_metrics else {}
    snap_map = _snapshot_map_for_period(group, curr_period, skus) if include_metrics else {}
    urls = {e.image_url for e in curr_map.values() if e.image_url}
    caches = MarketImageCache.objects.in_bulk(urls) if urls else {}
    days21 = _board_days(group, skus, as_of_date) if include_metrics else {}

    serialized_members = [
        _serialize_member_with_metrics(
            m,
            curr_map.get(m.sku_code),
            prev_map.get(m.sku_code),
            snap_map.get(m.sku_code),
            caches,
            days21.get(m.sku_code, 0),
        )
        for m in members
    ]
    return {
        "id": group.id,
        "name": group.name,
        "category": group.category,
        "scope": group.scope,
        "rankingDimension": group.ranking_dimension,
        "priceBandFilter": group.price_band_filter,
        "ownerEmail": group.owner_email,
        "sentinelEnabled": group.sentinel_enabled,
        "rankDropThreshold": group.rank_drop_threshold,
        "priceChangePctThreshold": float(group.price_change_pct_threshold),
        "gmvChangePctThreshold": float(group.gmv_change_pct_threshold),
        "latestPeriod": {"start": curr_period[0], "end": curr_period[1]} if curr_period else None,
        "previousPeriod": {"start": prev_period[0], "end": prev_period[1]} if prev_period else None,
        "memberCount": len(members),
        "ownCount": sum(1 for m in members if m.role == "own"),
        "competitorCount": sum(1 for m in members if m.role == "competitor"),
        "members": serialized_members,
        "createdAt": iso(group.created_at),
        "updatedAt": iso(group.updated_at),
    }


def list_benchmark_groups(
    *,
    category: str = "",
    scope: str = "",
    as_of_date: str | None = None,
) -> dict[str, object]:
    clean_as_of = _validate_optional_as_of_date(as_of_date)
    qs = MarketBenchmarkGroup.objects.prefetch_related("members").all().order_by("category", "name", "id")
    if category:
        qs = qs.filter(category=category)
    if scope:
        qs = qs.filter(scope=scope)
    groups = list(qs[:MAX_GROUPS_LIST])
    return {
        "items": [_serialize_group(g, include_metrics=True, as_of_date=clean_as_of) for g in groups],
        "total": len(groups),
    }


def get_benchmark_group(group_id: int, *, as_of_date: str | None = None) -> dict[str, object]:
    clean_as_of = _validate_optional_as_of_date(as_of_date)
    group = MarketBenchmarkGroup.objects.prefetch_related("members").filter(pk=group_id).first()
    if group is None:
        raise MarketApiError("对标组不存在", code="not_found", status=404)
    return {"item": _serialize_group(group, include_metrics=True, as_of_date=clean_as_of)}


def _audit(actor_email: str, actor_role: str, action: str, entity_id: str, before: dict, after: dict) -> None:
    MarketMasterAuditLog.objects.create(
        actor_email=actor_email,
        actor_role=actor_role,
        action=action,
        entity_type="market_benchmark_group",
        entity_id=entity_id,
        before_json=before,
        after_json=after,
    )


def create_benchmark_group(payload: Mapping[str, object], actor_email: str, actor_role: str = "operator") -> dict[str, object]:
    name = _text(payload.get("name"), "对标组名称", 120)
    category = _text(payload.get("category"), "类目", 200)
    scope = _text(payload.get("scope", "pop"), "榜单范围", 100)
    ranking_dimension = _text(payload.get("rankingDimension", "SKU"), "榜单维度", 8).upper()
    if ranking_dimension not in VALID_DIMENSIONS:
        raise MarketApiError("榜单维度必须为 SKU 或 SPU")
    price_band_filter = _text(payload.get("priceBandFilter", "全部"), "价格带筛选", 120)
    sentinel_enabled = bool(payload.get("sentinelEnabled", True))
    rank_drop_threshold = _pos_int(payload.get("rankDropThreshold"), "排名异动阈值", DEFAULT_RANK_THRESHOLD, minimum=1, maximum=200)
    price_pct = _decimal(payload.get("priceChangePctThreshold"), "价格异动百分比阈值", Decimal("10.00"), minimum=Decimal("0.01"), maximum=Decimal("500.00"))
    gmv_pct = _decimal(payload.get("gmvChangePctThreshold"), "销额异动百分比阈值", DEFAULT_GMV_PCT, minimum=Decimal("0.01"), maximum=Decimal("1000.00"))
    members = _normalize_members(payload.get("members"))

    with transaction.atomic():
        try:
            group = MarketBenchmarkGroup.objects.create(
                name=name,
                category=category,
                scope=scope,
                ranking_dimension=ranking_dimension,
                price_band_filter=price_band_filter,
                owner_email=actor_email.strip().lower(),
                sentinel_enabled=sentinel_enabled,
                rank_drop_threshold=rank_drop_threshold,
                price_change_pct_threshold=price_pct,
                gmv_change_pct_threshold=gmv_pct,
            )
        except IntegrityError as error:
            raise MarketApiError(f"类目「{category}」下已存在同名对标组「{name}」", code="conflict", status=409) from error
        if members:
            MarketBenchmarkMember.objects.bulk_create(
                [
                    MarketBenchmarkMember(
                        group=group,
                        sku_code=m["skuCode"],
                        role=m["role"],
                        note=m["note"],
                    )
                    for m in members
                ]
            )
        _audit(actor_email, actor_role, "create_benchmark_group", str(group.id), {}, {"name": name, "category": category, "memberCount": len(members)})
        bump_revision({"benchmarkGroupCreated": group.id})
        group = MarketBenchmarkGroup.objects.prefetch_related("members").get(pk=group.id)
        return {"item": _serialize_group(group, include_metrics=True)}


def _assert_group_write_permission(group: MarketBenchmarkGroup, actor_email: str, actor_role: str) -> None:
    if actor_role == "admin":
        return
    owner = (group.owner_email or "").strip().lower()
    actor = (actor_email or "").strip().lower()
    if not owner or owner != actor:
        raise MarketApiError(
            "仅对标组创建人或管理员可修改或删除该对标组",
            code="access_denied",
            status=403,
        )


def update_benchmark_group(payload: Mapping[str, object], actor_email: str, actor_role: str = "operator") -> dict[str, object]:
    group_id = payload.get("id") or payload.get("groupId")
    if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id <= 0:
        raise MarketApiError("缺少有效的对标组 ID")
    with transaction.atomic():
        group = MarketBenchmarkGroup.objects.select_for_update().filter(pk=group_id).first()
        if group is None:
            raise MarketApiError("对标组不存在", code="not_found", status=404)
        _assert_group_write_permission(group, actor_email, actor_role)
        before = {
            "name": group.name,
            "category": group.category,
            "scope": group.scope,
            "sentinelEnabled": group.sentinel_enabled,
            "rankDropThreshold": group.rank_drop_threshold,
        }
        if "name" in payload:
            group.name = _text(payload.get("name"), "对标组名称", 120)
        if "category" in payload:
            group.category = _text(payload.get("category"), "类目", 200)
        if "scope" in payload:
            group.scope = _text(payload.get("scope"), "榜单范围", 100)
        if "rankingDimension" in payload:
            dim = _text(payload.get("rankingDimension"), "榜单维度", 8).upper()
            if dim not in VALID_DIMENSIONS:
                raise MarketApiError("榜单维度必须为 SKU 或 SPU")
            group.ranking_dimension = dim
        if "priceBandFilter" in payload:
            group.price_band_filter = _text(payload.get("priceBandFilter"), "价格带筛选", 120)
        if "sentinelEnabled" in payload:
            group.sentinel_enabled = bool(payload.get("sentinelEnabled"))
        if "rankDropThreshold" in payload:
            group.rank_drop_threshold = _pos_int(payload.get("rankDropThreshold"), "排名异动阈值", group.rank_drop_threshold, minimum=1, maximum=200)
        if "priceChangePctThreshold" in payload:
            group.price_change_pct_threshold = _decimal(payload.get("priceChangePctThreshold"), "价格异动百分比阈值", group.price_change_pct_threshold, minimum=Decimal("0.01"), maximum=Decimal("500.00"))
        if "gmvChangePctThreshold" in payload:
            group.gmv_change_pct_threshold = _decimal(payload.get("gmvChangePctThreshold"), "销额异动百分比阈值", group.gmv_change_pct_threshold, minimum=Decimal("0.01"), maximum=Decimal("1000.00"))
        try:
            group.save()
        except IntegrityError as error:
            raise MarketApiError(f"类目「{group.category}」下已存在同名对标组「{group.name}」", code="conflict", status=409) from error

        if "members" in payload:
            members = _normalize_members(payload.get("members"))
            MarketBenchmarkMember.objects.filter(group=group).delete()
            if members:
                MarketBenchmarkMember.objects.bulk_create(
                    [
                        MarketBenchmarkMember(
                            group=group,
                            sku_code=m["skuCode"],
                            role=m["role"],
                            note=m["note"],
                        )
                        for m in members
                    ]
                )
        _audit(actor_email, actor_role, "update_benchmark_group", str(group.id), before, {"name": group.name, "sentinelEnabled": group.sentinel_enabled})
        bump_revision({"benchmarkGroupUpdated": group.id})
        group = MarketBenchmarkGroup.objects.prefetch_related("members").get(pk=group.id)
        return {"item": _serialize_group(group, include_metrics=True)}


def delete_benchmark_group(group_id: int, actor_email: str, actor_role: str = "operator") -> dict[str, object]:
    if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id <= 0:
        raise MarketApiError("缺少有效的对标组 ID")
    with transaction.atomic():
        group = MarketBenchmarkGroup.objects.select_for_update().filter(pk=group_id).first()
        if group is None:
            raise MarketApiError("对标组不存在", code="not_found", status=404)
        _assert_group_write_permission(group, actor_email, actor_role)
        snapshot = {"id": group.id, "name": group.name, "category": group.category}
        group.delete()
        _audit(actor_email, actor_role, "delete_benchmark_group", str(group_id), snapshot, {})
        bump_revision({"benchmarkGroupDeleted": group_id})
        return {"deletedId": group_id}


def _sniff_image_ext(data: bytes) -> str | None:
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        return "jpeg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _normalize_excel_embeddable_image(data: bytes) -> tuple[bytes | None, str | None, str | None]:
    """Return (embed_bytes, excel_ext, skip_reason) ensuring ONLY Excel-native PNG/JPEG enters xl/media/."""
    ext = _sniff_image_ext(data)
    if ext == "jpeg":
        return data, "jpg", None
    if ext == "png":
        return data, "png", None
    if ext == "webp":
        try:
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(io.BytesIO(data)) as im:
                out_buf = io.BytesIO()
                im.convert("RGBA").save(out_buf, format="PNG")
                converted = out_buf.getvalue()
            if _sniff_image_ext(converted) == "png":
                return converted, "png", None
        except Exception:
            pass
        return None, None, "webp_transcode_unavailable"
    return None, None, "unsupported_image_format"


def _col_letters(col_one_based: int) -> str:
    n = col_one_based
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _build_benchmark_xlsx_bytes(
    group_data: Mapping[str, object],
    image_bytes_by_sku: Mapping[str, bytes],
) -> tuple[bytes, int, list[dict[str, str]]]:
    """Build benchmark comparison workbook with optional embedded PNG/JPEG thumbnails in col A (pure stdlib OOXML)."""
    headers = [
        "主图", "类型", "SKU编码", "商品名称", "品牌", "类目", "榜单范围", "维度",
        "最新排名", "上期排名", "排名变化", "源表标价(元)", "主图定位价(元)", "定位价来源",
        "估算销售额(元)", "成交件数", "访客数", "转化率", "备注",
    ]

    def _cell_xml(col: int, row: int, val: object) -> str:
        safe = _safe_cell(val)
        ref = f"{_col_letters(col)}{row}"
        if safe is None or safe == "":
            return f'<c r="{ref}" t="inlineStr"><is><t></t></is></c>'
        if isinstance(safe, (int, float)) and not isinstance(safe, bool):
            return f'<c r="{ref}"><v>{safe}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{xml_escape(str(safe))}</t></is></c>'

    rows_xml: list[str] = []
    title_text = f"竞品对标分析 · {group_data['name']}（{group_data['category']} / {group_data['scope']}）"
    rows_xml.append(f'<row r="1">{_cell_xml(1, 1, title_text)}</row>')
    rows_xml.append(f'<row r="2">{"".join(_cell_xml(i + 1, 2, h) for i, h in enumerate(headers))}</row>')

    media_files: dict[str, bytes] = {}
    drawing_rels: list[str] = []
    anchors: list[str] = []
    extensions: set[str] = set()
    embedded_count = 0
    skipped_images: list[dict[str, str]] = []

    members = group_data.get("members") or []
    assert isinstance(members, list)
    for idx, m in enumerate(members):
        row_num = idx + 3
        sku = str(m.get("skuCode") or "")
        role_label = "自有" if m.get("role") == "own" else "竞品"
        price_yuan = round(m["priceCents"] / 100, 2) if m.get("priceCents") is not None else "—"
        mkt_price_yuan = round(m["marketPriceCents"] / 100, 2) if m.get("marketPriceCents") is not None else "—"
        gmv_yuan = round(m["gmvCents"] / 100, 2) if m.get("gmvCents") is not None else "—"
        cvr_pct = f"{m['conversionBps'] / 100:.2f}%" if m.get("conversionBps") is not None else "—"
        rank_delta = m.get("rankChange")
        delta_str = ("+" + str(rank_delta)) if isinstance(rank_delta, int) and rank_delta > 0 else (str(rank_delta) if rank_delta is not None else "—")
        row_vals = [
            "",
            role_label,
            sku,
            m.get("productName") or "",
            m.get("brand") or "",
            group_data.get("category") or "",
            group_data.get("scope") or "",
            group_data.get("rankingDimension") or "",
            m.get("rank") if m.get("rank") is not None else "未上榜",
            m.get("previousRank") if m.get("previousRank") is not None else "—",
            delta_str,
            price_yuan,
            mkt_price_yuan,
            m.get("marketPriceSourceLabel") or "—",
            gmv_yuan,
            m.get("quantity") if m.get("quantity") is not None else "—",
            m.get("visitors") if m.get("visitors") is not None else "—",
            cvr_pct,
            m.get("note") or "",
        ]
        raw_img = image_bytes_by_sku.get(sku)
        embed_bytes, file_ext, skip_reason = (
            _normalize_excel_embeddable_image(raw_img) if raw_img else (None, None, None)
        )
        if skip_reason:
            skipped_images.append({"skuCode": sku, "reason": skip_reason})
        ht_attr = ' ht="36" customHeight="1"' if (embed_bytes and file_ext) else ""
        rows_xml.append(f'<row r="{row_num}"{ht_attr}>{"".join(_cell_xml(i + 1, row_num, v) for i, v in enumerate(row_vals))}</row>')
        if embed_bytes and file_ext:
            embedded_count += 1
            r_id = f"rId{embedded_count}"
            extensions.add(file_ext)
            media_name = f"image{embedded_count}.{file_ext}"
            media_files[f"xl/media/{media_name}"] = embed_bytes
            drawing_rels.append(
                f'<Relationship Id="{r_id}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/{media_name}"/>'
            )
            r0 = row_num - 1
            anchors.append(
                f"<xdr:twoCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{r0}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
                f"<xdr:to><xdr:col>1</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>{r0 + 1}</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:to>"
                f'<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="{embedded_count}" name="Thumb{embedded_count}"/><xdr:cNvPicPr/></xdr:nvPicPr>'
                f'<xdr:blipFill><a:blip xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" r:embed="{r_id}"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>'
                f'<xdr:spPr><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:pic><xdr:clientData/></xdr:twoCellAnchor>'
            )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        ext_defaults = "".join(
            f'<Default Extension="{e}" ContentType="image/{"jpeg" if e == "jpg" else e}"/>'
            for e in sorted(extensions)
        )
        has_drawing = embedded_count > 0
        drawing_override = (
            '<Override PartName="/xl/drawings/drawing1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>'
            if has_drawing
            else ""
        )
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f"{ext_defaults}"
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            f"{drawing_override}</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="对标组对比" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        drawing_ref = '<drawing r:id="rId1"/>' if has_drawing else ""
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheetData>{"".join(rows_xml)}</sheetData>{drawing_ref}</worksheet>',
        )
        if has_drawing:
            zf.writestr(
                "xl/worksheets/_rels/sheet1.xml.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/>'
                "</Relationships>",
            )
            zf.writestr(
                "xl/drawings/drawing1.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                f'{"".join(anchors)}</xdr:wsDr>',
            )
            zf.writestr(
                "xl/drawings/_rels/drawing1.xml.rels",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'{"".join(drawing_rels)}</Relationships>',
            )
            for media_path, img_bytes in media_files.items():
                zf.writestr(media_path, img_bytes)
    return buf.getvalue(), embedded_count, skipped_images


def export_benchmark_group_xlsx(
    group_id: int,
    *,
    image_loader: Callable[[dict[str, object]], bytes | None] | None = None,
    as_of_date: str | None = None,
) -> dict[str, object]:
    detail = get_benchmark_group(group_id, as_of_date=as_of_date)["item"]
    assert isinstance(detail, dict)
    image_bytes_by_sku: dict[str, bytes] = {}
    if image_loader is not None:
        for member in detail.get("members", []):
            if not isinstance(member, dict):
                continue
            try:
                raw = image_loader(member)
            except Exception:
                raw = None
            if isinstance(raw, (bytes, bytearray)) and raw:
                image_bytes_by_sku[str(member.get("skuCode") or "")] = bytes(raw)

    xlsx_bytes, embedded_count, skipped_images = _build_benchmark_xlsx_bytes(detail, image_bytes_by_sku)
    safe_name = re.sub(r'[\\/:*?"<>|\s]+', "_", str(detail["name"]))
    stamp = datetime.now(SHANGHAI).strftime("%Y%m%d")
    file_name = f"对标组_{safe_name}_{stamp}.xlsx"
    return {
        "fileName": file_name,
        "contentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "base64": base64.b64encode(xlsx_bytes).decode("ascii"),
        "rowCount": len(detail.get("members", [])),
        "embeddedImageCount": embedded_count,
        "skippedWebpCount": sum(1 for s in skipped_images if s.get("reason") == "webp_transcode_unavailable"),
        "skippedImages": skipped_images,
    }


def _daily_board(category: str, scope: str, ranking_dimension: str, price_band_filter: str):
    """只用单日榜。"""
    qs = MarketRankingEntry.objects.filter(
        category=category, scope=scope, ranking_dimension=ranking_dimension, period_start=F("period_end"))
    return _price_band_queryset(qs, price_band_filter)


def _group_board(group: MarketBenchmarkGroup):
    return _daily_board(group.category, group.scope, group.ranking_dimension, group.price_band_filter)


def _latest_day(board, up_to: str) -> date | None:
    value = board.filter(period_end__lte=up_to).aggregate(latest=Max("period_end"))["latest"]
    return date.fromisoformat(value) if value else None


def _window(end: date, days: int) -> tuple[str, str]:
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


def _board_days(group: MarketBenchmarkGroup, skus: Sequence[str], as_of_date: str | None) -> dict[str, int]:
    """成员在最近 21 天榜单里上榜的天数。"""
    board = _group_board(group)
    latest = _latest_day(board, as_of_date or "9999-12-31") if skus else None
    if latest is None:
        return {}
    start, end = _window(latest, CANDIDATE_DAYS)
    return dict(board.filter(period_end__gte=start, period_end__lte=end, sku_code__in=list(skus))
                .values_list("sku_code").annotate(days=Count("period_end", distinct=True)))


def _daily_rows(board, start: str, end: str, skus: Sequence[str] | None = None) -> dict[str, dict[str, dict]]:
    """``{sku: {日期: 行}}``；同一天多行时和原来一样取名次最前的那行。"""
    qs = board.filter(period_end__gte=start, period_end__lte=end)
    if skus is not None:
        qs = qs.filter(sku_code__in=list(skus))
    result: dict[str, dict[str, dict]] = {}
    for row in qs.order_by("rank", "id").values(
            "sku_code", "period_end", "rank", "gmv_cents", "product_name", "brand").iterator(chunk_size=2000):
        result.setdefault(row["sku_code"], {}).setdefault(row["period_end"], row)
    return result


def _median_rank(days: Mapping[str, dict]) -> float | None:
    ranks = [row["rank"] for row in days.values() if row["rank"] is not None]
    return float(median(ranks)) if ranks else None


def _whole(value: float) -> int:
    return int(value + 0.5)


def _identity(days: Mapping[str, dict]) -> dict[str, str]:
    row = days[max(days)] if days else {}
    return {"name": row.get("product_name") or "", "brand": row.get("brand") or ""}


def _month_day(value: str | date) -> str:
    value = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{value.month} 月 {value.day} 日"


def _period(start: str, end: str) -> str:
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    tail = f"{last.day} 日" if first.month == last.month else _month_day(last)
    return f"{_month_day(first)}–{tail}"


def _listed_elsewhere(
    group: MarketBenchmarkGroup, skus: Sequence[str], window: tuple[str, str],
) -> dict[str, set[str]]:
    """这段时间各商品在别的类目单日榜上的日期。"""
    found: dict[str, set[str]] = {}
    if skus:
        for sku, day in MarketRankingEntry.objects.filter(
            ranking_dimension=group.ranking_dimension, period_start=F("period_end"),
            period_end__gte=window[0], period_end__lte=window[1], sku_code__in=list(skus),
        ).exclude(category=group.category).values_list("sku_code", "period_end").distinct():
            found.setdefault(sku, set()).add(day)
    return found


def _moved(
    group: MarketBenchmarkGroup, skus: Sequence[str], gone: tuple[str, str], kept: tuple[str, str],
    days_here: Mapping[str, Mapping],
) -> set[str]:
    """本类目榜上缺了 ``gone`` 这一期、那一期在别的类目的商品。

    ``kept`` 期里同一天两个类目都在榜的，本来就同时挂两个类目，掉榜和新上榜照实写。
    """
    elsewhere = _listed_elsewhere(group, skus, gone)
    both = _listed_elsewhere(group, list(elsewhere), kept)
    return {sku for sku in elsewhere if not both.get(sku, set()) & set(days_here.get(sku, ()))}


def _member_verdict(group, current: dict, previous: dict) -> tuple[str, dict, str]:
    """(“up/down/dropped/entered/steady/skip”, 数字, 不能比的原因)。"""
    now_days, before_days = len(current), len(previous)
    if not now_days and before_days >= MIN_MEMBER_DAYS:
        return "dropped", {"daysBefore": before_days, "daysNow": 0}, ""
    if not before_days and now_days >= MIN_MEMBER_DAYS:
        rank = _median_rank(current)
        return "entered", {"daysBefore": 0, "daysNow": now_days,
                           "rankNow": None if rank is None else _whole(rank)}, ""
    if not now_days and not before_days:
        return "skip", {}, "两期都没上榜"
    if now_days < MIN_MEMBER_DAYS:
        return "skip", {}, f"本期只上榜 {now_days} 天" if now_days else "本期没上榜"
    if before_days < MIN_MEMBER_DAYS:
        return "skip", {}, f"上期只上榜 {before_days} 天" if before_days else "上期没上榜"
    rank_now, rank_before = _median_rank(current), _median_rank(previous)
    if rank_now is None or rank_before is None:
        return "skip", {}, "榜单没有名次"
    gmv_before = sum(row["gmv_cents"] or 0 for row in previous.values()) / before_days
    if gmv_before <= 0:
        return "skip", {}, "上期没有销额估算"
    gmv_now = sum(row["gmv_cents"] or 0 for row in current.values()) / now_days
    pct = (gmv_now - gmv_before) / gmv_before * 100
    better = rank_before - rank_now
    numbers = {"daysBefore": before_days, "daysNow": now_days, "rankNow": _whole(rank_now),
               "rankBefore": _whole(rank_before), "gmvChangePct": round(pct)}
    # 名次和销额两个都够、方向一致才算。
    threshold_rank, threshold_gmv = group.rank_drop_threshold, float(group.gmv_change_pct_threshold)
    if better >= threshold_rank and pct >= threshold_gmv:
        return "up", numbers, ""
    if better <= -threshold_rank and pct <= -threshold_gmv:
        return "down", numbers, ""
    return "steady", numbers, ""


def _compare_group(group: MarketBenchmarkGroup, today: date) -> dict[str, object]:
    members = sorted(group.members.all(), key=lambda member: (0 if member.role == "own" else 1, member.id))
    result: dict[str, object] = {
        "groupId": group.id, "name": group.name, "category": group.category, "state": "insufficient", "note": "",
        "ownSkus": [member.sku_code for member in members if member.role == "own"],
        "memberCount": len(members), "comparable": 0, "notComparable": [], "changes": [], "newcomers": [],
        "ownSteady": [], "categoryMoved": [], "current": None, "previous": None, "latestDate": None,
    }
    board = _group_board(group)
    latest = _latest_day(board, today.isoformat())
    if latest is None:
        return {**result, "note": f"类目“{group.category}”没有单日榜单"}
    result["latestDate"] = latest.isoformat()
    if (today - latest).days > MAX_BOARD_LAG_DAYS:
        return {**result, "note": f"京东榜单只到 {_month_day(latest)}"}
    current = _window(latest, WINDOW_DAYS)
    previous = _window(latest - timedelta(days=WINDOW_DAYS), WINDOW_DAYS)
    counts = [board.filter(period_end__gte=start, period_end__lte=end).values("period_end").distinct().count()
              for start, end in (current, previous)]
    for label, days in zip(("本期", "上期"), counts):
        if days < MIN_BOARD_DAYS:
            return {**result, "note": f"{label}只有 {days} 天榜单"}
    result.update(state="done", current={"start": current[0], "end": current[1], "days": counts[0]},
                  previous={"start": previous[0], "end": previous[1], "days": counts[1]})

    rows = _daily_rows(board, previous[0], current[1])
    split = {sku: ({day: row for day, row in days.items() if day >= current[0]},
                   {day: row for day, row in days.items() if day < current[0]}) for sku, days in rows.items()}
    member_skus = {member.sku_code for member in members}
    # 只有一期在本类目榜上的商品，才需要查缺的那一期是不是在别的类目。
    absent_now = [sku for sku in member_skus if not split.get(sku, ({}, {}))[0]]
    absent_before = [sku for sku in member_skus | set(split) if not split.get(sku, ({}, {}))[1]]
    moved_out = _moved(group, absent_now, current, previous, {sku: days[1] for sku, days in split.items()})
    moved_in = _moved(group, absent_before, previous, current, {sku: days[0] for sku, days in split.items()})
    for member in members:
        now, before = split.get(member.sku_code, ({}, {}))
        kind, numbers, reason = _member_verdict(group, now, before)
        identity = _identity(now or before)
        if (kind == "dropped" and member.sku_code in moved_out) or (kind == "entered" and member.sku_code in moved_in):
            kind, reason = "skip", CATEGORY_MOVED
            result["categoryMoved"].append({"skuCode": member.sku_code, **identity})
        if kind == "skip":
            result["notComparable"].append({"skuCode": member.sku_code, "reason": reason})
        elif kind == "steady":
            if member.role == "own":
                result["ownSteady"].append({"skuCode": member.sku_code, **identity})
        else:
            result["changes"].append(
                {"kind": kind, "skuCode": member.sku_code, "role": member.role, **identity, **numbers})
    result["comparable"] = len(members) - len(result["notComparable"])

    newcomers = []
    for sku, (now, before) in split.items():
        if sku in member_skus or any(row["rank"] is not None and row["rank"] <= PREVIOUS_TOP for row in before.values()):
            continue
        top = [row["rank"] for row in now.values() if row["rank"] is not None and row["rank"] <= NEWCOMER_TOP]
        if len(top) < NEWCOMER_DAYS:
            continue
        if sku in moved_in:
            result["categoryMoved"].append({"skuCode": sku, **_identity(now)})
        else:
            newcomers.append({"skuCode": sku, "bestRank": min(top), "topDays": len(top), **_identity(now)})
    newcomers.sort(key=lambda item: (item["bestRank"], -item["topDays"], item["skuCode"]))
    result["newcomers"] = newcomers[:MAX_NEWCOMERS]
    return result


def _label(item: Mapping[str, object]) -> str:
    name, brand = " ".join(str(item.get("name") or "").split()), str(item.get("brand") or "").strip()
    if not name:
        return str(item["skuCode"])
    name = name if len(name) <= 18 else name[:18] + "…"
    return f"{brand} {name}" if brand and brand not in name else name


def _change_text(change: Mapping[str, object]) -> str:
    if change["kind"] == "dropped":
        return f"上期上榜 {change['daysBefore']} 天，本期没上榜"
    if change["kind"] == "entered":
        rank = "" if change.get("rankNow") is None else f"，名次约 {change['rankNow']}"
        return f"本期上榜 {change['daysNow']} 天{rank}"
    return f"名次 {change['rankBefore']}→{change['rankNow']}，销额约 {change['gmvChangePct']:+d}%"


_HEADINGS = {"up": "变强", "down": "变弱", "entered": "新上榜", "dropped": "掉出榜单"}
_METHOD_NOTE = "名次取 7 天的中间值，销额是京东榜单的估算值，不是真实成交。价格没比：榜单不带价格。"


def _group_lines(group: Mapping[str, object], header_period: str, kept: set) -> list[str]:
    if group["state"] != "done":
        return [f"{group['name']}：这周没比，{group['note']}"]
    current = group["current"]
    lines = [f"{group['name']}（{group['memberCount']} 个商品，能比 {group['comparable']} 个）"]
    if _period(current["start"], current["end"]) != header_period:
        lines.append(f"数据是 {_period(current['start'], current['end'])}")
    if current["days"] < WINDOW_DAYS:
        lines.append(f"本期 {current['days']} 天有榜单")
    changes = [(index, change) for index, change in enumerate(group["changes"]) if (group["groupId"], index) in kept]
    for kind, heading in _HEADINGS.items():
        block = [f"· {_label(c)}：{_change_text(c)}" for _i, c in changes if c["kind"] == kind and c["role"] != "own"]
        lines += [heading, *block] if block else []
    newcomers = [item for index, item in enumerate(group["newcomers"]) if (group["groupId"], f"new{index}") in kept]
    if newcomers:
        lines += ["新冒出来的", *[f"· {_label(n)}：最高第 {n['bestRank']} 名，进前 20 共 {n['topDays']} 天"
                                 for n in newcomers]]
    own = [f"· {_label(c)}：{_HEADINGS[c['kind']]}，{_change_text(c)}" for _i, c in changes if c["role"] == "own"]
    own += [f"· {_label(item)}：没有明显变化" for item in group["ownSteady"]]
    if own:
        lines += ["我们自己", *own]
    if not (group["changes"] or group["newcomers"] or group["ownSteady"] or group["categoryMoved"]):
        lines.append("没有明显变化")
    lines += [f"· {_label(item)}：{CATEGORY_MOVED}" for item in group["categoryMoved"]]
    others = [item for item in group["notComparable"] if item["reason"] != CATEGORY_MOVED]
    if others:
        by_days = all("上榜" in item["reason"] for item in others)
        lines.append(f"没比的 {len(others)} 个：{'上榜天数不够' if by_days else '上榜天数不够或缺名次、销额'}。")
    return lines


def _fits(lines: Sequence[str]) -> bool:
    message = "\n".join(lines)
    return len(message) <= MAX_DIGEST_CHARS and len(message.encode("utf-8")) <= MAX_DIGEST_BYTES


def _capped(body: list[str], tail, hidden: int = 0) -> str:
    """放不下就从末尾按行去掉；``tail(n)`` 是结尾，写明还有几条，结尾本身不丢。"""
    body = list(body)
    headings = {*_HEADINGS.values(), "新冒出来的", "我们自己", ""}
    cut = False
    while body and not _fits(body + tail(hidden)):
        line = body.pop()
        hidden += line.startswith("· ") or "这周没比" in line
        cut = True
    while cut and body and (body[-1] in headings or (
            len(body) > 1 and body[-2] == "" and "这周没比" not in body[-1])):  # 只剩标题的组。
        body.pop()
    return "\n".join(body + tail(hidden))


def _format_weekly_digest(groups: Sequence[Mapping[str, object]]) -> str:
    if not groups:
        return "还没有开启哨兵的对标组。"
    done = [group for group in groups if group["state"] == "done"]
    if not done:
        notes = list(dict.fromkeys(group["note"] for group in groups))
        retry = "榜单补齐后可在“市场分析 → 竞品对比”点“运行哨兵预览”查看。"
        if len(notes) == 1:
            return f"【竞品周报】这周没比：{notes[0]}。{retry}"
        return _capped(["【竞品周报】这周没比：", *[f"· {group['name']}：{group['note']}" for group in groups]],
                       lambda hidden: ([f"还有 {hidden} 条，看市场分析页。"] if hidden else []) + [retry])
    # (改动幅度, 顺序键)：放不下时先去掉幅度小的。掉榜、新上榜和黑马没有百分比，按 100 算。
    entries = []
    for group in done:
        entries += [(abs(c.get("gmvChangePct", 100)), (group["groupId"], i)) for i, c in enumerate(group["changes"])]
        entries += [(100, (group["groupId"], f"new{i}")) for i in range(len(group["newcomers"]))]
    if not entries and len(done) == len(groups) and not any(group["categoryMoved"] for group in done):
        return "这周没有明显变化。"
    latest = max(done, key=lambda group: group["current"]["end"])["current"]
    header_period = _period(latest["start"], latest["end"])
    kept = {key for _size, key in entries}
    droppable = [key for _size, key in sorted(entries, key=lambda item: item[0])]

    def body() -> list[str]:
        lines = [f"【竞品周报】{header_period}，和前 7 天比"]
        for group in groups:
            lines += ["", *_group_lines(group, header_period, kept)]
        return lines

    def tail(hidden: int) -> list[str]:
        return ((["", f"还有 {hidden} 条，看市场分析页。"] if hidden else [])
                + (["", _METHOD_NOTE] if entries else []))

    while droppable and not _fits(body() + tail(len(entries) - len(kept))):
        kept.discard(droppable.pop(0))
    return _capped(body(), tail, len(entries) - len(kept))


def run_benchmark_anomaly_sentinel(
    *,
    as_of_date: str | None = None,
    group_ids: Sequence[int] | None = None,
) -> dict[str, object]:
    """开着哨兵的对标组按周比较。只读、不存历史，同一天跑几次结果一样。"""
    clean_as_of = _validate_optional_as_of_date(as_of_date)
    today = date.fromisoformat(clean_as_of) if clean_as_of else timezone.now().astimezone(SHANGHAI).date()
    qs = MarketBenchmarkGroup.objects.prefetch_related("members").filter(sentinel_enabled=True).order_by("id")
    if group_ids is not None:
        qs = qs.filter(id__in=list(group_ids))
    groups = [_compare_group(group, today) for group in qs[:MAX_GROUPS_LIST]]
    done = [group for group in groups if group["state"] == "done"]
    newest = max(done, key=lambda group: group["current"]["end"], default=None)
    digest = _format_weekly_digest(groups)
    paused = MarketBenchmarkMember.objects.filter(group__sentinel_enabled=False, role="own")
    if group_ids is not None:
        paused = paused.filter(group_id__in=list(group_ids))
    return {
        "pausedOwnSkus": sorted(set(paused.values_list("sku_code", flat=True))),
        "status": "ok",
        "asOfDate": today.isoformat(),
        "dataDate": max((group["latestDate"] for group in groups if group["latestDate"]), default=None),
        "current": newest["current"] if newest else None,
        "previous": newest["previous"] if newest else None,
        "groupsScanned": len(groups),
        "insufficientCount": len(groups) - len(done),
        "anomalyCount": sum(len(group["changes"]) + len(group["newcomers"]) for group in done),
        "groups": groups,
        "digest": digest,
        "digestChars": len(digest),
        "digestBytes": len(digest.encode("utf-8")),
    }


def list_benchmark_candidates(
    *,
    category: str,
    scope: str = "pop",
    ranking_dimension: str = "SKU",
    skus: Sequence[str] | None = None,
) -> dict[str, object]:
    """常上榜的商品（不带 ``skus``），或指定商品各上榜几天（没上过榜的记 0）。"""
    cat = _text(category, "类目", 200)
    scp = _text(scope or "pop", "榜单范围", 100)
    dim = _text(ranking_dimension or "SKU", "榜单维度", 8).upper()
    if dim not in VALID_DIMENSIONS:
        raise MarketApiError("榜单维度必须为 SKU 或 SPU")
    wanted = None
    if skus is not None:
        wanted = list(dict.fromkeys(_text(sku, "SKU 编码", 128) for sku in skus))
        if len(wanted) > MAX_CANDIDATE_SKUS:
            raise MarketApiError(f"一次最多查 {MAX_CANDIDATE_SKUS} 个 SKU")
    board = _daily_board(cat, scp, dim, "全部")
    latest = _latest_day(board, "9999-12-31")
    result: dict[str, object] = {"categoryFound": latest is not None,
                                 "latestDate": latest.isoformat() if latest else None, "items": []}
    days: dict[str, dict[str, dict]] = {}
    codes = wanted or []
    week_start = ""
    if latest is not None:
        start, end = _window(latest, CANDIDATE_DAYS)
        week_start = _window(latest, WINDOW_DAYS)[0]
        if wanted is None:
            codes = list(board.filter(period_end__gte=start, period_end__lte=end).values("sku_code").annotate(
                days21=Count("period_end", distinct=True),
                days7=Count("period_end", distinct=True, filter=Q(period_end__gte=week_start)),
            ).order_by("-days21", "-days7", "sku_code").values_list("sku_code", flat=True)[:MAX_CANDIDATES])
        days = _daily_rows(board, start, end, codes) if codes else {}
    owned = owned_codes(set(codes) if dim == "SKU" else set(), set(codes) if dim == "SPU" else set())
    items = []
    for code in codes:
        rows = days.get(code, {})
        week = {day: row for day, row in rows.items() if day >= week_start}
        rank = _median_rank(week or rows)
        items.append({"skuCode": code, **_identity(rows), "days21": len(rows), "days7": len(week),
                      "medianRank": None if rank is None else _whole(rank), "isOwnBrand": code in owned})
    if wanted is None:
        items.sort(key=lambda item: (-item["days21"], -item["days7"], item["medianRank"] or 10**9, item["skuCode"]))
    result["items"] = items
    return result


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def monthly_coverage(
    *,
    category: str,
    scope: str,
    ranking_dimension: str,
    price_band_filter: str = "全部",
    start_date: str,
    end_date: str,
) -> dict[str, object]:
    """Check whether exact calendar-month whole-board rows exist (never shadowed by daily rows)."""
    cat = _text(category, "category", 200)
    scp = _text(scope, "scope", 100)
    dim = _text(ranking_dimension, "rankingDimension", 8).upper()
    if dim not in VALID_DIMENSIONS:
        raise MarketApiError("rankingDimension 必须是 SKU 或 SPU")
    pb = _text(price_band_filter or "全部", "priceBandFilter", 120)
    s_date = _text(start_date, "startDate", 10)
    e_date = _text(end_date, "endDate", 10)
    if not _ISO_DATE_RE.fullmatch(s_date) or not _ISO_DATE_RE.fullmatch(e_date) or s_date > e_date:
        raise MarketApiError("startDate/endDate 必须是有效的 YYYY-MM-DD 日期范围")
    count = MarketRankingEntry.objects.filter(
        category=cat,
        scope=scp,
        ranking_dimension=dim,
        price_band_filter=pb,
        period_start=s_date,
        period_end=e_date,
    ).count()
    return {
        "ok": True,
        "present": count > 0,
        "rowCount": count,
        "category": cat,
        "scope": scp,
        "rankingDimension": dim,
        "priceBandFilter": pb,
        "startDate": s_date,
        "endDate": e_date,
    }
