"""Market benchmark groups CRUD, embedded-thumbnail Excel export, and 10:50 anomaly sentinel."""
from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
import io
import re
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo
import zipfile

from django.db import IntegrityError, transaction
from django.db.models import F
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
from .revisions import bump_revision, iso

SHANGHAI = ZoneInfo("Asia/Shanghai")
VALID_DIMENSIONS = {"SKU", "SPU"}
VALID_ROLES = {"own", "competitor"}
MAX_GROUPS_LIST = 200
MAX_MEMBERS_PER_GROUP = 50
MAX_DARK_HORSE_PER_GROUP = 5
MAX_DIGEST_CHARS = 3500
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


def _effective_price_cents(entry: MarketRankingEntry, snapshot: MarketPriceSnapshot | None) -> int | None:
    if snapshot and snapshot.confirmed_market_price_cents is not None:
        return int(snapshot.confirmed_market_price_cents)
    if snapshot and snapshot.ai_image_price_cents is not None:
        return int(snapshot.ai_image_price_cents)
    if snapshot and snapshot.source_price_cents is not None:
        return int(snapshot.source_price_cents)
    if entry.price_cents is not None:
        return int(entry.price_cents)
    if entry.price_low_cents is not None and entry.price_high_cents is not None:
        return int((entry.price_low_cents + entry.price_high_cents) // 2)
    return None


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
) -> dict[str, object]:
    rank_now = int(curr_entry.rank) if curr_entry and curr_entry.rank is not None else None
    rank_prev = int(prev_entry.rank) if prev_entry and prev_entry.rank is not None else None
    rank_change = (rank_prev - rank_now) if (rank_now is not None and rank_prev is not None) else None
    market_price = _effective_price_cents(curr_entry, curr_snap) if curr_entry else None
    image_url = curr_entry.image_url if curr_entry else ""
    cache = cache_by_url.get(image_url) if image_url else None
    return {
        "id": member.id,
        "skuCode": member.sku_code,
        "role": member.role,
        "note": member.note,
        "createdAt": iso(member.created_at),
        "productName": curr_entry.product_name if curr_entry else "",
        "brand": curr_entry.brand if curr_entry else "",
        "rank": rank_now,
        "previousRank": rank_prev,
        "rankChange": rank_change,
        "priceCents": curr_entry.price_cents if curr_entry else None,
        "marketPriceCents": market_price,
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

    serialized_members = [
        _serialize_member_with_metrics(
            m,
            curr_map.get(m.sku_code),
            prev_map.get(m.sku_code),
            snap_map.get(m.sku_code),
            caches,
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
    rank_drop_threshold = _pos_int(payload.get("rankDropThreshold"), "排名异动阈值", 10, minimum=1, maximum=200)
    price_pct = _decimal(payload.get("priceChangePctThreshold"), "价格异动百分比阈值", Decimal("10.00"), minimum=Decimal("0.01"), maximum=Decimal("500.00"))
    gmv_pct = _decimal(payload.get("gmvChangePctThreshold"), "销额异动百分比阈值", Decimal("25.00"), minimum=Decimal("0.01"), maximum=Decimal("1000.00"))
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
        "最新排名", "上期排名", "排名变化", "源表标价(元)", "主图定位价(元)",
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


def _fallback_render_digest(header: str, sections: Sequence[tuple[str, Sequence[tuple[str, Sequence[str]]]]]) -> str:
    lines = [header]
    for sec_title, groups in sections:
        if sec_title:
            lines.extend(["", sec_title])
        for grp_title, items in groups:
            item_list = list(items)
            lines.extend(["", f"**{grp_title}**（{len(item_list)} 条）"])
            for text in item_list[:20]:
                candidate = "\n".join(lines + [text[:140]])
                if len(candidate) > MAX_DIGEST_CHARS or len(candidate.encode("utf-8")) > MAX_DIGEST_BYTES:
                    break
                lines.append(text[:140])
            if len(item_list) > 20:
                lines.append(f"…另有 {len(item_list) - 20} 条")
    out = "\n".join(lines)
    while len(out) > MAX_DIGEST_CHARS or len(out.encode("utf-8")) > MAX_DIGEST_BYTES:
        out = out[: max(0, len(out) - 50)].rstrip() + "…"
    return out


def _format_anomaly_digest(as_of_date: str, anomalies: Sequence[Mapping[str, object]]) -> str:
    if not anomalies:
        return f"【市场对标哨兵 · {as_of_date}】今日全部对标组未触发价格/排名/销额/黑马异动。"
    by_kind: dict[str, list[str]] = {
        "price_change": [],
        "rank_move": [],
        "gmv_spike": [],
        "dark_horse": [],
    }
    kind_labels = {
        "price_change": "价格异动",
        "rank_move": "排名异动",
        "gmv_spike": "销额异动",
        "dark_horse": "新黑马入榜",
    }
    for a in anomalies:
        kind = str(a["kind"])
        by_kind.setdefault(kind, []).append(str(a["summary"]))
    groups = [(kind_labels.get(k, k), items) for k, items in by_kind.items() if items]
    header = f"【市场对标哨兵 · {as_of_date}】共检测 {len(anomalies)} 条异动"
    sections = [("", groups)]
    try:
        from workflow.alert_digest import render_grouped_digest

        return render_grouped_digest(
            header,
            sections,
            per_group_limit=20,
            max_chars=MAX_DIGEST_CHARS,
            max_bytes=MAX_DIGEST_BYTES,
            overflow_hint="…共 {omitted} 条已折叠，请在市场分析「竞品对比」查看完整明细。",
        )
    except ImportError:
        return _fallback_render_digest(header, sections)


def run_benchmark_anomaly_sentinel(
    *,
    as_of_date: str | None = None,
    group_ids: Sequence[int] | None = None,
) -> dict[str, object]:
    """10:50 benchmark anomaly sentinel entrypoint (callable by M9 dingtalk_schedules.py)."""
    clean_as_of = _validate_optional_as_of_date(as_of_date)
    today_sh = clean_as_of or timezone.now().astimezone(SHANGHAI).date().isoformat()
    qs = MarketBenchmarkGroup.objects.prefetch_related("members").filter(sentinel_enabled=True).order_by("id")
    if group_ids is not None:
        qs = qs.filter(id__in=list(group_ids))
    groups = list(qs[:MAX_GROUPS_LIST])

    anomalies: list[dict[str, object]] = []
    for group in groups:
        curr_period, prev_period = _latest_two_periods(group, as_of_date=clean_as_of)
        if curr_period is None or prev_period is None:
            continue
        members = list(group.members.all())
        member_skus = [m.sku_code for m in members]
        member_set = set(member_skus)

        curr_entries = _entry_map_for_period(group, curr_period)
        prev_entries = _entry_map_for_period(group, prev_period)
        curr_snaps = _snapshot_map_for_period(group, curr_period, member_skus)
        prev_snaps = _snapshot_map_for_period(group, prev_period, member_skus)

        price_thresh = float(group.price_change_pct_threshold)
        gmv_thresh = float(group.gmv_change_pct_threshold)
        rank_thresh = int(group.rank_drop_threshold)

        for member in members:
            sku = member.sku_code
            curr = curr_entries.get(sku)
            prev = prev_entries.get(sku)
            if curr is None or prev is None:
                continue
            role_tag = "自有" if member.role == "own" else "竞品"
            title = (curr.product_name or sku)[:36]

            # 1) Price change detection: within the same calendar month, compare
            # daily source entry prices directly (MarketPriceSnapshot is monthly).
            # Across different months, prefer confirmed/effective MarketPriceSnapshot.
            same_month = curr_period[1][:7] == prev_period[1][:7]
            if same_month and curr.price_cents is not None and prev.price_cents is not None:
                p_now = int(curr.price_cents)
                p_prev = int(prev.price_cents)
            else:
                p_now = _effective_price_cents(curr, curr_snaps.get(sku))
                p_prev = _effective_price_cents(prev, prev_snaps.get(sku))
            if p_now is not None and p_prev is not None and p_prev > 0:
                pct = ((p_now - p_prev) / p_prev) * 100.0
                if abs(pct) >= price_thresh:
                    anomalies.append({
                        "groupId": group.id,
                        "groupName": group.name,
                        "category": group.category,
                        "skuCode": sku,
                        "role": member.role,
                        "kind": "price_change",
                        "period": curr_period[1],
                        "previousValue": p_prev,
                        "currentValue": p_now,
                        "changePct": round(pct, 2),
                        "summary": f"[{group.name}·{role_tag}] {sku}({title}) 价格 {p_prev/100:.0f}→{p_now/100:.0f}元 ({pct:+.1f}%)",
                    })

            # 2) Rank jump/drop >= rank_drop_threshold
            if curr.rank is not None and prev.rank is not None:
                delta = int(prev.rank) - int(curr.rank)
                if abs(delta) >= rank_thresh:
                    direction = f"上升{delta}" if delta > 0 else f"下降{abs(delta)}"
                    anomalies.append({
                        "groupId": group.id,
                        "groupName": group.name,
                        "category": group.category,
                        "skuCode": sku,
                        "role": member.role,
                        "kind": "rank_move",
                        "period": curr_period[1],
                        "previousValue": int(prev.rank),
                        "currentValue": int(curr.rank),
                        "delta": delta,
                        "summary": f"[{group.name}·{role_tag}] {sku}({title}) 排名 #{prev.rank}→#{curr.rank} ({direction})",
                    })

            # 3) GMV spike / drop >= gmv_change_pct_threshold
            if prev.gmv_cents > 0:
                gmv_pct = ((curr.gmv_cents - prev.gmv_cents) / prev.gmv_cents) * 100.0
                if abs(gmv_pct) >= gmv_thresh:
                    anomalies.append({
                        "groupId": group.id,
                        "groupName": group.name,
                        "category": group.category,
                        "skuCode": sku,
                        "role": member.role,
                        "kind": "gmv_spike",
                        "period": curr_period[1],
                        "previousValue": int(prev.gmv_cents),
                        "currentValue": int(curr.gmv_cents),
                        "changePct": round(gmv_pct, 2),
                        "summary": f"[{group.name}·{role_tag}] {sku}({title}) 销额 {prev.gmv_cents/100:.0f}→{curr.gmv_cents/100:.0f}元 ({gmv_pct:+.1f}%)",
                    })

        # 4) New dark-horse entrants in same category/scope not in previous Top 50
        prev_top50 = {
            s for s, e in prev_entries.items() if e.rank is not None and int(e.rank) <= 50
        }
        dark_horses = [
            e
            for s, e in curr_entries.items()
            if s not in member_set
            and e.rank is not None
            and int(e.rank) <= 20
            and s not in prev_top50
        ]
        dark_horses.sort(key=lambda e: (int(e.rank or 9999), -int(e.gmv_cents)))
        for dh in dark_horses[:MAX_DARK_HORSE_PER_GROUP]:
            dh_title = (dh.product_name or dh.sku_code)[:36]
            anomalies.append({
                "groupId": group.id,
                "groupName": group.name,
                "category": group.category,
                "skuCode": dh.sku_code,
                "role": "dark_horse",
                "kind": "dark_horse",
                "period": curr_period[1],
                "previousValue": None,
                "currentValue": int(dh.rank or 0),
                "summary": f"[{group.name}·黑马] {dh.sku_code}({dh_title}) 新晋 Top#{dh.rank} 销额 {dh.gmv_cents/100:.0f}元",
            })

    digest = _format_anomaly_digest(today_sh, anomalies)
    return {
        "status": "ok",
        "asOfDate": today_sh,
        "groupsScanned": len(groups),
        "anomalyCount": len(anomalies),
        "anomalies": anomalies,
        "digest": digest,
        "digestChars": len(digest),
        "digestBytes": len(digest.encode("utf-8")),
    }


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
