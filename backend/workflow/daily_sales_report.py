from __future__ import annotations

import base64
import calendar
import http.client
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import hmac
import html
import json
import logging
import os
from pathlib import Path
import time as pytime
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import ProgrammingError
from django.db.models import Exists, OuterRef, Sum
from django.utils import timezone

from finance.models import FinanceTarget
from netshop.models import NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow
from netshop.sales_client import CONTROLLED_JD_ALIASES
from sales.models import SalesImportBatch, SalesOrderLine

from . import autoimport
from .automation_models import AutomationLogicalRun, AutomationModuleResult
from .weekly_report_image import (
    FONT_STACK,
    build_sparkline_svg,
    render_html_to_png_bytes,
)


logger = logging.getLogger(__name__)

BEIJING = ZoneInfo("Asia/Shanghai")
DEFAULT_DEADLINE_TIME = time(12, 30)
ZERO = Decimal("0")
NA = "/"

SOURCE_MODULES: dict[str, str] = {
    "jackyun": "吉客云 ERP 销售明细",
    "trade_summary": "京东商智·交易概况",
    "jzt": "京准通·推广报表",
    "alimama_report": "阿里妈妈·推广报表",
}

COLUMNS: tuple[tuple[str, float], ...] = (
    ("店铺名称", 2.30),
    ("店长", 0.78),
    ("月度GMV\n目标", 1.25),
    ("品类", 1.15),
    ("月累计销量\n/件", 1.05),
    ("月累计净销额\n(不含配件)", 1.20),
    ("月累计\n毛利率", 1.05),
    ("任务完成\n进度", 1.00),
    ("理论时间\n完成率", 1.00),
    ("当天销量\n/件", 1.00),
    ("当天净销额\n(不含配件)", 1.15),
    ("当天件单价\n/元", 1.05),
    ("当天推广\n费用", 1.10),
    ("月推广费用\n汇总", 1.10),
    ("月累计推广\n费用占比", 1.10),
    ("月实际\n推广ROI", 1.05),
    ("月预算\n推广费率", 1.05),
    ("销售趋势图", 2.10),
)

SHOP_COLORS = {
    "header": "#BDD7EE",
    "grid": "#7F7F7F",
    "total_row": "#FFFF00",
    "total_light": "#FFF6B0",
    "col_manager": "#FCE4D6",
    "text": "#000000",
    "neg": "#C00000",
    "muted": "#808080",
    "trend": "#4472C4",
    "white": "#FFFFFF",
    "shop_default": "#FFF2CC",
    "shop_by_platform": {
        "京东": "#FCE4A6",
        "京东自营": "#FCE4A6",
        "京东POP": "#FCE4A6",
        "天猫": "#F4CCCC",
        "拼多多": "#C6E0B4",
        "抖店": "#C6E0B4",
        "微信小店": "#C6E0B4",
    },
}

_PLATFORM_SORT_ORDER = {
    "京东": 0,
    "京东自营": 0,
    "京东POP": 0,
    "天猫": 1,
    "拼多多": 2,
    "抖店": 3,
    "微信小店": 4,
}


def _as_date(value: date | datetime | str | None) -> date:
    if value is None:
        return datetime.now(BEIJING).date() - timedelta(days=1)
    if isinstance(value, datetime):
        return value.astimezone(BEIJING).date() if timezone.is_aware(value) else value.date()
    if isinstance(value, str):
        return date.fromisoformat(value.strip()[:10])
    return value


def _as_beijing_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(BEIJING)
    if timezone.is_aware(now):
        return now.astimezone(BEIJING)
    return now.replace(tzinfo=BEIJING)


def _ratio(num: float | Decimal | int | None, den: float | Decimal | int | None) -> float | None:
    if num is None or den in (None, 0, ZERO):
        return None
    den_dec = Decimal(str(den))
    if den_dec == ZERO:
        return None
    return float(Decimal(str(num)) / den_dec)


def _round_opt(value: float | None, ndigits: int = 2) -> float | None:
    return None if value is None else round(float(value), ndigits)


def shop_face(shop: str, platform: str) -> str:
    by_platform = SHOP_COLORS["shop_by_platform"]
    if platform and platform in by_platform:
        return by_platform[platform]
    for sep in ("-", "－", "：", ":"):
        if sep in shop:
            head = shop.split(sep, 1)[0]
            if head in by_platform:
                return by_platform[head]
            break
    if platform:
        for key, color in by_platform.items():
            if key in platform or platform in key:
                return color
    return SHOP_COLORS["shop_default"]


def _ad_source(platform: str, has_source: bool) -> str:
    if not has_source:
        return "none"
    if "天猫" in (platform or ""):
        return "tmall"
    if "京东" in (platform or ""):
        return "jd"
    return "other"


def _is_split_workflow_role() -> bool:
    return getattr(settings, "DJANGO_PROCESS_ROLE", "development") in {
        "workflow_reader",
        "workflow_writer",
    }


def _loopback_base_url(env_var: str, default_url: str, label: str) -> str:
    raw = (os.getenv(env_var, "").strip() or default_url).rstrip("/")
    parsed = urllib.parse.urlsplit(raw)
    if (
        parsed.scheme != "http"
        or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(f"{label}地址仅允许本机回环 HTTP 地址")
    return raw


def _sales_reader_base() -> str:
    return _loopback_base_url("TERUISI_DJANGO_SALES_READER_BASE_URL", "http://127.0.0.1:8001", "销售读取服务")


def _finance_reader_base() -> str:
    return _loopback_base_url("TERUISI_DJANGO_FINANCE_READER_BASE_URL", "http://127.0.0.1:8011", "财务读取服务")


def _netshop_reader_base() -> str:
    return _loopback_base_url("TERUISI_DJANGO_NETSHOP_READER_BASE_URL", "http://127.0.0.1:8021", "网店读取服务")


def _signed_internal_headers(method: str, path: str, query: str, body_bytes: bytes) -> dict[str, str]:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("TERUISI_DJANGO_INTERNAL_SECRET 未安全配置")
    principal_b64 = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "email": "daily-sales-report@local.system",
                    "displayName": "日报系统任务",
                    "role": "admin",
                    "scope": None,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    stamp = str(int(pytime.time()))
    req_id = f"dsr-{uuid.uuid4().hex[:16]}"
    body_sha = hashlib.sha256(body_bytes).hexdigest()
    msg = "\n".join(["v1", stamp, req_id, method.upper(), path, query, body_sha, principal_b64])
    sig = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": body_sha,
        "X-Teruisi-Principal": principal_b64,
        "X-Teruisi-Signature": f"v1={sig}",
    }


def _query_dataset_records_all(
    base_url: str,
    dataset_id: str,
    *,
    columns: list[str],
    filters: list[dict[str, Any]],
    max_pages: int = 2000,
    strict: bool = False,
) -> list[dict[str, Any]]:
    path = "/api/ai/dataset-records"
    out: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(max_pages):
        query_obj: dict[str, Any] = {
            "columns": columns,
            "filters": filters,
            "pageSize": 100,
        }
        if cursor:
            query_obj["cursor"] = cursor
        body = json.dumps(
            {"dataset": dataset_id, "query": query_obj},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        headers = _signed_internal_headers("POST", path, "", body)
        req = urllib.request.Request(f"{base_url}{path}", data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise RuntimeError(f"{dataset_id} 返回结构无效，拒绝使用半截数据")
        rows = payload["rows"]
        if strict and not all(isinstance(r, dict) for r in rows):
            raise RuntimeError(f"{dataset_id} 返回了无法识别的数据行")
        out.extend(r for r in rows if isinstance(r, dict))
        has_more = bool(payload.get("hasMore"))
        cursor = payload.get("nextCursor") if isinstance(payload.get("nextCursor"), str) else None
        if not has_more:
            return out
        if not cursor:
            raise RuntimeError(f"{dataset_id} 分页未完但缺少 nextCursor，拒绝截断")
    raise RuntimeError(f"{dataset_id} 超过 {max_pages} 页安全上限，拒绝使用截断数据")


def _fetch_sales_report_consumer_http(start_day: date, report_day: date) -> dict[str, Any]:
    path = "/api/sales/consumers/query"
    body = json.dumps(
        {
            "operation": "daily_sales_report",
            "startDate": start_day.isoformat(),
            "reportDate": report_day.isoformat(),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    headers = _signed_internal_headers("POST", path, "", body)
    req = urllib.request.Request(
        f"{_sales_reader_base()}{path}",
        data=body,
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        parsed = json.loads(resp.read(4 * 1024 * 1024).decode("utf-8"))
    if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), dict):
        raise RuntimeError("销售聚合接口返回无效数据")
    data = parsed["data"]
    if data.get("truncated") is True:
        raise RuntimeError("销售聚合接口返回 truncated=True，拒绝使用残缺数据")
    return data


_TARGET_COLUMNS = ["platform", "shop_name", "manager", "sales_target_cents", "promotion_fee_ratio_bps"]
_UNREAD: Any = object()


def _valid_target_row(row: dict[str, Any]) -> bool:
    cents, rate = row.get("sales_target_cents"), row.get("promotion_fee_ratio_bps")
    return (
        all(isinstance(row.get(key), str) for key in ("platform", "shop_name", "manager"))
        and type(cents) is int and cents >= 0
        and type(rate) is int and 0 <= rate <= 10_000
    )


def _fetch_month_targets_http(period_key: str) -> list[dict[str, Any]] | None:
    """Master monthly shop targets, or None when they could not be read completely."""
    try:
        rows = _query_dataset_records_all(
            _finance_reader_base(),
            "rows_finance_targets_scoped",
            columns=_TARGET_COLUMNS,
            filters=[
                {"field": "period_type", "op": "eq", "value": "month"},
                {"field": "period_key", "op": "eq", "value": period_key},
                {"field": "category", "op": "eq", "value": ""},
            ],
            strict=True,
        )
        if not all(_valid_target_row(row) for row in rows):
            raise ValueError("目标数据行结构或数值类型无效")
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
        logger.warning("日报读取店铺月度目标失败（%s）：%s", period_key, error)
        return None
    return rows


def _netshop_shop_candidates(shop: str, platform: str = "") -> list[str]:
    clean = (shop or "").strip()
    if not clean:
        return []
    candidates = [clean]
    if clean.startswith("天猫-"):
        stripped = clean[len("天猫-") :].strip()
        if stripped and stripped not in candidates:
            candidates.append(stripped)
    elif "天猫" in (platform or ""):
        prefixed = f"天猫-{clean}"
        if prefixed not in candidates:
            candidates.append(prefixed)
    return candidates


def _platform_rank(platform: str) -> tuple[int, str]:
    return (_PLATFORM_SORT_ORDER.get(platform, 9), platform)


def _identified_targets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Shop goals with a complete identity, in a fixed order.

    BI ignores rows that carry only a platform or only a shop name, so the report does too.
    """
    identified = []
    for row in rows:
        platform = str(row.get("platform") or "").strip()
        shop = str(row.get("shop_name") or "").strip()
        if platform and shop:
            identified.append({**row, "platform": platform, "shop_name": shop})
    return sorted(identified, key=lambda row: (not row["shop_name"].startswith("天猫-"), _platform_rank(row["platform"]), row["shop_name"]))


def _shop_aliases(shop: str, platforms: set[str]) -> set[str]:
    return {name for platform in platforms | {""} for name in _netshop_shop_candidates(shop, platform)} - {shop}


def _assign_targets(
    selling: dict[str, set[str]], rows: list[dict[str, Any]]
) -> tuple[dict[str, set[str]], dict[str, list[dict[str, Any]]]]:
    """Give every goal to exactly one report shop; shop discovery and goal loading share this.

    A shop on the goal's platform wins over a same-named shop on another platform,
    and within a platform the exact name wins over the 天猫- alias.
    """
    found = {shop: set(platforms) for shop, platforms in selling.items()}
    claimed: dict[str, list[dict[str, Any]]] = {}
    for row in _identified_targets(rows):
        shop, platform = row["shop_name"], row["platform"]
        owner = shop if platform in selling.get(shop, ()) else None
        for pool in (selling, found):
            if owner is None:
                owner = next((name for name, values in sorted(pool.items())
                              if platform in values and shop in _shop_aliases(name, values)), None)
            if owner is None and pool is selling and platform in found.get(shop, ()):
                owner = shop
        if owner is None and shop not in found:
            owner = next((name for name, values in sorted(found.items())
                          if not values and shop in _shop_aliases(name, values)), None)
        owner = owner or shop
        found.setdefault(owner, set()).add(platform)
        claimed.setdefault(owner, []).append(row)
    return found, claimed


def _merge_shop_platforms(
    sales_pairs: list[tuple[str, str]], rows: list[dict[str, Any]], platforms: dict[str, set[str]] | None
) -> list[tuple[str, str]]:
    """One report row per shop name. ``platforms`` receives the platforms each shop sells on."""
    selling: dict[str, set[str]] = {}
    for shop, platform in sales_pairs:
        if shop:
            selling.setdefault(shop, set()).update({platform} - {"", "未分类"})
    found, _claimed = _assign_targets(selling, rows)
    if platforms is not None:
        platforms.update(selling)
    pairs = [(shop, min(selling.get(shop) or values or {""}, key=_platform_rank)) for shop, values in found.items()]
    return sorted(pairs, key=lambda item: (*_platform_rank(item[1]), item[0]))


def _netshop_shop_index(shop_platforms: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Map (netshop platform, netshop shop name) to the report shop.

    The name alone is not enough: JD data is stored without the ERP bracket, and another
    platform can sell under exactly that name.
    """
    canonical_by_erp = {erp_shop: name for name, (erp_shop, _channel) in CONTROLLED_JD_ALIASES.items()}
    index: dict[tuple[str, str], str] = {}
    # Translated JD names go first, so a target-only row named like the netshop store cannot take the data.
    for shop, platform in sorted(shop_platforms, key=lambda item: item[0] not in canonical_by_erp):
        if "京东" in (platform or ""):
            index.setdefault(("京东", canonical_by_erp.get(shop, shop)), shop)
        elif "天猫" in (platform or ""):
            for cand in _netshop_shop_candidates(shop, "天猫"):
                index.setdefault(("天猫", cand), shop)
    # Discovery keeps one platform per name, so other rows may still own JD or Tmall data.
    for shop, platform in shop_platforms:
        if "京东" in (platform or "") or "天猫" in (platform or ""):
            continue
        for cand in _netshop_shop_candidates(shop, platform):
            # A canonical name with a different ERP name belongs to that JD store, even in a month without sales.
            if cand not in CONTROLLED_JD_ALIASES or CONTROLLED_JD_ALIASES[cand][0] == shop:
                index.setdefault(("京东", cand), shop)
            index.setdefault(("天猫", cand), shop)
            index.setdefault(("天猫", f"天猫-{cand}"), shop)
    return index


def _config_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "config"


def _load_store_configs() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    jd_map: dict[str, dict[str, Any]] = {}
    tm_map: dict[str, dict[str, Any]] = {}
    for fname, target in (("jd-store-accounts.json", jd_map), ("tmall-store-accounts.json", tm_map)):
        try:
            raw = json.loads((_config_dir() / fname).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        for item in (raw.get("stores") or []) if isinstance(raw, dict) else []:
            if isinstance(item, dict) and item.get("storeKey"):
                target[str(item["storeKey"])] = item
    return jd_map, tm_map


def _load_expected_store_groups(report_date: date) -> dict[str, list[tuple[str, list[str]]]]:
    """Return enabled (account_key, shop_candidates) per module from autoimport_rules.json."""
    plan_date = report_date + timedelta(days=1)
    paused = autoimport.load_paused_trial_rules(plan_date)
    jd_stores, tmall_stores = _load_store_configs()
    try:
        raw = json.loads(autoimport._rules_path().read_text(encoding="utf-8"))
        raw_rules = raw.get("rules") if isinstance(raw, dict) and isinstance(raw.get("rules"), list) else []
    except (OSError, ValueError):
        raw_rules = []

    trade_subjects: list[tuple[str, list[str]]] = []
    jzt_subjects: list[tuple[str, list[str]]] = []
    alimama_subjects: list[tuple[str, list[str]]] = []

    for entry in raw_rules:
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            continue
        rule_key = str(entry.get("ruleKey") or "")
        if rule_key in paused:
            continue
        chain = str(entry.get("chain") or "")
        account_key = str(entry.get("accountKey") or "")
        sources = set(entry.get("sources") or []) if isinstance(entry.get("sources"), list) else set()
        if chain == "jd_products" and (sources & {"trade_overview", "sku_daily", "spu_daily"}):
            scfg = jd_stores.get(account_key) or {}
            if scfg.get("enabled") is False:
                continue
            shop_name = str(scfg.get("shopName") or account_key).strip()
            trade_subjects.append((account_key, _netshop_shop_candidates(shop_name, "京东")))
        elif chain == "jd_promotion":
            scfg = jd_stores.get(account_key) or {}
            if scfg.get("enabled") is False or scfg.get("promotionStatus") == "not_applicable":
                continue
            shop_name = str(scfg.get("shopName") or account_key).strip()
            jzt_subjects.append((account_key, _netshop_shop_candidates(shop_name, "京东")))
        elif chain == "tmall_daily" and "promotion_daily" in sources:
            scfg = tmall_stores.get(account_key) or {}
            if scfg.get("enabled") is False:
                continue
            shop_name = str(scfg.get("shopName") or account_key).strip()
            alimama_subjects.append((account_key, _netshop_shop_candidates(shop_name, "天猫")))

    return {
        "trade_summary": trade_subjects,
        "jzt": jzt_subjects,
        "alimama_report": alimama_subjects,
    }


def _automation_verified(
    chain_key: str,
    module_prefix: str,
    report_date: date,
    *,
    subject_key: str | None = None,
) -> bool:
    plan_date = report_date + timedelta(days=1)
    try:
        mod_qs = AutomationModuleResult.objects.filter(
            logical_run__chain_key=chain_key,
            logical_run__plan_date__gte=plan_date,
            logical_run__trigger_source="schedule",
            module_key__startswith=module_prefix,
            business_state__in=["verified", "no_new_needed"],
        )
        if subject_key:
            mod_qs = mod_qs.filter(logical_run__subject_key=subject_key)
        if mod_qs.exists():
            return True
        run_qs = AutomationLogicalRun.objects.filter(
            chain_key=chain_key,
            plan_date__gte=plan_date,
            trigger_source="schedule",
            overall_status="finished",
        )
        if subject_key:
            run_qs = run_qs.filter(subject_key=subject_key)
        for run in run_qs[:20]:
            summary = run.plan_summary if isinstance(run.plan_summary, dict) else {}
            if summary.get("finalOutcome") in {"partial", "failed", "needs_human"}:
                continue
            return True
        return False
    except Exception:
        return False


def _completeness_via_http(day: date) -> dict[str, str]:
    day_str = day.isoformat()
    netshop_base = _netshop_reader_base()
    expected_groups = _load_expected_store_groups(day)

    # 1. jackyun via bounded sales consumer
    sales_agg = _fetch_sales_report_consumer_http(day, day)
    jackyun_ok = bool(sales_agg.get("hasReportDateSales"))
    if not jackyun_ok:
        jackyun_ok = _automation_verified("jackyun_daily", "jackyun_daily.sales", day)

    # Netshop completed batches (exclude synthetic EXCL| batches)
    ns_batches = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_import_batches",
        columns=["id", "status"],
        filters=[{"field": "status", "op": "eq", "value": "completed"}],
        max_pages=200,
    )
    completed_ns_ids = {
        str(b["id"])
        for b in ns_batches
        if b.get("id") and not str(b["id"]).startswith("excl-batch:")
    }

    # 2. trade_summary: every enabled JD store must be ready
    trade_rows = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_rows",
        columns=["shop_name", "source_row_key", "last_import_batch_id"],
        filters=[
            {"field": "platform", "op": "eq", "value": "京东"},
            {"field": "source", "op": "in", "value": ["jd_shop_overview", "jd_sku_daily"]},
            {"field": "dataset", "op": "in", "value": ["trade_overview", "sku_daily", "spu_daily"]},
            {"field": "business_date", "op": "eq", "value": day_str},
        ],
        max_pages=200,
    )
    valid_trade_shops = {
        str(r.get("shop_name") or "").strip()
        for r in trade_rows
        if str(r.get("last_import_batch_id") or "") in completed_ns_ids
        and not str(r.get("source_row_key") or "").startswith("EXCL|")
    }
    trade_subjects = expected_groups["trade_summary"]
    if trade_subjects:
        trade_ok = all(
            bool(set(cands) & valid_trade_shops)
            or _automation_verified("jd_products", "jd_products.", day, subject_key=acct)
            for acct, cands in trade_subjects
        )
    else:
        trade_ok = bool(valid_trade_shops) or _automation_verified("jd_products", "jd_products.", day)

    # 3. jzt: every enabled applicable JD promotion store must be ready
    jzt_agg = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_promotion_shop_daily",
        columns=["shop_name", "source_batch_id"],
        filters=[
            {"field": "platform", "op": "eq", "value": "京东"},
            {"field": "business_date", "op": "eq", "value": day_str},
        ],
        max_pages=50,
    )
    valid_jzt_shops = {
        str(r.get("shop_name") or "").strip()
        for r in jzt_agg
        if not str(r.get("source_batch_id") or "").startswith("excl-batch:")
    }
    jzt_raw = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_rows",
        columns=["shop_name", "source_row_key", "last_import_batch_id"],
        filters=[
            {"field": "platform", "op": "eq", "value": "京东"},
            {"field": "source", "op": "eq", "value": "jd_promotion"},
            {"field": "dataset", "op": "eq", "value": "ad"},
            {"field": "business_date", "op": "eq", "value": day_str},
        ],
        max_pages=200,
    )
    valid_jzt_shops |= {
        str(r.get("shop_name") or "").strip()
        for r in jzt_raw
        if str(r.get("last_import_batch_id") or "") in completed_ns_ids
        and not str(r.get("source_row_key") or "").startswith("EXCL|")
    }
    jzt_subjects = expected_groups["jzt"]
    if jzt_subjects:
        jzt_ok = all(
            bool(set(cands) & valid_jzt_shops)
            or _automation_verified("jd_promotion", "jd_promotion.", day, subject_key=acct)
            for acct, cands in jzt_subjects
        )
    else:
        jzt_ok = bool(valid_jzt_shops) or _automation_verified("jd_promotion", "jd_promotion.", day)

    # 4. alimama_report: every enabled Tmall store must be ready (never pierced by 1st of 6 stores!)
    ali_agg = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_promotion_shop_daily",
        columns=["shop_name", "source_batch_id"],
        filters=[
            {"field": "platform", "op": "eq", "value": "天猫"},
            {"field": "business_date", "op": "eq", "value": day_str},
        ],
        max_pages=50,
    )
    valid_ali_shops = {
        str(r.get("shop_name") or "").strip()
        for r in ali_agg
        if not str(r.get("source_batch_id") or "").startswith("excl-batch:")
    }
    ali_raw = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_rows",
        columns=["shop_name", "source_row_key", "last_import_batch_id"],
        filters=[
            {"field": "platform", "op": "eq", "value": "天猫"},
            {"field": "source", "op": "eq", "value": "tmall_promotion"},
            {"field": "dataset", "op": "eq", "value": "promotion_daily"},
            {"field": "business_date", "op": "eq", "value": day_str},
        ],
        max_pages=200,
    )
    valid_ali_shops |= {
        str(r.get("shop_name") or "").strip()
        for r in ali_raw
        if str(r.get("last_import_batch_id") or "") in completed_ns_ids
        and not str(r.get("source_row_key") or "").startswith("EXCL|")
    }
    ali_subjects = expected_groups["alimama_report"]
    if ali_subjects:
        alimama_ok = all(
            bool(set(cands) & valid_ali_shops)
            or _automation_verified("tmall_daily", "tmall_daily.promotion", day, subject_key=acct)
            for acct, cands in ali_subjects
        )
    else:
        alimama_ok = bool(valid_ali_shops) or _automation_verified("tmall_daily", "tmall_daily.promotion", day)

    return {
        "jackyun": "ok" if jackyun_ok else "missing",
        "trade_summary": "ok" if trade_ok else "missing",
        "jzt": "ok" if jzt_ok else "missing",
        "alimama_report": "ok" if alimama_ok else "missing",
    }


def completeness(report_date: date | datetime | str | None = None) -> dict[str, str]:
    """Check readiness of the 4 core daily sources for `report_date`."""
    day = _as_date(report_date)
    if _is_split_workflow_role():
        return _completeness_via_http(day)
    try:
        return _completeness_via_orm(day)
    except ProgrammingError:
        return _completeness_via_http(day)


def _completeness_via_orm(day: date) -> dict[str, str]:
    day_str = day.isoformat()
    expected_groups = _load_expected_store_groups(day)

    # 1. jackyun: SalesOrderLine for report_date (paired with completed SalesImportBatch if batches exist)
    sales_qs = SalesOrderLine.objects.filter(business_date=day, is_business_row=True)
    if SalesImportBatch.objects.exists():
        completed_sales_batches = SalesImportBatch.objects.filter(
            id=OuterRef("last_import_batch_id"), status="completed"
        )
        jackyun_ok = sales_qs.filter(Exists(completed_sales_batches)).exists()
    else:
        jackyun_ok = sales_qs.exists()
    if not jackyun_ok:
        jackyun_ok = _automation_verified("jackyun_daily", "jackyun_daily.sales", day)

    completed_netshop_batches = (
        NetshopImportBatch.objects.filter(
            id=OuterRef("last_import_batch_id"), status="completed"
        )
        .exclude(id__startswith="excl-batch:")
    )

    # 2. trade_summary: every enabled JD store must have non-EXCL completed facts or verified run
    trade_base_qs = (
        NetshopRow.objects.filter(
            platform="京东",
            source__in=["jd_shop_overview", "jd_sku_daily"],
            dataset__in=["trade_overview", "sku_daily", "spu_daily"],
            business_date=day_str,
        )
        .exclude(source_row_key__startswith="EXCL|")
        .filter(Exists(completed_netshop_batches))
    )
    trade_subjects = expected_groups["trade_summary"]
    if trade_subjects:
        valid_trade_shops = set(trade_base_qs.values_list("shop_name", flat=True).distinct())
        trade_ok = all(
            bool(set(cands) & valid_trade_shops)
            or _automation_verified("jd_products", "jd_products.", day, subject_key=acct)
            for acct, cands in trade_subjects
        )
    else:
        trade_ok = trade_base_qs.exists() or _automation_verified("jd_products", "jd_products.", day)

    # 3. jzt: every enabled applicable JD promotion store must have facts or verified run
    jzt_daily_shops = set(
        NetshopPromotionShopDaily.objects.filter(platform="京东", business_date=day_str)
        .exclude(source_batch_id__startswith="excl-batch:")
        .values_list("shop_name", flat=True)
        .distinct()
    )
    jzt_row_shops = set(
        NetshopRow.objects.filter(
            platform="京东",
            source="jd_promotion",
            dataset="ad",
            business_date=day_str,
        )
        .exclude(source_row_key__startswith="EXCL|")
        .filter(Exists(completed_netshop_batches))
        .values_list("shop_name", flat=True)
        .distinct()
    )
    valid_jzt_shops = jzt_daily_shops | jzt_row_shops
    jzt_subjects = expected_groups["jzt"]
    if jzt_subjects:
        jzt_ok = all(
            bool(set(cands) & valid_jzt_shops)
            or _automation_verified("jd_promotion", "jd_promotion.", day, subject_key=acct)
            for acct, cands in jzt_subjects
        )
    else:
        jzt_ok = bool(valid_jzt_shops) or _automation_verified("jd_promotion", "jd_promotion.", day)

    # 4. alimama_report: every enabled Tmall store must have facts or verified run
    ali_daily_shops = set(
        NetshopPromotionShopDaily.objects.filter(platform="天猫", business_date=day_str)
        .exclude(source_batch_id__startswith="excl-batch:")
        .values_list("shop_name", flat=True)
        .distinct()
    )
    ali_row_shops = set(
        NetshopRow.objects.filter(
            platform="天猫",
            source="tmall_promotion",
            dataset="promotion_daily",
            business_date=day_str,
        )
        .exclude(source_row_key__startswith="EXCL|")
        .filter(Exists(completed_netshop_batches))
        .values_list("shop_name", flat=True)
        .distinct()
    )
    valid_ali_shops = ali_daily_shops | ali_row_shops
    ali_subjects = expected_groups["alimama_report"]
    if ali_subjects:
        alimama_ok = all(
            bool(set(cands) & valid_ali_shops)
            or _automation_verified("tmall_daily", "tmall_daily.promotion", day, subject_key=acct)
            for acct, cands in ali_subjects
        )
    else:
        alimama_ok = bool(valid_ali_shops) or _automation_verified("tmall_daily", "tmall_daily.promotion", day)

    return {
        "jackyun": "ok" if jackyun_ok else "missing",
        "trade_summary": "ok" if trade_ok else "missing",
        "jzt": "ok" if jzt_ok else "missing",
        "alimama_report": "ok" if alimama_ok else "missing",
    }


def completeness_labels() -> dict[str, str]:
    return dict(SOURCE_MODULES)


def evaluate_readiness(
    report_date: date | datetime | str | None = None,
    *,
    now: datetime | None = None,
    deadline_time: time | None = None,
) -> dict[str, object]:
    """Wait window gate: before deadline returns 'wait' if incomplete; at/after deadline flags missing sources."""
    day = _as_date(report_date)
    local_now = _as_beijing_now(now)
    cutoff = deadline_time or DEFAULT_DEADLINE_TIME
    comp = completeness(day)
    labels = completeness_labels()
    missing_sources = [key for key, status in comp.items() if status != "ok"]
    missing_labels = [labels.get(key, key) for key in missing_sources]
    all_complete = len(missing_sources) == 0
    before_deadline = local_now.time() < cutoff

    if all_complete:
        action = "publish"
        reason = "四个核心数据模块已全部就绪"
    elif before_deadline:
        action = "wait"
        reason = (
            f"数据未齐（缺少：{'、'.join(missing_labels)}），"
            f"当前未到兜底时刻 {cutoff:%H:%M}，等待补齐"
        )
    else:
        action = "publish_with_missing_warning"
        reason = (
            f"已过兜底时刻 {cutoff:%H:%M}，仍缺数据模块（{'、'.join(missing_labels)}），"
            "带缺失标记出报"
        )

    return {
        "reportDate": day.isoformat(),
        "evaluatedAt": local_now.isoformat(),
        "deadline": cutoff.strftime("%H:%M"),
        "beforeDeadline": before_deadline,
        "allComplete": all_complete,
        "ready": action != "wait",
        "action": action,
        "completeness": comp,
        "completenessLabels": labels,
        "missingSources": missing_sources,
        "missingLabels": missing_labels,
        "reason": reason,
    }


def _discover_shops(
    month_start: date, report_date: date, period_key: str, *, platforms: dict[str, set[str]] | None = None
) -> list[tuple[str, str]]:
    """Return ordered list of (shop_name, platform) from sales + finance targets."""
    if _is_split_workflow_role():
        return _discover_shops_http(month_start, report_date, period_key, platforms=platforms)
    try:
        return _discover_shops_orm(month_start, report_date, period_key, platforms=platforms)
    except ProgrammingError:
        return _discover_shops_http(month_start, report_date, period_key, platforms=platforms)


def _discover_shops_orm(
    month_start: date, report_date: date, period_key: str, *, platforms: dict[str, set[str]] | None = None
) -> list[tuple[str, str]]:
    sales_pairs = [
        (str(row["shop_key"] or "").strip(), str(row["platform_key"] or "").strip())
        for row in SalesOrderLine.objects.filter(
            business_date__gte=month_start,
            business_date__lte=report_date,
            is_business_row=True,
        )
        .values("shop_key", "platform_key")
        .distinct()
    ]
    target_rows = list(
        FinanceTarget.objects.filter(period_type="month", period_key=period_key, category="")
        .values("shop_name", "platform")
    )
    return _merge_shop_platforms(sales_pairs, target_rows, platforms)


def _discover_shops_http(
    month_start: date,
    report_date: date,
    period_key: str,
    *,
    sales_agg: dict[str, Any] | None = None,
    target_rows: list[dict[str, Any]] | None = _UNREAD,
    platforms: dict[str, set[str]] | None = None,
) -> list[tuple[str, str]]:
    agg = sales_agg if sales_agg is not None else _fetch_sales_report_consumer_http(month_start, report_date)
    sales_pairs = [
        (str(row.get("shopKey") or row.get("shop_key") or "").strip(),
         str(row.get("platformKey") or row.get("platform_key") or "").strip())
        for row in agg.get("shops") or []
        if isinstance(row, dict)
    ]
    if target_rows is _UNREAD:
        target_rows = _fetch_month_targets_http(period_key)
    return _merge_shop_platforms(sales_pairs, target_rows or [], platforms)


def _load_targets(
    period_key: str, shop_platforms: list[tuple[str, str]], *, platforms: dict[str, set[str]] | None = None
) -> dict[str, dict[str, object]]:
    if _is_split_workflow_role():
        return _load_targets_http(period_key, shop_platforms, platforms=platforms)
    try:
        return _load_targets_orm(period_key, shop_platforms, platforms=platforms)
    except ProgrammingError:
        return _load_targets_http(period_key, shop_platforms, platforms=platforms)


def _combine_targets(shop: str, rows: list[dict[str, Any]]) -> dict[str, object]:
    """Fold every goal claimed by one report shop, so the report's denominator equals BI's."""
    ordered = sorted(rows, key=lambda row: (_platform_rank(row["platform"]), row["shop_name"] != shop, row["shop_name"]))
    positive = [row for row in ordered if int(row.get("sales_target_cents") or 0) > 0]
    relevant = positive or ordered
    managers = [str(row.get("manager") or "").strip() for row in relevant]
    rated = [row for row in relevant if row.get("promotion_fee_ratio_bps")]
    rate, weight = None, 0
    if positive and rated:
        weight = sum(int(row["sales_target_cents"]) for row in rated)
        rate = sum(int(row["sales_target_cents"]) * int(row["promotion_fee_ratio_bps"]) for row in rated) / weight / 10_000.0
    elif rated and len({int(row["promotion_fee_ratio_bps"]) for row in rated}) == 1:
        rate = float(rated[0]["promotion_fee_ratio_bps"]) / 10_000.0
    return {
        "target_cents": sum(int(row["sales_target_cents"]) for row in positive) if positive else None,
        "promo_ratio_target": rate,
        # Only goals that carry a rate weigh into the report's total rate.
        "promo_weight_cents": weight,
        # Different managers across platforms are listed, not silently picked.
        "manager": "、".join(dict.fromkeys(name for name in managers if name)),
    }


def _apply_month_targets(
    shop_platforms: list[tuple[str, str]],
    rows: list[dict[str, Any]],
    platforms: dict[str, set[str]] | None = None,
) -> dict[str, dict[str, object]]:
    """``platforms`` holds the selling platforms per shop, as filled by shop discovery."""
    selling = platforms if platforms is not None else {shop: {platform} - {""} for shop, platform in shop_platforms}
    _found, claimed = _assign_targets(selling, rows)
    return {shop: _combine_targets(shop, claimed.get(shop, [])) for shop, _platform in shop_platforms}


def _load_targets_orm(
    period_key: str, shop_platforms: list[tuple[str, str]], *, platforms: dict[str, set[str]] | None = None
) -> dict[str, dict[str, object]]:
    rows = list(
        FinanceTarget.objects.filter(period_type="month", period_key=period_key, category="").values(*_TARGET_COLUMNS)
    ) if shop_platforms else []
    return _apply_month_targets(shop_platforms, rows, platforms)


def _load_targets_http(
    period_key: str,
    shop_platforms: list[tuple[str, str]],
    *,
    target_rows: list[dict[str, Any]] | None = _UNREAD,
    platforms: dict[str, set[str]] | None = None,
) -> dict[str, dict[str, object]]:
    if not shop_platforms:
        return {}
    rows = _fetch_month_targets_http(period_key) if target_rows is _UNREAD else target_rows
    out = _apply_month_targets(shop_platforms, rows or [], platforms)
    if rows is None:
        for entry in out.values():
            entry["target_unavailable"] = True
    return out


def _load_promotion_metrics(
    shop_platforms: list[tuple[str, str]], month_start: date, report_date: date
) -> dict[str, dict[str, object]]:
    if _is_split_workflow_role():
        return _load_promotion_metrics_http(shop_platforms, month_start, report_date)
    try:
        return _load_promotion_metrics_orm(shop_platforms, month_start, report_date)
    except ProgrammingError:
        return _load_promotion_metrics_http(shop_platforms, month_start, report_date)


def _load_promotion_metrics_orm(
    shop_platforms: list[tuple[str, str]], month_start: date, report_date: date
) -> dict[str, dict[str, object]]:
    shops = [s for s, _p in shop_platforms]
    out: dict[str, dict[str, object]] = {
        s: {"day_spend_cents": 0, "mtd_spend_cents": 0, "mtd_order_cents": 0, "has_source": False}
        for s in shops
    }
    if not shops:
        return out

    index = _netshop_shop_index(shop_platforms)
    all_names = sorted({name for _platform, name in index})
    covered: set[tuple[str, str]] = set()  # (platform, shop) already served by the daily aggregate

    ms, rd = month_start.isoformat(), report_date.isoformat()

    # Prefer aggregated NetshopPromotionShopDaily when available
    for row in NetshopPromotionShopDaily.objects.filter(
        shop_name__in=all_names, business_date=rd
    ).values("platform", "shop_name").annotate(spend=Sum("spend_cents")):
        canon = index.get((row["platform"], row["shop_name"]))
        if canon in out:
            out[canon]["day_spend_cents"] += int(row["spend"] or 0)
            out[canon]["has_source"] = True

    for row in NetshopPromotionShopDaily.objects.filter(
        shop_name__in=all_names, business_date__gte=ms, business_date__lte=rd
    ).values("platform", "shop_name").annotate(spend=Sum("spend_cents"), orders=Sum("net_transaction_amount_cents")):
        canon = index.get((row["platform"], row["shop_name"]))
        if canon in out:
            out[canon]["mtd_spend_cents"] += int(row["spend"] or 0)
            out[canon]["mtd_order_cents"] += int(row["orders"] or 0)
            out[canon]["has_source"] = True
            covered.add((row["platform"], canon))

    # Fallback to completed NetshopRow promotion facts for shops without NetshopPromotionShopDaily
    fallback = {key: s for key, s in index.items() if (key[0], s) not in covered}
    fallback_names = sorted({name for _platform, name in fallback})
    if fallback_names:
        completed = NetshopImportBatch.objects.filter(
            id=OuterRef("last_import_batch_id"), status="completed"
        )
        promo_qs = NetshopRow.objects.filter(
            shop_name__in=fallback_names,
            source__in=["jd_promotion", "tmall_promotion"],
            dataset__in=["ad", "promotion_daily"],
            business_date__gte=ms,
            business_date__lte=rd,
        ).filter(Exists(completed))
        for row in promo_qs.filter(business_date=rd).values("platform", "shop_name").annotate(spend=Sum("spend_cents")):
            canon = fallback.get((row["platform"], row["shop_name"]))
            if canon in out:
                out[canon]["day_spend_cents"] += int(row["spend"] or 0)
                out[canon]["has_source"] = True
        for row in promo_qs.values("platform", "shop_name").annotate(
            spend=Sum("spend_cents"), orders=Sum("net_transaction_amount_cents")
        ):
            canon = fallback.get((row["platform"], row["shop_name"]))
            if canon in out:
                out[canon]["mtd_spend_cents"] += int(row["spend"] or 0)
                out[canon]["mtd_order_cents"] += int(row["orders"] or 0)
                out[canon]["has_source"] = True

    return out


def _load_promotion_metrics_http(
    shop_platforms: list[tuple[str, str]], month_start: date, report_date: date
) -> dict[str, dict[str, object]]:
    shops = [s for s, _p in shop_platforms]
    out: dict[str, dict[str, object]] = {
        s: {"day_spend_cents": 0, "mtd_spend_cents": 0, "mtd_order_cents": 0, "has_source": False}
        for s in shops
    }
    if not shops:
        return out

    index = _netshop_shop_index(shop_platforms)

    ms, rd = month_start.isoformat(), report_date.isoformat()
    netshop_base = _netshop_reader_base()
    agg_rows = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_promotion_shop_daily",
        columns=["platform", "shop_name", "business_date", "spend_cents", "net_transaction_amount_cents"],
        filters=[
            {"field": "business_date", "op": "gte", "value": ms},
            {"field": "business_date", "op": "lte", "value": rd},
        ],
    )
    covered: set[tuple[str, str]] = set()
    for row in agg_rows:
        canon = index.get((str(row.get("platform") or ""), str(row.get("shop_name") or "").strip()))
        if canon not in out:
            continue
        spend = int(row.get("spend_cents") or 0)
        orders = int(row.get("net_transaction_amount_cents") or 0)
        out[canon]["mtd_spend_cents"] += spend
        out[canon]["mtd_order_cents"] += orders
        out[canon]["has_source"] = True
        covered.add((str(row.get("platform") or ""), canon))
        if str(row.get("business_date") or "") == rd:
            out[canon]["day_spend_cents"] += spend

    fallback = {key: s for key, s in index.items() if (key[0], s) not in covered}
    if any((platform, s) not in covered for s, platform in shop_platforms):
        batches = _query_dataset_records_all(
            netshop_base,
            "rows_netshop_import_batches",
            columns=["id", "status"],
            filters=[{"field": "status", "op": "eq", "value": "completed"}],
        )
        completed_ids = {str(b["id"]) for b in batches if b.get("id")}
        raw_rows = _query_dataset_records_all(
            netshop_base,
            "rows_netshop_rows",
            columns=[
                "platform",
                "shop_name",
                "business_date",
                "spend_cents",
                "net_transaction_amount_cents",
                "last_import_batch_id",
            ],
            filters=[
                {"field": "source", "op": "in", "value": ["jd_promotion", "tmall_promotion"]},
                {"field": "dataset", "op": "in", "value": ["ad", "promotion_daily"]},
                {"field": "business_date", "op": "gte", "value": ms},
                {"field": "business_date", "op": "lte", "value": rd},
            ],
        )
        for row in raw_rows:
            if str(row.get("last_import_batch_id") or "") not in completed_ids:
                continue
            canon = fallback.get((str(row.get("platform") or ""), str(row.get("shop_name") or "").strip()))
            if canon not in out:
                continue
            spend = int(row.get("spend_cents") or 0)
            orders = int(row.get("net_transaction_amount_cents") or 0)
            out[canon]["mtd_spend_cents"] += spend
            out[canon]["mtd_order_cents"] += orders
            out[canon]["has_source"] = True
            if str(row.get("business_date") or "") == rd:
                out[canon]["day_spend_cents"] += spend

    return out


def _load_visitor_conversion(
    shop_platforms: list[tuple[str, str]], month_start: date, report_date: date
) -> dict[str, dict[str, object]]:
    """Compute per-shop visitor/buyer metrics & enforce blank conversion when days missing."""
    if _is_split_workflow_role():
        return _load_visitor_conversion_http(shop_platforms, month_start, report_date)
    try:
        return _load_visitor_conversion_orm(shop_platforms, month_start, report_date)
    except ProgrammingError:
        return _load_visitor_conversion_http(shop_platforms, month_start, report_date)


# JD shop visitors are the de-duplicated UV of the trade overview; adding up SKU visitors counts
# one person once per SKU viewed. Confirmed exclusions are stored as negative SKU rows and still apply.
_VISITOR_SOURCES = {
    "天猫": ("tmall_product_daily", "spu_daily"),
    "京东": ("jd_shop_overview", "trade_overview"),
}


def _load_visitor_conversion_orm(
    shop_platforms: list[tuple[str, str]], month_start: date, report_date: date
) -> dict[str, dict[str, object]]:
    expected_days = (report_date - month_start).days + 1
    ms, rd = month_start.isoformat(), report_date.isoformat()
    completed = NetshopImportBatch.objects.filter(
        id=OuterRef("last_import_batch_id"), status="completed"
    )
    non_excl_completed = completed.exclude(id__startswith="excl-batch:")
    index = _netshop_shop_index(shop_platforms)
    out: dict[str, dict[str, object]] = {}
    for shop, platform in shop_platforms:
        is_tmall = "天猫" in (platform or "")
        wanted = "天猫" if is_tmall else "京东"
        candidates = [name for (plat, name), owner in index.items() if plat == wanted and owner == shop]
        source, dataset = _VISITOR_SOURCES[wanted]
        qs = NetshopRow.objects.filter(
            platform=wanted,
            shop_name__in=candidates,
            source=source,
            dataset=dataset,
            business_date__gte=ms,
            business_date__lte=rd,
        ).filter(Exists(completed))
        real_qs = qs.exclude(source_row_key__startswith="EXCL|").filter(Exists(non_excl_completed))
        if not is_tmall:
            real_qs = real_qs.filter(visitors__isnull=False)
        covered_dates = set(real_qs.values_list("business_date", flat=True).distinct())
        if is_tmall:
            counted = [qs]
        else:
            counted = [
                real_qs,
                NetshopRow.objects.filter(
                    platform=wanted,
                    shop_name__in=candidates,
                    source="jd_sku_daily",
                    dataset="sku_daily",
                    source_row_key__startswith="EXCL|",
                    business_date__in=covered_dates,
                ).filter(Exists(completed)),
            ]
        visitors = buyers = 0
        for part in counted:
            agg = part.aggregate(visitors=Sum("visitors"), buyers=Sum("transaction_customers"))
            visitors += int(agg["visitors"] or 0)
            buyers += int(agg["buyers"] or 0)
        missing_days = max(0, expected_days - len(covered_dates))
        has_missing_days = missing_days > 0
        conv_rate: float | None = None
        if not has_missing_days and visitors > 0:
            conv_rate = _ratio(buyers, visitors)
        out[shop] = {
            "visitors": visitors if covered_dates else None,
            "buyers": buyers if covered_dates else None,
            "covered_days": len(covered_dates),
            "expected_days": expected_days,
            "missing_days": missing_days,
            "has_missing_days": has_missing_days,
            "conversion_rate": _round_opt(conv_rate, 6),
        }
    return out


def _load_visitor_conversion_http(
    shop_platforms: list[tuple[str, str]], month_start: date, report_date: date
) -> dict[str, dict[str, object]]:
    expected_days = (report_date - month_start).days + 1
    ms, rd = month_start.isoformat(), report_date.isoformat()
    netshop_base = _netshop_reader_base()
    batches = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_import_batches",
        columns=["id", "status"],
        filters=[{"field": "status", "op": "eq", "value": "completed"}],
        max_pages=200,
    )
    completed_ids = {str(b["id"]) for b in batches if b.get("id")}
    non_excl_completed_ids = {bid for bid in completed_ids if not bid.startswith("excl-batch:")}
    rows = _query_dataset_records_all(
        netshop_base,
        "rows_netshop_rows",
        columns=[
            "platform",
            "shop_name",
            "source",
            "dataset",
            "business_date",
            "visitors",
            "transaction_customers",
            "last_import_batch_id",
            "source_row_key",
        ],
        filters=[
            {"field": "source", "op": "in", "value": ["jd_sku_daily", "jd_shop_overview", "tmall_product_daily"]},
            {"field": "dataset", "op": "in", "value": ["sku_daily", "spu_daily", "trade_overview"]},
            {"field": "business_date", "op": "gte", "value": ms},
            {"field": "business_date", "op": "lte", "value": rd},
        ],
        max_pages=2000,
    )
    index = _netshop_shop_index(shop_platforms)
    out: dict[str, dict[str, object]] = {}
    for shop, platform in shop_platforms:
        is_tmall = "天猫" in (platform or "")
        wanted = "天猫" if is_tmall else "京东"
        candidates = {name for (plat, name), owner in index.items() if plat == wanted and owner == shop}
        source, dataset = _VISITOR_SOURCES[wanted]
        shop_rows = [
            r
            for r in rows
            if str(r.get("last_import_batch_id") or "") in completed_ids
            and r.get("platform") == wanted
            and str(r.get("shop_name") or "").strip() in candidates
        ]
        matched = [r for r in shop_rows if r.get("source") == source and r.get("dataset") == dataset]
        real_matched = [
            r
            for r in matched
            if not str(r.get("source_row_key") or "").startswith("EXCL|")
            and str(r.get("last_import_batch_id") or "") in non_excl_completed_ids
            and (is_tmall or r.get("visitors") is not None)
        ]
        covered_dates = {str(r["business_date"]) for r in real_matched if r.get("business_date")}
        if not is_tmall:
            matched = real_matched + [
                r
                for r in shop_rows
                if r.get("source") == "jd_sku_daily"
                and r.get("dataset") == "sku_daily"
                and str(r.get("source_row_key") or "").startswith("EXCL|")
                and str(r.get("business_date") or "") in covered_dates
            ]
        visitors = sum(int(r.get("visitors") or 0) for r in matched)
        buyers = sum(int(r.get("transaction_customers") or 0) for r in matched)
        missing_days = max(0, expected_days - len(covered_dates))
        has_missing_days = missing_days > 0
        conv_rate: float | None = None
        if not has_missing_days and visitors > 0:
            conv_rate = _ratio(buyers, visitors)
        out[shop] = {
            "visitors": visitors if covered_dates else None,
            "buyers": buyers if covered_dates else None,
            "covered_days": len(covered_dates),
            "expected_days": expected_days,
            "missing_days": missing_days,
            "has_missing_days": has_missing_days,
            "conversion_rate": _round_opt(conv_rate, 6),
        }
    return out


def compute_conversion_rate(
    *,
    buyers: int | float | None,
    visitors: int | float | None,
    has_missing_days: bool,
    platforms: set[str] | list[str] | tuple[str, ...],
) -> float | None:
    """Enforce口径: blank conversion rate (`None`) when days missing OR JD+Tmall mixed."""
    if has_missing_days:
        return None
    normalized = {
        "京东" if "京东" in p else ("天猫" if "天猫" in p else p)
        for p in platforms
        if p
    }
    if {"京东", "天猫"}.issubset(normalized):
        return None
    if visitors is None or visitors <= 0 or buyers is None:
        return None
    return _round_opt(_ratio(buyers, visitors), 6)


def _load_sales_mtd(
    shops: list[str], month_start: date, day: date
) -> tuple[dict[str, dict[str, dict[str, dict[str, int]]]], dict[str, dict[date, int]]]:
    if _is_split_workflow_role():
        return _load_sales_mtd_http(shops, month_start, day)
    try:
        return _load_sales_mtd_orm(shops, month_start, day)
    except ProgrammingError:
        return _load_sales_mtd_http(shops, month_start, day)


def _load_sales_mtd_orm(
    shops: list[str], month_start: date, day: date
) -> tuple[dict[str, dict[str, dict[str, dict[str, int]]]], dict[str, dict[date, int]]]:
    per_shop_cat: dict[str, dict[str, dict[str, dict[str, int]]]] = defaultdict(
        lambda: defaultdict(lambda: {"mtd": defaultdict(int), "day": defaultdict(int)})
    )
    daily_trend_cents: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    if not shops:
        return per_shop_cat, daily_trend_cents

    mtd_lines = SalesOrderLine.objects.filter(
        business_date__gte=month_start,
        business_date__lte=day,
        is_business_row=True,
        shop_key__in=shops,
    )
    for row in mtd_lines.values(
        "shop_key",
        "resolved_category",
        "business_date",
        "is_net_sales_row",
        "is_net_quantity_row",
    ).annotate(
        amt=Sum("allocated_amount_cents"),
        cost=Sum("cost_amount_cents"),
        qty=Sum("quantity"),
    ):
        shop = row["shop_key"]
        cat = row["resolved_category"] or "未分类"
        bdate = row["business_date"]
        amt = int(row["amt"] or 0) if row["is_net_sales_row"] else 0
        cost = int(row["cost"] or 0) if row["is_net_sales_row"] else 0
        qty = int(row["qty"] or 0) if row["is_net_quantity_row"] else 0

        bucket_mtd = per_shop_cat[shop][cat]["mtd"]
        bucket_mtd["amt"] += amt
        bucket_mtd["cost"] += cost
        bucket_mtd["qty"] += qty
        daily_trend_cents[shop][bdate] += amt

        if bdate == day:
            bucket_day = per_shop_cat[shop][cat]["day"]
            bucket_day["amt"] += amt
            bucket_day["cost"] += cost
            bucket_day["qty"] += qty
    return per_shop_cat, daily_trend_cents


def _load_sales_mtd_http(
    shops: list[str],
    month_start: date,
    day: date,
    *,
    sales_agg: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, dict[str, dict[str, int]]]], dict[str, dict[date, int]]]:
    per_shop_cat: dict[str, dict[str, dict[str, dict[str, int]]]] = defaultdict(
        lambda: defaultdict(lambda: {"mtd": defaultdict(int), "day": defaultdict(int)})
    )
    daily_trend_cents: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    if not shops:
        return per_shop_cat, daily_trend_cents

    shop_set = set(shops)
    agg = sales_agg if sales_agg is not None else _fetch_sales_report_consumer_http(month_start, day)

    for row in agg.get("shopCategoryRows") or []:
        if not isinstance(row, dict):
            continue
        shop = str(row.get("shopKey") or "").strip()
        if shop not in shop_set:
            continue
        cat = str(row.get("category") or "").strip() or "未分类"
        bucket_mtd = per_shop_cat[shop][cat]["mtd"]
        bucket_mtd["amt"] += int(row.get("mtdAmtCents") or 0)
        bucket_mtd["cost"] += int(row.get("mtdCostCents") or 0)
        bucket_mtd["qty"] += int(row.get("mtdQty") or 0)

        bucket_day = per_shop_cat[shop][cat]["day"]
        bucket_day["amt"] += int(row.get("dayAmtCents") or 0)
        bucket_day["cost"] += int(row.get("dayCostCents") or 0)
        bucket_day["qty"] += int(row.get("dayQty") or 0)

    for row in agg.get("dailyTrendRows") or []:
        if not isinstance(row, dict):
            continue
        shop = str(row.get("shopKey") or "").strip()
        if shop not in shop_set:
            continue
        bdate_raw = str(row.get("businessDate") or "")[:10]
        if not bdate_raw:
            continue
        daily_trend_cents[shop][date.fromisoformat(bdate_raw)] += int(row.get("amtCents") or 0)

    return per_shop_cat, daily_trend_cents


def build(
    report_date: date | datetime | str | None = None,
    *,
    now: datetime | None = None,
    deadline_time: time | None = None,
) -> dict[str, object]:
    """Aggregate 18-column daily sales report data from sales, netshop & finance ORM."""
    day = _as_date(report_date)
    month_start = day.replace(day=1)
    month_days = calendar.monthrange(day.year, day.month)[1]
    day_index = day.day
    time_progress = round(day_index / month_days, 6)
    period_key = f"{day.year:04d}-{day.month:02d}"

    sales_agg_cache: dict[str, Any] | None = None
    target_read_failed = False
    shop_platform_sets: dict[str, set[str]] = {}
    if _is_split_workflow_role():
        sales_agg_cache = _fetch_sales_report_consumer_http(month_start, day)
        # One read feeds both the shop list and the goals, so a failure cannot hide between them.
        target_rows = _fetch_month_targets_http(period_key)
        target_read_failed = target_rows is None
        shop_platforms = _discover_shops_http(month_start, day, period_key, sales_agg=sales_agg_cache, target_rows=target_rows, platforms=shop_platform_sets)
        targets = _load_targets_http(period_key, shop_platforms, target_rows=target_rows, platforms=shop_platform_sets)
    else:
        shop_platforms = _discover_shops(month_start, day, period_key, platforms=shop_platform_sets)
        targets = _load_targets(period_key, shop_platforms, platforms=shop_platform_sets)
    shops = [s for s, _p in shop_platforms]
    # A merged same-name shop collects promotion from each JD/Tmall platform it sells on.
    ad_pairs = [
        (shop, value)
        for shop, platform in shop_platforms
        for value in sorted((v for v in shop_platform_sets.get(shop, ()) if "京东" in v or "天猫" in v), key=_platform_rank) or [platform]
    ]
    ads = _load_promotion_metrics(ad_pairs, month_start, day)
    visitors_by_shop = _load_visitor_conversion(shop_platforms, month_start, day)

    # Query SalesOrderLine for MTD & single day
    if sales_agg_cache is not None:
        per_shop_cat, daily_trend_cents = _load_sales_mtd_http(shops, month_start, day, sales_agg=sales_agg_cache)
    else:
        per_shop_cat, daily_trend_cents = _load_sales_mtd(shops, month_start, day)

    def _group_rows_for(cat_map: dict[str, dict[str, dict[str, int]]]) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        tot_mtd_amt = tot_mtd_cost = tot_mtd_qty = 0
        tot_day_amt = tot_day_qty = 0
        # Sort categories by MTD sales descending for clean presentation
        ordered_cats = sorted(
            cat_map.keys(),
            key=lambda c: (-cat_map[c]["mtd"]["amt"], c),
        )
        for cat in ordered_cats:
            mtd_b = cat_map[cat]["mtd"]
            day_b = cat_map[cat]["day"]
            m_amt, m_cost, m_qty = mtd_b["amt"], mtd_b["cost"], mtd_b["qty"]
            d_amt, d_qty = day_b["amt"], day_b["qty"]
            tot_mtd_amt += m_amt
            tot_mtd_cost += m_cost
            tot_mtd_qty += m_qty
            tot_day_amt += d_amt
            tot_day_qty += d_qty
            rows.append(
                {
                    "key": cat,
                    "name": cat,
                    "mtd_qty": m_qty,
                    "mtd_amount": round(m_amt / 100.0, 2),
                    "mtd_margin_rate": _round_opt(_ratio(m_amt - m_cost, m_amt), 6),
                    "day_qty": d_qty,
                    "day_amount": round(d_amt / 100.0, 2),
                    "day_unit_price": _round_opt(_ratio(d_amt / 100.0, d_qty), 2),
                }
            )
        rows.append(
            {
                "key": "total",
                "name": "合计",
                "mtd_qty": tot_mtd_qty,
                "mtd_amount": round(tot_mtd_amt / 100.0, 2),
                "mtd_margin_rate": _round_opt(_ratio(tot_mtd_amt - tot_mtd_cost, tot_mtd_amt), 6),
                "day_qty": tot_day_qty,
                "day_amount": round(tot_day_amt / 100.0, 2),
                "day_unit_price": _round_opt(_ratio(tot_day_amt / 100.0, tot_day_qty), 2),
            }
        )
        return rows

    shop_out: list[dict[str, object]] = []
    total_cat_map: dict[str, dict[str, dict[str, int]]] = defaultdict(
        lambda: {"mtd": defaultdict(int), "day": defaultdict(int)}
    )
    total_trend = [0.0] * day_index
    total_ad_day_cents = total_ad_mtd_cents = total_ad_order_cents = 0
    target_sum_cents = 0
    has_target = False
    targeted_mtd_yuan = 0.0
    promo_weight_num = 0.0
    promo_weight_den = 0.0

    for shop, platform in shop_platforms:
        cat_map = per_shop_cat[shop]
        for cat, windows in cat_map.items():
            for w in ("mtd", "day"):
                for k, v in windows[w].items():
                    total_cat_map[cat][w][k] += v

        groups = _group_rows_for(cat_map)
        mtd_amount = float(groups[-1]["mtd_amount"])

        tinfo = targets[shop]
        target_cents = tinfo["target_cents"]
        target_yuan = round(target_cents / 100.0, 2) if target_cents is not None else None
        promo_target = tinfo["promo_ratio_target"]
        manager = str(tinfo["manager"] or "")
        if target_cents is not None and target_cents > 0:
            target_sum_cents += target_cents
            has_target = True
            targeted_mtd_yuan += mtd_amount
            if promo_target is not None:
                weight_yuan = tinfo["promo_weight_cents"] / 100.0
                promo_weight_num += weight_yuan * float(promo_target)
                promo_weight_den += weight_yuan

        ad = ads[shop]
        ad_day_cents = int(ad["day_spend_cents"])
        ad_mtd_cents = int(ad["mtd_spend_cents"])
        ad_order_cents = int(ad["mtd_order_cents"])
        total_ad_day_cents += ad_day_cents
        total_ad_mtd_cents += ad_mtd_cents
        total_ad_order_cents += ad_order_cents

        ad_day_yuan = round(ad_day_cents / 100.0, 2)
        ad_mtd_yuan = round(ad_mtd_cents / 100.0, 2)
        ad_order_yuan = round(ad_order_cents / 100.0, 2)

        series = [
            round(daily_trend_cents[shop].get(month_start + timedelta(days=i), 0) / 100.0, 2)
            for i in range(day_index)
        ]
        for i, v in enumerate(series):
            total_trend[i] += v

        vinfo = visitors_by_shop[shop]
        selling_platforms = shop_platform_sets.get(shop) or {platform}
        shop_mixed = any("京东" in v for v in selling_platforms) and any("天猫" in v for v in selling_platforms)
        conv_rate = compute_conversion_rate(
            buyers=vinfo["buyers"],
            visitors=vinfo["visitors"],
            has_missing_days=bool(vinfo["has_missing_days"]),
            platforms=selling_platforms,
        )

        shop_out.append(
            {
                "shop": shop,
                "platform": platform,
                "manager": manager,
                "target": target_yuan,
                "promo_ratio_target": _round_opt(promo_target, 6),
                "groups": groups,
                "progress": _round_opt(_ratio(mtd_amount, target_yuan), 6),
                "ad_day": ad_day_yuan,
                "ad_mtd": ad_mtd_yuan,
                "ad_order_mtd": ad_order_yuan,
                "ad_ratio": _round_opt(
                    _ratio(ad_mtd_yuan, mtd_amount if mtd_amount > 0 else None), 6
                ),
                "ad_roi": _round_opt(_ratio(ad_order_yuan, ad_mtd_yuan), 4),
                "visitors": None if shop_mixed else vinfo["visitors"],
                "buyers": vinfo["buyers"],
                "visitor_conversion_rate": conv_rate,
                "missing_days": vinfo["missing_days"],
                "trend": series,
                "flags": {
                    "ad_source": _ad_source(platform, bool(ad["has_source"])),
                    "target_missing": target_yuan is None,
                    "conversion_blank_reason": (
                        "mixed_jd_tmall"
                        if shop_mixed
                        else "missing_days"
                        if vinfo["has_missing_days"]
                        else ("no_visitors" if conv_rate is None else None)
                    ),
                },
            }
        )

    total_groups = _group_rows_for(total_cat_map)
    total_mtd_amount = float(total_groups[-1]["mtd_amount"])
    total_target_yuan = round(target_sum_cents / 100.0, 2) if has_target else None
    total_ad_day_yuan = round(total_ad_day_cents / 100.0, 2)
    total_ad_mtd_yuan = round(total_ad_mtd_cents / 100.0, 2)
    total_ad_order_yuan = round(total_ad_order_cents / 100.0, 2)

    platforms_present = {p for _s, p in shop_platforms if p}.union(*shop_platform_sets.values())
    any_missing_days = any(bool(visitors_by_shop[s]["has_missing_days"]) for s in shops)
    total_visitors = sum(int(visitors_by_shop[s]["visitors"] or 0) for s in shops)
    total_buyers = sum(int(visitors_by_shop[s]["buyers"] or 0) for s in shops)
    total_conv_rate = compute_conversion_rate(
        buyers=total_buyers,
        visitors=total_visitors,
        has_missing_days=any_missing_days,
        platforms=platforms_present,
    )
    normalized_platforms = {
        "京东" if "京东" in p else ("天猫" if "天猫" in p else p)
        for p in platforms_present
    }
    mixed_jd_tmall = {"京东", "天猫"}.issubset(normalized_platforms)

    total_block = {
        "shop": "汇总",
        "platform": "",
        "manager": "",
        "target": total_target_yuan,
        "promo_ratio_target": _round_opt(_ratio(promo_weight_num, promo_weight_den), 6),
        "groups": total_groups,
        "progress": _round_opt(
            _ratio(targeted_mtd_yuan, total_target_yuan if has_target else None), 6
        ),
        "ad_day": total_ad_day_yuan,
        "ad_mtd": total_ad_mtd_yuan,
        "ad_order_mtd": total_ad_order_yuan,
        "ad_ratio": _round_opt(
            _ratio(total_ad_mtd_yuan, total_mtd_amount if total_mtd_amount > 0 else None), 6
        ),
        "ad_roi": _round_opt(_ratio(total_ad_order_yuan, total_ad_mtd_yuan), 4),
        "visitors": (
            None
            if mixed_jd_tmall or all(visitors_by_shop[s]["visitors"] is None for s in shops)
            else total_visitors
        ),
        "buyers": total_buyers,
        "visitor_conversion_rate": total_conv_rate,
        "trend": [round(v, 2) for v in total_trend],
        "flags": {
            "ad_source": "mixed",
            "target_missing": not has_target,
            "mixed_jd_tmall": mixed_jd_tmall,
            "missing_days": any_missing_days,
            "target_unavailable": target_read_failed or any(bool(t.get("target_unavailable")) for t in targets.values()),
            "conversion_blank_reason": (
                "mixed_jd_tmall"
                if mixed_jd_tmall
                else ("missing_days" if any_missing_days else None)
            ),
        },
    }

    readiness = evaluate_readiness(day, now=now, deadline_time=deadline_time)

    return {
        "date": day.isoformat(),
        "month_days": month_days,
        "day_index": day_index,
        "time_progress": time_progress,
        "shops": shop_out,
        "total": total_block,
        "completeness": readiness["completeness"],
        "completeness_labels": readiness["completenessLabels"],
        "readiness": readiness,
    }


def _fmt_money(v: float | None, nd: int = 0) -> str:
    if v is None:
        return "—"
    s = f"{abs(v):,.{nd}f}"
    return f"({s})" if v < 0 else s


def _fmt_pct(v: float | None, nd: int = 2) -> str:
    return "—" if v is None else f"{v * 100:.{nd}f}%"


def _fmt_num(v: float | int | None) -> str:
    if v is None:
        return "—"
    if abs(float(v) - round(float(v))) < 1e-9:
        return f"{int(round(float(v))):,}"
    return f"{float(v):,.1f}"


def _fmt_ad(shop: dict[str, object], key: str, *, pct: bool = False, roi: bool = False) -> str:
    flags = shop.get("flags") or {}
    if flags.get("ad_source") == "none":
        return NA
    val = shop.get(key)
    if val is None:
        return NA
    if pct:
        return _fmt_pct(float(val))
    if roi:
        return f"{float(val):.2f}"
    return _fmt_money(float(val), 2)


_MAX_PNG_CSS_HEIGHT = 7_600


def _compact_block_groups(groups: list[dict[str, object]], max_detail_rows: int) -> list[dict[str, object]]:
    """Fold long-tail category rows into a single rollup row while keeping exact totals."""
    if len(groups) <= 1:
        return list(groups)
    detail = groups[:-1]
    total_row = groups[-1]
    if max_detail_rows <= 0:
        return [total_row]
    if len(detail) <= max_detail_rows:
        return list(groups)
    keep = max(1, max_detail_rows - 1)
    head = list(detail[:keep])
    tail = detail[keep:]
    o_mtd_qty = sum(int(r.get("mtd_qty") or 0) for r in tail)
    o_mtd_amt = round(sum(float(r.get("mtd_amount") or 0.0) for r in tail), 2)
    o_day_qty = sum(int(r.get("day_qty") or 0) for r in tail)
    o_day_amt = round(sum(float(r.get("day_amount") or 0.0) for r in tail), 2)
    # Derive exact margin rate for the folded tail from total minus head where possible
    tail_gross_profit = 0.0
    has_margin = False
    for r in tail:
        mr = r.get("mtd_margin_rate")
        if mr is not None:
            has_margin = True
            tail_gross_profit += float(r.get("mtd_amount") or 0.0) * float(mr)
    other_row = {
        "key": "__other__",
        "name": f"其他品类（{len(tail)}项）",
        "mtd_qty": o_mtd_qty,
        "mtd_amount": o_mtd_amt,
        "mtd_margin_rate": _round_opt(_ratio(tail_gross_profit, o_mtd_amt), 6) if has_margin and o_mtd_amt else None,
        "day_qty": o_day_qty,
        "day_amount": o_day_amt,
        "day_unit_price": _round_opt(_ratio(o_day_amt, o_day_qty), 2),
    }
    return [*head, other_row, total_row]


def render_html(data: dict[str, object]) -> tuple[str, int, int]:
    """Render 18-column HTML report document ready for 2x DPI PNG capture."""
    px_per_unit = 78
    total_units = sum(w for _t, w in COLUMNS)
    width = int(round(total_units * px_per_unit))

    raw_blocks = list(data["shops"]) + [data["total"]]
    readiness = data.get("readiness") or {}
    missing_labels = readiness.get("missingLabels") or []
    notices = []
    if missing_labels:
        notices.append(f"数据未完整提示：缺失模块【{'、'.join(str(m) for m in missing_labels)}】")
    if (data["total"].get("flags") or {}).get("target_unavailable"):
        notices.append("店铺月度目标读取失败，月度目标与完成进度可能不准，仅有目标的店铺可能未列出")
    banner_h = 36 if notices else 0

    def _calc_height(blks: list[dict[str, object]]) -> int:
        n_r = sum(len(blk["groups"]) for blk in blks)
        n_g = max(0, len(blks) - 1)
        return max(260, 64 + banner_h + 52 + n_r * 29 + n_g * 10 + 60)

    blocks = raw_blocks
    height = _calc_height(blocks)
    if height > _MAX_PNG_CSS_HEIGHT:
        for cap in (12, 8, 5, 3, 1, 0):
            candidate = [
                {**blk, "groups": _compact_block_groups(list(blk["groups"]), cap)}
                for blk in raw_blocks
            ]
            cand_h = _calc_height(candidate)
            blocks = candidate
            height = cand_h
            if height <= _MAX_PNG_CSS_HEIGHT:
                break
    # Final defensive clamp if shop count itself is unusually huge
    if height > 15_000:
        height = 15_000

    col_styles = "\n".join(
        f"col:nth-child({idx + 1}){{width:{w * px_per_unit:.1f}px}}"
        for idx, (_title, w) in enumerate(COLUMNS)
    )
    colgroup = "".join("<col>" for _ in COLUMNS)
    header_cells = "".join(
        f"<th>{html.escape(title).replace(chr(10), '<br>')}</th>"
        for title, _w in COLUMNS
    )

    body_sections: list[str] = []
    for bi, shop in enumerate(blocks):
        is_total_shop = bi == len(blocks) - 1
        gs = shop["groups"]
        rowspan = len(gs)
        face_shop = (
            SHOP_COLORS["total_row"]
            if is_total_shop
            else shop_face(str(shop["shop"]), str(shop.get("platform") or ""))
        )
        spark_svg = build_sparkline_svg(
            list(shop.get("trend") or []),
            SHOP_COLORS["trend"],
            width=148,
            height=40,
            fill_area=True,
            aria_label=f"{shop['shop']} 销售趋势",
        )
        span_bg_total = SHOP_COLORS["total_row"] if is_total_shop else SHOP_COLORS["white"]
        span_bg_mgr = SHOP_COLORS["total_row"] if is_total_shop else SHOP_COLORS["col_manager"]

        rows_html: list[str] = []
        for ri, g in enumerate(gs):
            is_last = ri == rowspan - 1
            body_bg = (
                SHOP_COLORS["total_row"]
                if is_last
                else (SHOP_COLORS["total_light"] if is_total_shop else SHOP_COLORS["white"])
            )
            cat_bg = (
                SHOP_COLORS["total_row"]
                if is_last
                else (SHOP_COLORS["total_light"] if is_total_shop else SHOP_COLORS["col_manager"])
            )
            row_cls = "sum-row" if (is_last or is_total_shop) else "detail-row"

            def _td(val_html: str, bg: str, *, neg: bool = False, extra_cls: str = "", rspan: int = 1) -> str:
                cls_parts = [c for c in (extra_cls, "neg" if neg else "") if c]
                cls_attr = f' class="{" ".join(cls_parts)}"' if cls_parts else ""
                rs_attr = f' rowspan="{rspan}"' if rspan > 1 else ""
                return f'<td{rs_attr}{cls_attr} style="background:{bg}">{val_html}</td>'

            cells: list[str] = []
            if ri == 0:
                mgr_text = html.escape(str(shop.get("manager") or ("" if is_total_shop else NA)))
                target_text = NA if shop.get("target") is None else _fmt_money(float(shop["target"]))
                cells.append(_td(html.escape(str(shop["shop"])), face_shop, extra_cls="shop-col", rspan=rowspan))
                cells.append(_td(mgr_text, span_bg_mgr, rspan=rowspan))
                cells.append(_td(html.escape(target_text), span_bg_mgr, rspan=rowspan))

            mtd_qty = g.get("mtd_qty") or 0
            mtd_amt = g.get("mtd_amount") or 0
            day_qty = g.get("day_qty") or 0
            day_amt = g.get("day_amount") or 0
            day_price = g.get("day_unit_price") or 0

            cells.append(_td(html.escape(str(g["name"])), cat_bg))
            cells.append(_td(html.escape(_fmt_num(g["mtd_qty"])), body_bg, neg=mtd_qty < 0))
            cells.append(_td(html.escape(_fmt_money(g["mtd_amount"])), body_bg, neg=mtd_amt < 0))
            cells.append(_td(html.escape(_fmt_pct(g["mtd_margin_rate"])), body_bg))

            if ri == 0:
                prog = shop.get("progress")
                cells.append(
                    _td(
                        html.escape(_fmt_pct(prog, 0)),
                        span_bg_total,
                        neg=(prog is not None and prog < 0),
                        rspan=rowspan,
                    )
                )
                cells.append(
                    _td(
                        html.escape(_fmt_pct(float(data["time_progress"]), 0)),
                        span_bg_total,
                        rspan=rowspan,
                    )
                )

            cells.append(_td(html.escape(_fmt_num(g["day_qty"])), body_bg, neg=day_qty < 0))
            cells.append(_td(html.escape(_fmt_money(g["day_amount"])), body_bg, neg=day_amt < 0))
            cells.append(_td(html.escape(_fmt_money(g["day_unit_price"])), body_bg, neg=day_price < 0))

            if ri == 0:
                promo_tgt = (
                    NA
                    if shop.get("promo_ratio_target") is None
                    else _fmt_pct(float(shop["promo_ratio_target"]))
                )
                cells.append(_td(html.escape(_fmt_ad(shop, "ad_day")), span_bg_total, rspan=rowspan))
                cells.append(_td(html.escape(_fmt_ad(shop, "ad_mtd")), span_bg_total, rspan=rowspan))
                cells.append(_td(html.escape(_fmt_ad(shop, "ad_ratio", pct=True)), span_bg_total, rspan=rowspan))
                cells.append(_td(html.escape(_fmt_ad(shop, "ad_roi", roi=True)), span_bg_total, rspan=rowspan))
                cells.append(_td(html.escape(promo_tgt), span_bg_total, rspan=rowspan))
                cells.append(_td(spark_svg, span_bg_total, extra_cls="trend-col", rspan=rowspan))

            rows_html.append(f'<tr class="{row_cls}">{"".join(cells)}</tr>')

        if bi < len(blocks) - 1:
            rows_html.append(f'<tr class="gap-row"><td colspan="{len(COLUMNS)}"></td></tr>')
        body_sections.append("".join(rows_html))

    missing_banner = ""
    if notices:
        missing_banner = f'<div class="missing-banner">{html.escape("；".join(notices))}</div>'

    total_conv = data["total"].get("visitor_conversion_rate")
    conv_reason = (data["total"].get("flags") or {}).get("conversion_blank_reason")
    if total_conv is not None:
        conv_note = f"汇总访客转化率：{_fmt_pct(float(total_conv))}"
    elif conv_reason == "mixed_jd_tmall":
        conv_note = "汇总访客转化率：—（京东与天猫访客口径不同，混合汇总置空）"
    elif conv_reason == "missing_days":
        conv_note = "汇总访客转化率：—（存在缺失天，置空不可比）"
    else:
        conv_note = "汇总访客转化率：—"

    document = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<style>
*{{box-sizing:border-box}}
html,body{{margin:0;padding:0;background:#fff;color:#000;font-family:{FONT_STACK}}}
.sheet{{width:{width}px;padding:8px 8px 12px;background:#fff}}
.title{{text-align:center;font-size:20px;font-weight:700;line-height:40px;margin:0 0 6px}}
.missing-banner{{margin:0 0 6px;padding:6px 12px;background:#FFF1F0;border:1px solid #FFA39E;color:#CF1322;font-size:12px;font-weight:700;text-align:center}}
table{{width:100%;border-collapse:collapse;table-layout:fixed}}
{col_styles}
th,td{{border:1px solid {SHOP_COLORS['grid']};text-align:center;vertical-align:middle;font-size:12px;padding:2px 4px;overflow:hidden}}
thead th{{height:46px;background:{SHOP_COLORS['header']};font-weight:700;line-height:1.25}}
tr.detail-row td,tr.sum-row td{{height:26px}}
tr.sum-row td,td.shop-col{{font-weight:700}}
td.neg{{color:{SHOP_COLORS['neg']}}}
td.trend-col{{padding:2px 6px}}
td.trend-col svg{{display:block;width:100%;height:38px}}
tr.gap-row td{{height:8px;border:none;background:#fff;padding:0}}
.footnote{{display:flex;justify-content:space-between;align-items:center;padding:8px 4px 0;font-size:11px;color:#595959}}
</style>
</head>
<body>
<main class="sheet">
<h1 class="title">自品牌项目组 销售额日报表 {html.escape(str(data['date']))}</h1>
{missing_banner}
<table>
<colgroup>{colgroup}</colgroup>
<thead><tr>{header_cells}</tr></thead>
<tbody>{"".join(body_sections)}</tbody>
</table>
<div class="footnote">
<span>口径：吉客云 ERP 净销量/净销售额（不含配件及赠品配件，剔除刷刷仓）· 京准通/阿里妈妈推广</span>
<span>{html.escape(conv_note)}</span>
</div>
</main>
</body>
</html>"""
    return document, width, height


def render_png(data: dict[str, object], *, scale_factor: int = 2) -> bytes:
    """Render 18-column daily sales report to 2x DPI PNG bytes via headless Chrome."""
    document, width, height = render_html(data)
    png_bytes, _meta = render_html_to_png_bytes(
        document,
        width=width,
        height=height,
        scale_factor=scale_factor,
        error_label="销售额日报 PNG",
    )
    return png_bytes


def run_daily_sales_report(
    report_date: date | datetime | str | None = None,
    *,
    dry_run: bool = False,
    force: bool = False,
    output_path: str | Path | None = None,
    now: datetime | None = None,
    deadline_time: time | None = None,
) -> dict[str, object]:
    """Callable entrypoint for management command & M9 dingtalk_schedules (`daily_sales_report`)."""
    day = _as_date(report_date)
    readiness = evaluate_readiness(day, now=now, deadline_time=deadline_time)

    if not force and not dry_run and readiness["action"] == "wait":
        return {
            "status": "waiting",
            "sent": False,
            "date": day.isoformat(),
            "readiness": readiness,
            "completeness": readiness["completeness"],
            "missingSources": readiness["missingSources"],
            "reason": readiness["reason"],
        }

    data = build(day, now=now, deadline_time=deadline_time)
    png_bytes = render_png(data, scale_factor=2)
    px_w = int.from_bytes(png_bytes[16:20], "big")
    px_h = int.from_bytes(png_bytes[20:24], "big")

    saved_path = None
    if output_path:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(png_bytes)
        saved_path = str(dest.resolve())

    result: dict[str, object] = {
        "status": "dry_run_ok" if dry_run else ("ready_with_missing_warning" if readiness["missingSources"] else "ready"),
        "sent": False,
        "date": data["date"],
        "bytes": len(png_bytes),
        "pixelWidth": px_w,
        "pixelHeight": px_h,
        "outputPath": saved_path,
        "completeness": data["completeness"],
        "missingSources": readiness["missingSources"],
        "readiness": readiness,
        "data": data,
        "png": png_bytes,
    }
    return result
