"""Stage 3-C: JZT Autopilot patrol, mandatory 7-day dry_run shadow ledger & one-way fuse."""
from __future__ import annotations

import json
import os
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Count, Max, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import jzt_economics, jzt_maturity, jzt_negatives
from .errors import NetshopApiError
from .import_service import assert_active_authority
from .models import JztAutopilotConfig, JztNegativeTicket, JztPatrolRun, NetshopRow


_EXCL_PREFIX = "EXCL|"
SHADOW_MIN_DAYS = 7
INTRADAY_SPIKE_RATIO = Decimal("1.50")
DOWNGRADE_ACTIONS = frozenset({"bid_down", "budget_down", "pause", "negative_keyword"})
SCALE_UP_ACTIONS = frozenset({"bid_up", "budget_up", "add_keyword", "plan_create"})
NEGATIVE_MIN_CLICKS = 10


def _jd_store_registry() -> dict[str, dict[str, object]]:
    """Load JD store registry from config/jd-store-accounts.json keyed by canonical shopName."""
    reg_path = Path(__file__).resolve().parents[2] / "config" / "jd-store-accounts.json"
    out: dict[str, dict[str, object]] = {}
    try:
        raw = json.loads(reg_path.read_text(encoding="utf-8"))
        for item in raw.get("stores", []) if isinstance(raw, dict) else []:
            if (
                isinstance(item, dict)
                and item.get("platform") == "京东"
                and isinstance(item.get("shopName"), str)
                and item["shopName"].strip()
            ):
                out[item["shopName"].strip()] = item
    except (OSError, ValueError):
        pass
    return out


def normalize_jzt_shop_name(raw_shop_name: str) -> str:
    """Normalize `京东-志高商用设备旗舰店` / `志高商用设备旗舰店` to canonical Netshop shop_name."""
    text = str(raw_shop_name or "").strip()
    if not text:
        return ""
    for prefix in ("京东-", "JD-", "jd-"):
        if text.startswith(prefix):
            stripped = text[len(prefix) :].strip()
            if stripped:
                return stripped
    return text


def active_jzt_promotion_stores() -> list[tuple[str, str]]:
    """Return [(shop_name, shop_id)] for JD stores with active JZT promotion."""
    reg = _jd_store_registry()
    active: list[tuple[str, str]] = []
    for sname, info in reg.items():
        if info.get("enabled", True) is False:
            continue
        if str(info.get("promotionStatus") or "active") == "active":
            active.append((sname, str(info.get("shopId") or "").strip()))
    if not active:
        active = [
            ("志高商用设备旗舰店", "701455"),
            ("志高切肉机旗舰店", "745866"),
        ]
    return sorted(active, key=lambda kv: kv[0])


def get_or_create_config(
    shop_name: str,
    *,
    account_id: str = "",
    enabled_default: bool = False,
) -> JztAutopilotConfig:
    canonical_shop = normalize_jzt_shop_name(shop_name)
    if not canonical_shop:
        raise NetshopApiError("shopName 不能为空", code="invalid_request", status=400)
    if not account_id:
        reg_entry = _jd_store_registry().get(canonical_shop)
        if reg_entry:
            account_id = str(reg_entry.get("shopId") or "").strip()
    cfg, _created = JztAutopilotConfig.objects.get_or_create(
        shop_name=canonical_shop,
        defaults={
            "account_id": account_id,
            "dry_run": True,
            "shadow_started_at": timezone.now(),
            "enabled": bool(enabled_default),
        },
    )
    return cfg


def ensure_default_shadow_configs(*, now=None) -> list[JztAutopilotConfig]:
    """Auto-initialize `dry_run=True, enabled=True` shadow configs for active JD promotion stores."""
    now = now or timezone.now()
    created_or_loaded: list[JztAutopilotConfig] = []
    for sname, shop_id in active_jzt_promotion_stores():
        cfg, _ = JztAutopilotConfig.objects.get_or_create(
            shop_name=sname,
            defaults={
                "account_id": shop_id,
                "dry_run": True,
                "shadow_started_at": now,
                "enabled": True,
            },
        )
        created_or_loaded.append(cfg)
    return created_or_loaded


def oauth_credentials_configured(config: JztAutopilotConfig | None = None) -> bool:
    """Return True only when real JZT Open-Platform OAuth credentials exist on host."""
    app_key = os.getenv("TERUISI_JZT_APP_KEY", "").strip()
    app_secret = os.getenv("TERUISI_JZT_APP_SECRET", "").strip()
    access_token = os.getenv("TERUISI_JZT_ACCESS_TOKEN", "").strip()
    if app_key and app_secret and access_token:
        return True
    tokens_raw = os.getenv("TERUISI_JZT_OAUTH_TOKENS_JSON", "").strip()
    if tokens_raw:
        try:
            data = json.loads(tokens_raw)
        except ValueError:
            data = None
        if isinstance(data, dict) and config is not None:
            entry = data.get(config.shop_name) or (data.get(config.account_id) if config.account_id else None)
            if isinstance(entry, dict) and str(entry.get("accessToken") or entry.get("access_token") or "").strip():
                return True
    return False


def data_readiness(shop_name: str, as_of: date | None = None, *, platform: str = "京东") -> dict[str, object]:
    """Require both jd_promotion and jd_search_words up to yesterday before live decisions."""
    as_of = as_of or timezone.localdate()
    yesterday = as_of - timedelta(days=1)
    promo_latest = (
        NetshopRow.objects.filter(
            source="jd_promotion",
            dataset="ad",
            platform=platform,
            shop_name=shop_name,
        )
        .exclude(source_row_key__startswith=_EXCL_PREFIX)
        .aggregate(d=Max("business_date"))["d"]
    )
    search_latest = (
        NetshopRow.objects.filter(
            source="jd_search_words",
            dataset="search_words_daily",
            platform=platform,
            shop_name=shop_name,
        )
        .exclude(source_row_key__startswith=_EXCL_PREFIX)
        .aggregate(d=Max("business_date"))["d"]
    )
    sku_latest = (
        NetshopRow.objects.filter(
            source="jd_sku_daily",
            dataset="sku_daily",
            platform=platform,
            shop_name=shop_name,
        )
        .exclude(source_row_key__startswith=_EXCL_PREFIX)
        .aggregate(d=Max("business_date"))["d"]
    )

    notes: list[str] = []
    if not promo_latest or promo_latest < yesterday.isoformat():
        notes.append(f"jd_promotion 最新日期 {promo_latest or '无'}，需要 ≥ {yesterday.isoformat()}")
    if not search_latest or search_latest < yesterday.isoformat():
        notes.append(f"jd_search_words 最新日期 {search_latest or '无'}，需要 ≥ {yesterday.isoformat()}")

    return {
        "ok": not notes,
        "promotionLatest": promo_latest,
        "searchWordsLatest": search_latest,
        "skuDailyLatest": sku_latest,
        "required": yesterday.isoformat(),
        "note": "；".join(notes) if notes else "双源数据已就绪",
    }


def check_intraday_budget_spike(
    config: JztAutopilotConfig,
    *,
    current_day_spend_cents: int | None,
    current_day_budget_cents: int | None = None,
    zero_order_days: int = 0,
) -> dict[str, object]:
    """Only >150% daily budget spend triggers budget spike guard.

    Intraday or short-term (<=3d) zero orders NEVER triggers keyword killing or budget fuse.
    """
    budget = current_day_budget_cents if current_day_budget_cents is not None else int(config.max_total_day_budget_cents or 0)
    spend = int(current_day_spend_cents or 0)
    threshold_cents = int((Decimal(budget) * INTRADAY_SPIKE_RATIO)) if budget > 0 else 0
    spike = bool(budget > 0 and spend > threshold_cents)
    return {
        "spikeDetected": spike,
        "currentSpendCents": spend,
        "dailyBudgetCents": budget,
        "spikeThresholdCents": threshold_cents,
        "zeroOrderDays": int(zero_order_days),
        "zeroOrderKillBlocked": True,
        "note": (
            f"当日花费 {spend / 100:.2f} 元超过日预算 {budget / 100:.2f} 元的 150%（阈值 {threshold_cents / 100:.2f} 元）"
            if spike
            else "日内预算正常（严禁因日内或连续3日0单直接杀词）"
        ),
    }


def _qualified_shadow_dates(config: JztAutopilotConfig) -> tuple[int, list[str]]:
    """Return (total_shadow_runs, sorted distinct patrol_dates with status=shadow_logged & readiness.ok=True)."""
    runs = list(
        JztPatrolRun.objects.filter(
            config=config,
            dry_run=True,
            status="shadow_logged",
        ).values_list("patrol_date", "mature_roi_payload")
    )
    ready_dates: set[str] = set()
    for pdate, roi_payload in runs:
        if not pdate or not isinstance(roi_payload, dict):
            continue
        readiness = roi_payload.get("readiness")
        if isinstance(readiness, dict) and readiness.get("ok") is True:
            ready_dates.add(str(pdate))
    return len(runs), sorted(ready_dates)


def check_live_write_gate(
    config: JztAutopilotConfig,
    *,
    now=None,
    oauth_dispatcher: Callable[..., Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Block live OAuth writes unless dry_run=False, >=7 distinct ready shadow_logged days, and real OAuth client."""
    now = now or timezone.now()
    reasons: list[str] = []
    if config.dry_run:
        reasons.append("shadow_dry_run_enabled")

    shadow_days = 0.0
    if config.shadow_started_at is None:
        reasons.append("shadow_not_started")
    else:
        shadow_days = (now - config.shadow_started_at).total_seconds() / 86400.0
        if shadow_days < SHADOW_MIN_DAYS:
            reasons.append("shadow_period_lt_7_days")

    shadow_runs, qualified_dates = _qualified_shadow_dates(config)
    if shadow_runs < 1:
        reasons.append("no_shadow_patrol_runs")
    if len(qualified_dates) < SHADOW_MIN_DAYS:
        reasons.append("shadow_ready_days_lt_7")

    oauth_ok = oauth_credentials_configured(config)
    has_dispatcher = callable(oauth_dispatcher)
    if not oauth_ok:
        reasons.append("oauth_credentials_missing")
        live_dispatch_supported = False
        live_dispatch_reason: str | None = "oauth_credentials_missing"
    elif not has_dispatcher:
        reasons.append("oauth_client_not_configured")
        live_dispatch_supported = False
        live_dispatch_reason = "oauth_client_not_configured"
    else:
        live_dispatch_supported = True
        live_dispatch_reason = None

    return {
        "allowed": not reasons and live_dispatch_supported,
        "liveDispatchSupported": live_dispatch_supported,
        "reason": live_dispatch_reason or (reasons[0] if reasons else None),
        "reasons": reasons,
        "dryRun": bool(config.dry_run),
        "shadowDaysElapsed": round(shadow_days, 2),
        "shadowMinDays": SHADOW_MIN_DAYS,
        "shadowRunsCount": shadow_runs,
        "qualifiedShadowDaysCount": len(qualified_dates),
        "qualifiedShadowDates": qualified_dates,
        "oauthConfigured": oauth_ok,
        "executionMode": "live_oauth_dispatch" if (not reasons and live_dispatch_supported) else "shadow_or_manual_export",
    }


def _would_fuse_result(fuse_kind: str, reason: str) -> dict[str, object]:
    return {
        "fusedBefore": False,
        "fused": False,
        "wouldFuse": True,
        "changed": False,
        "fuseKind": fuse_kind,
        "allowedActions": ["downgrade_only"],
        "note": f"本应熔断（试算，未改熔断状态）：{reason}",
    }


def evaluate_fuse(
    config: JztAutopilotConfig,
    *,
    as_of: date | None = None,
    roi_value: float | None = None,
    roi_known: bool | None = None,
    intraday_spend_cents: int | None = None,
    day_budget_cents: int | None = None,
    now=None,
    persist: bool = True,
) -> dict[str, object]:
    """Strictly one-way fuse: False -> True only. Requires human admin reset_fuse to clear.

    With persist=False (trial run) the config is never written; a fuse that would trip is
    reported as wouldFuse.
    """
    now = now or timezone.now()
    as_of = as_of or timezone.localtime(now).date()

    if config.fused:
        return {
            "fusedBefore": True,
            "fused": True,
            "changed": False,
            "fuseKind": config.fuse_kind,
            "allowedActions": ["downgrade_only"],
            "note": f"熔断中（{config.fuse_kind or 'unknown'}）：{config.fuse_reason}；仅允许降档动作，需管理员人工解除。",
        }

    # 1) Intraday budget spike > 150%
    if intraday_spend_cents is not None:
        spike = check_intraday_budget_spike(
            config,
            current_day_spend_cents=intraday_spend_cents,
            current_day_budget_cents=day_budget_cents,
        )
        if spike["spikeDetected"]:
            reason = str(spike["note"])[:500]
            if not persist:
                return _would_fuse_result("budget", reason)
            updated = JztAutopilotConfig.objects.filter(pk=config.pk, fused=False).update(
                fused=True,
                fused_at=now,
                fuse_kind="budget",
                fuse_reason=reason,
            )
            config.refresh_from_db()
            return {
                "fusedBefore": False,
                "fused": bool(config.fused),
                "changed": bool(updated),
                "fuseKind": config.fuse_kind,
                "allowedActions": ["downgrade_only"],
                "note": reason,
            }

    # 2) Matured ROI fuse check (skip ROI re-fuse on the exact day an admin manually reset it)
    # Use [matured_cutoff - (W - 1), matured_cutoff] (default [T-28, T-15]) so all W days are matured!
    if roi_known is None:
        window_days = max(1, int(config.roi_fuse_window_days or 14))
        date_to = jzt_maturity.matured_cutoff(as_of)
        date_from = date_to - timedelta(days=window_days - 1)
        summary = jzt_maturity.window_maturity_summary(config.shop_name, date_from, date_to, as_of=as_of)
        roi_known = bool(summary["roiKnown"])
        roi_value = summary["maturedRoi"]  # type: ignore[assignment]

    if not roi_known or roi_value is None:
        return {
            "fusedBefore": False,
            "fused": False,
            "changed": False,
            "fuseKind": "",
            "allowedActions": ["downgrade_only", "scale_up"],
            "note": "成熟 ROI 未知，不做误熔断",
        }

    if config.fuse_reset_at and timezone.localtime(config.fuse_reset_at).date() == as_of:
        return {
            "fusedBefore": False,
            "fused": False,
            "changed": False,
            "fuseKind": "",
            "allowedActions": ["downgrade_only", "scale_up"],
            "note": "今日已人工解除熔断，当天不再按 ROI 重新熔断",
        }

    threshold = float(config.roi_fuse_threshold)
    if float(roi_value) >= threshold:
        return {
            "fusedBefore": False,
            "fused": False,
            "changed": False,
            "fuseKind": "",
            "allowedActions": ["downgrade_only", "scale_up"],
            "note": f"成熟 ROI {float(roi_value):.2f} ≥ 阈值 {threshold:.2f}",
        }

    reason = f"近 {config.roi_fuse_window_days} 天成熟 ROI {float(roi_value):.2f} < 熔断阈值 {threshold:.2f}"
    if not persist:
        return _would_fuse_result("roi", reason)
    updated = JztAutopilotConfig.objects.filter(pk=config.pk, fused=False).update(
        fused=True,
        fused_at=now,
        fuse_kind="roi",
        fuse_reason=reason,
    )
    config.refresh_from_db()
    return {
        "fusedBefore": False,
        "fused": bool(config.fused),
        "changed": bool(updated),
        "fuseKind": config.fuse_kind,
        "allowedActions": ["downgrade_only"],
        "note": reason,
    }


def reset_fuse(
    config: JztAutopilotConfig,
    admin_email: str,
    *,
    role: str = "admin",
    scope: object = None,
    reason: str = "",
    now=None,
) -> JztAutopilotConfig:
    """Explicit human L1 admin action required to clear fuse."""
    if role != "admin" or scope is not None:
        raise NetshopApiError("仅无数据范围限制的超级管理员可解除京准通熔断", code="access_denied", status=403)
    actor = str(admin_email or "").strip().lower()
    if not actor:
        raise NetshopApiError("解除熔断必须记录人工管理员邮箱", code="invalid_request", status=400)
    now = now or timezone.now()
    merged_reason = ((config.fuse_reason or "") + (f"（人工解除：{reason}）" if reason else "（人工解除）"))[:500]
    JztAutopilotConfig.objects.filter(pk=config.pk).update(
        fused=False,
        fuse_reset_at=now,
        fuse_reset_by=actor,
        fuse_reason=merged_reason,
    )
    config.refresh_from_db()
    return config


def classify_action_direction(action_type: str) -> str:
    act = str(action_type or "").strip().lower()
    if act in DOWNGRADE_ACTIONS:
        return "downgrade"
    return "scale_up"


def filter_proposals_by_fuse(
    config: JztAutopilotConfig,
    proposals: Sequence[Mapping[str, object]],
    *,
    would_fuse: bool = False,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Allow downgrade-only proposals when fused (or, in a trial run, when it would be)."""
    allowed: list[dict[str, object]] = []
    blocked: list[dict[str, object]] = []
    for p in proposals:
        item = dict(p)
        direction = classify_action_direction(str(item.get("actionType") or ""))
        item["direction"] = direction
        if (config.fused or would_fuse) and direction != "downgrade":
            item["blockedByFuse"] = True
            blocked.append(item)
        else:
            item["blockedByFuse"] = False
            allowed.append(item)
    return allowed, blocked


def _discover_negative_candidates_from_reports(
    shop_name: str,
    *,
    as_of: date,
    window_days: int = 14,
    min_clicks: int = NEGATIVE_MIN_CLICKS,
    platform: str = "京东",
) -> list[dict[str, object]]:
    """Find search terms with significant clicks (>=10) and 0 orders in matured window.

    Never kills terms on intraday or 3-day 0 orders: enforces the default matured
    cutoff (14 days, i.e. business dates <= T-15), so attribution has finished.
    """
    cutoff = jzt_maturity.matured_cutoff(as_of)
    date_from = cutoff - timedelta(days=max(7, window_days) - 1)
    base_qs = (
        NetshopRow.objects.filter(
            source="jd_promotion",
            dataset="ad",
            platform=platform,
            shop_name=shop_name,
            business_date__gte=date_from.isoformat(),
            business_date__lte=cutoff.isoformat(),
            clicks__gt=0,
        )
        .exclude(source_row_key__startswith=_EXCL_PREFIX)
    )
    agg: dict[tuple[str, str], dict[str, object]] = defaultdict(
        lambda: {"clicks": 0, "spendCents": 0, "orders": 0, "days": set()}
    )
    if connection.vendor == "postgresql":
        grouped_terms = (
            base_qs.annotate(
                _term=KeyTextTransform("搜索词", "raw_json"),
                _plan=Coalesce(
                    KeyTextTransform("计划ID", "raw_json"),
                    KeyTextTransform("planId", "raw_json"),
                ),
            )
            .exclude(_term__isnull=True)
            .exclude(_term__in=["", "-", "—"])
            .values("_plan", "_term")
            .annotate(
                total_clicks=Sum("clicks"),
                total_spend=Sum("spend_cents"),
                total_orders=Sum("net_orders"),
                day_count=Count("business_date", distinct=True),
            )
            .filter(total_orders=0, total_clicks__gte=min_clicks, day_count__gte=4)
        )
        by_campaign: dict[str, list[dict[str, object]]] = defaultdict(list)
        for item in grouped_terms:
            term = str(item.get("_term") or "").strip()
            if not term or term in {"-", "—"}:
                continue
            plan_id = str(item.get("_plan") or "default").strip() or "default"
            by_campaign[plan_id].append(
                {
                    "word": term,
                    "match": "exact",
                    "clicks": int(item.get("total_clicks") or 0),
                    "costCents": int(item.get("total_spend") or 0),
                    "orders": 0,
                    "window": f"{date_from.isoformat()}~{cutoff.isoformat()}",
                }
            )
        return [
            {
                "campaign_id": cid,
                "adgroup_id": "",
                "words": sorted(words, key=lambda w: (-int(w["clicks"]), str(w["word"])))[:30],
                "reason": f"成熟窗口内点击 ≥ {min_clicks} 且成交 0 单",
            }
            for cid, words in sorted(by_campaign.items())
        ]

    for bdate, clicks, spend_cents, orders, raw_json in base_qs.values_list(
        "business_date", "clicks", "spend_cents", "net_orders", "raw_json"
    ):
        raw = raw_json if isinstance(raw_json, dict) else {}
        term = str(raw.get("搜索词") or "").strip()
        if not term or term in {"-", "—"}:
            continue
        plan_id = str(raw.get("计划ID") or raw.get("planId") or "default").strip() or "default"
        bucket = agg[(plan_id, term)]
        bucket["clicks"] = int(bucket["clicks"]) + int(clicks or 0)
        bucket["spendCents"] = int(bucket["spendCents"]) + int(spend_cents or 0)
        bucket["orders"] = int(bucket["orders"]) + int(orders or 0)
        bucket["days"].add(bdate)  # type: ignore[union-attr]

    by_campaign: dict[str, list[dict[str, object]]] = defaultdict(list)
    for (plan_id, term), stats in sorted(agg.items()):
        if int(stats["orders"]) == 0 and int(stats["clicks"]) >= min_clicks and len(stats["days"]) >= 4:  # type: ignore[arg-type]
            by_campaign[plan_id].append(
                {
                    "word": term,
                    "match": "exact",
                    "clicks": stats["clicks"],
                    "costCents": stats["spendCents"],
                    "orders": 0,
                    "window": f"{date_from.isoformat()}~{cutoff.isoformat()}",
                }
            )
    return [
        {
            "campaign_id": cid,
            "adgroup_id": "",
            "words": words[:30],
            "reason": f"成熟窗口内点击 ≥ {min_clicks} 且成交 0 单",
        }
        for cid, words in sorted(by_campaign.items())
    ]


def run_daily_patrol(
    *,
    shop_name: str | None = None,
    as_of: date | None = None,
    dry_run: bool | None = None,
    intraday_spend_cents: int | None = None,
    day_budget_cents: int | None = None,
    candidate_negatives: Sequence[Mapping[str, object]] | None = None,
    extra_proposals: Sequence[Mapping[str, object]] | None = None,
    extra_natural_terms: Sequence[str] | None = None,
    extra_cs_terms: Sequence[str] | None = None,
    now=None,
) -> dict[str, object]:
    """Deterministic daily JZT patrol entrypoint (callable by M9 dingtalk_schedules.py)."""
    now = now or timezone.now()
    as_of = as_of or timezone.localtime(now).date()

    if shop_name:
        configs = [get_or_create_config(shop_name, enabled_default=True)]
    else:
        if not JztAutopilotConfig.objects.exists():
            ensure_default_shadow_configs(now=now)
        configs = list(JztAutopilotConfig.objects.filter(enabled=True).order_by("id"))

    results: list[dict[str, object]] = []
    for cfg in configs:
        if cfg.dry_run and cfg.shadow_started_at is None:
            cfg.shadow_started_at = now
            cfg.save(update_fields=["shadow_started_at"])

        live_gate = check_live_write_gate(cfg, now=now)
        effective_dry_run = True if (dry_run is True or not live_gate["allowed"]) else bool(cfg.dry_run)
        # Saving fuse and ticket state depends only on whether this is a trial. The gate above
        # decides automatic dispatch, which the patrol never has, so it must not decide this.
        persist = not (dry_run is True or cfg.dry_run)

        patrol_run = JztPatrolRun.objects.create(
            config=cfg,
            patrol_date=as_of.isoformat(),
            dry_run=effective_dry_run,
            status="running",
        )

        # A trial run writes its shadow ledger below but leaves ticket and fuse state alone.
        verification = jzt_negatives.verify_negative_tickets(cfg, as_of=as_of, persist=persist)
        readiness = data_readiness(cfg.shop_name, as_of=as_of)
        window_days = max(1, int(cfg.roi_fuse_window_days or 14))
        date_to = jzt_maturity.matured_cutoff(as_of)
        date_from = date_to - timedelta(days=window_days - 1)
        maturity_summary = jzt_maturity.window_maturity_summary(cfg.shop_name, date_from, date_to, as_of=as_of)
        be_margin = jzt_economics.breakeven_from_margin_bps(target_margin_bps=cfg.target_margin_bps)
        mature_roi_payload = {
            **maturity_summary,
            "breakeven": be_margin,
            "readiness": readiness,
        }

        fuse_res = evaluate_fuse(
            cfg,
            as_of=as_of,
            roi_value=maturity_summary["maturedRoi"],  # type: ignore[arg-type]
            roi_known=bool(maturity_summary["roiKnown"]),
            intraday_spend_cents=intraday_spend_cents,
            day_budget_cents=day_budget_cents,
            now=now,
            persist=persist,
        )

        raw_negatives = (
            list(candidate_negatives)
            if candidate_negatives is not None
            else _discover_negative_candidates_from_reports(cfg.shop_name, as_of=as_of)
        )
        neg_result = (
            jzt_negatives.create_negative_tickets(
                cfg,
                raw_negatives,
                patrol_run=patrol_run,
                as_of=as_of,
                force_shadow=effective_dry_run,
                extra_natural_terms=extra_natural_terms,
                extra_cs_terms=extra_cs_terms,
            )
            if raw_negatives
            else {"tickets": [], "ticketIds": [], "allowedItems": [], "blockedProtected": [], "draft": None}
        )

        proposals: list[dict[str, object]] = []
        for item in neg_result["allowedItems"]:  # type: ignore[attr-defined]
            proposals.append(
                {
                    "actionType": "negative_keyword",
                    "campaignId": item["campaign_id"],
                    "adgroupId": item["adgroup_id"],
                    "words": item["words"],
                    "reason": item["reason"],
                }
            )
        if extra_proposals:
            proposals.extend(dict(p) for p in extra_proposals)

        allowed_proposals, blocked_by_fuse = filter_proposals_by_fuse(
            cfg, proposals, would_fuse=bool(fuse_res.get("wouldFuse"))
        )
        if effective_dry_run:
            run_status = "shadow_logged"
        elif cfg.fused and not allowed_proposals:
            run_status = "fused_skipped"
        elif neg_result["draft"] is not None:
            run_status = "pending_confirm"
        else:
            run_status = "applied"

        patrol_run.status = run_status
        patrol_run.mature_roi_payload = mature_roi_payload
        patrol_run.proposals_json = [*allowed_proposals, *blocked_by_fuse]
        patrol_run.verification_json = verification
        patrol_run.completed_at = timezone.now()
        patrol_run.save(
            update_fields=[
                "status",
                "mature_roi_payload",
                "proposals_json",
                "verification_json",
                "completed_at",
            ]
        )

        results.append(
            {
                "shopName": cfg.shop_name,
                "patrolRunId": patrol_run.id,
                "patrolDate": as_of.isoformat(),
                "dryRun": effective_dry_run,
                "status": run_status,
                "liveGate": live_gate,
                "readiness": readiness,
                "matureRoi": mature_roi_payload,
                "fuse": fuse_res,
                "allowedProposals": allowed_proposals,
                "blockedByFuse": blocked_by_fuse,
                "ticketIds": neg_result["ticketIds"],
                "blockedProtectedTerms": neg_result["blockedProtected"],
                "negativeDraft": neg_result["draft"],
                "verification": verification,
            }
        )

    return {
        "ok": True,
        "patrolDate": as_of.isoformat(),
        "runCount": len(results),
        "runs": results,
    }


JZT_ADMIN_RISK_CONTROL_KEYS = frozenset(
    {
        "roiFuseThreshold",
        "roiFuseWindowDays",
        "maxTotalDayBudgetCents",
        "targetMarginBps",
        "enabled",
    }
)


def requires_admin_for_jzt_config(payload: Mapping[str, object]) -> bool:
    """Return True if the JZT config payload modifies risk controls or disables dryRun."""
    if not isinstance(payload, Mapping):
        return False
    if any(key in payload and payload.get(key) is not None for key in JZT_ADMIN_RISK_CONTROL_KEYS):
        return True
    if "dryRun" in payload and payload.get("dryRun") is False:
        return True
    if "dry_run" in payload and payload.get("dry_run") is False:
        return True
    return False


def upsert_jzt_config(
    payload: Mapping[str, object],
    actor_email: str,
    *,
    role: str = "admin",
    scope: object = None,
    now=None,
) -> dict[str, object]:
    """Initialize or update JZT autopilot config(s) (`POST /api/netshop/jzt/config`)."""
    del actor_email
    if role not in {"operator", "admin"} or scope is not None:
        raise NetshopApiError("仅无数据范围限制的运营或管理员可配置京准通巡检", code="access_denied", status=403)
    if not isinstance(payload, Mapping):
        raise NetshopApiError("京准通配置载荷必须是对象", code="invalid_request", status=400)
    allowed_keys = {
        "action",
        "shopName",
        "shop_name",
        "shops",
        "accountId",
        "account_id",
        "enabled",
        "dryRun",
        "dry_run",
        "roiFuseWindowDays",
        "roiFuseThreshold",
        "maxTotalDayBudgetCents",
        "targetMarginBps",
        "bootstrapDefaults",
    }
    if set(payload) - allowed_keys:
        raise NetshopApiError("京准通配置包含未知字段", code="invalid_request", status=400)
    if "fused" in payload:
        raise NetshopApiError("解除熔断必须调用 reset_fuse 由超级管理员执行", code="invalid_request", status=400)
    if requires_admin_for_jzt_config(payload) and (role != "admin" or scope is not None):
        raise NetshopApiError(
            "修改京准通风控参数（enabled、dryRun=False、熔断阈值/窗口、日预算上限或目标毛利率）仅限无数据范围限制的管理员（admin）执行",
            code="access_denied",
            status=403,
        )

    now = now or timezone.now()
    reg = _jd_store_registry()

    raw_shops: list[str] = []
    if isinstance(payload.get("shops"), list):
        for s in payload["shops"]:  # type: ignore[union-attr]
            if not isinstance(s, str) or not s.strip():
                raise NetshopApiError("shops 包含无效店铺名称", code="invalid_request", status=400)
            raw_shops.append(s.strip())
    single_shop = str(payload.get("shopName") or payload.get("shop_name") or "").strip()
    if single_shop:
        raw_shops.append(single_shop)

    if not raw_shops or payload.get("action") == "bootstrap_defaults" or payload.get("bootstrapDefaults") is True:
        if not raw_shops:
            raw_shops = [sname for sname, _sid in active_jzt_promotion_stores()]

    has_enabled = "enabled" in payload and payload["enabled"] is not None
    enabled_val: bool | None = None
    if has_enabled:
        if not isinstance(payload["enabled"], bool):
            raise NetshopApiError("enabled 必须是布尔值", code="invalid_request", status=400)
        enabled_val = payload["enabled"]
    has_dry_run = (
        ("dryRun" in payload and payload["dryRun"] is not None)
        or ("dry_run" in payload and payload["dry_run"] is not None)
    )
    dry_run_raw: bool | None = None
    if has_dry_run:
        raw_dr = payload["dryRun"] if ("dryRun" in payload and payload["dryRun"] is not None) else payload.get("dry_run")
        if not isinstance(raw_dr, bool):
            raise NetshopApiError("dryRun 必须是布尔值", code="invalid_request", status=400)
        dry_run_raw = raw_dr

    updated_items: list[dict[str, object]] = []
    with transaction.atomic():
        if settings.DJANGO_PROCESS_ROLE == "netshop_writer":
            assert_active_authority()
        for raw_s in dict.fromkeys(raw_shops):
            canonical_shop = normalize_jzt_shop_name(raw_s)
            if not canonical_shop or len(canonical_shop) > 100:
                raise NetshopApiError("shopName 无效", code="invalid_request", status=400)
            reg_info = reg.get(canonical_shop)
            default_enabled = enabled_val if enabled_val is not None else (role == "admin")
            if (enabled_val is True or (enabled_val is None and default_enabled)) and reg_info and str(reg_info.get("promotionStatus") or "") == "not_applicable":
                raise NetshopApiError(
                    f"店铺 {canonical_shop} 当前未开通或未委托京准通计划（not_applicable），不启用巡检",
                    code="not_applicable",
                    status=422,
                )
            account_id = str(
                payload.get("accountId")
                or payload.get("account_id")
                or (reg_info.get("shopId") if reg_info else "")
                or ""
            ).strip()[:128]
            cfg, _created = JztAutopilotConfig.objects.select_for_update().get_or_create(
                shop_name=canonical_shop,
                defaults={
                    "account_id": account_id,
                    "dry_run": True,
                    "shadow_started_at": now,
                    "enabled": default_enabled,
                },
            )
            if dry_run_raw is False:
                # Enforce 7 distinct ready shadow days before allowing dry_run=False
                _runs, ready_dates = _qualified_shadow_dates(cfg)
                elapsed = (
                    (now - cfg.shadow_started_at).total_seconds() / 86400.0
                    if cfg.shadow_started_at
                    else 0.0
                )
                if len(ready_dates) < SHADOW_MIN_DAYS or elapsed < SHADOW_MIN_DAYS:
                    raise NetshopApiError(
                        f"店铺 {canonical_shop} 尚未完成 7 个独立自然日且数据就绪的影子巡检（当前合格自然日：{len(ready_dates)}），禁止关闭 dry_run",
                        code="jzt_live_write_blocked",
                        status=409,
                        payload={
                            "qualifiedShadowDaysCount": len(ready_dates),
                            "qualifiedShadowDates": ready_dates,
                            "shadowMinDays": SHADOW_MIN_DAYS,
                        },
                    )
            if account_id:
                cfg.account_id = account_id
            if enabled_val is not None:
                cfg.enabled = enabled_val
            if dry_run_raw is not None:
                cfg.dry_run = dry_run_raw
            if cfg.dry_run and cfg.shadow_started_at is None:
                cfg.shadow_started_at = now
            if payload.get("roiFuseWindowDays") is not None:
                w_days = payload["roiFuseWindowDays"]
                if isinstance(w_days, bool) or not isinstance(w_days, int) or not 7 <= w_days <= 60:
                    raise NetshopApiError("roiFuseWindowDays 必须是 7 到 60 的整数", code="invalid_request", status=400)
                cfg.roi_fuse_window_days = w_days
            if payload.get("roiFuseThreshold") is not None:
                thresh = Decimal(str(payload["roiFuseThreshold"]))
                if thresh <= 0 or thresh > Decimal("100"):
                    raise NetshopApiError("roiFuseThreshold 超出合理范围", code="invalid_request", status=400)
                cfg.roi_fuse_threshold = thresh
            if payload.get("maxTotalDayBudgetCents") is not None:
                b_cents = payload["maxTotalDayBudgetCents"]
                if isinstance(b_cents, bool) or not isinstance(b_cents, int) or b_cents < 0:
                    raise NetshopApiError("maxTotalDayBudgetCents 必须是非负整数", code="invalid_request", status=400)
                cfg.max_total_day_budget_cents = b_cents
            if payload.get("targetMarginBps") is not None:
                m_bps = payload["targetMarginBps"]
                if isinstance(m_bps, bool) or not isinstance(m_bps, int) or not 100 <= m_bps <= 9500:
                    raise NetshopApiError("targetMarginBps 必须是 100 到 9500 的整数", code="invalid_request", status=400)
                cfg.target_margin_bps = m_bps
            cfg.save()
            updated_items.append(
                {
                    "id": cfg.id,
                    "shopName": cfg.shop_name,
                    "accountId": cfg.account_id,
                    "enabled": cfg.enabled,
                    "dryRun": cfg.dry_run,
                    "shadowStartedAt": cfg.shadow_started_at.isoformat() if cfg.shadow_started_at else None,
                    "fused": cfg.fused,
                    "roiFuseWindowDays": cfg.roi_fuse_window_days,
                    "roiFuseThreshold": float(cfg.roi_fuse_threshold),
                    "maxTotalDayBudgetCents": cfg.max_total_day_budget_cents,
                    "targetMarginBps": cfg.target_margin_bps,
                    "liveWriteGate": check_live_write_gate(cfg, now=now),
                }
            )
    return {
        "ok": True,
        "count": len(updated_items),
        "items": updated_items,
    }


def _assert_not_blocked_by_fuse(cfg: JztAutopilotConfig, action: str, payload: Mapping[str, object]) -> None:
    """Reject any scale-up / bid-up / budget-up confirmation action on write side when fused."""
    if not cfg.fused:
        return
    act_lower = action.lower()
    if act_lower in SCALE_UP_ACTIONS or act_lower in {"scale_up", "confirm_scale_up"}:
        raise NetshopApiError(
            f"店铺 {cfg.shop_name} 当前处于京准通熔断状态（{cfg.fuse_kind}），严禁执行扩量或加价确认动作",
            code="jzt_fused_scale_up_blocked",
            status=409,
        )
    for list_key in ("proposals", "adjustments", "items"):
        entries = payload.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            atype = str(entry.get("actionType") or entry.get("action_type") or "").strip().lower()
            if atype and classify_action_direction(atype) != "downgrade":
                raise NetshopApiError(
                    f"店铺 {cfg.shop_name} 当前处于京准通熔断状态，已拒绝扩量/加价动作：{atype}",
                    code="jzt_fused_scale_up_blocked",
                    status=409,
                )


def confirm_jzt_action(
    payload: Mapping[str, object],
    actor_email: str,
    *,
    role: str = "admin",
    scope: object = None,
    oauth_dispatcher: Callable[..., Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Handle confirmed / governed JZT actions on netshop.writer."""
    if not isinstance(payload, Mapping):
        raise NetshopApiError("京准通请求载荷必须是对象", code="invalid_request", status=400)
    action = str(payload.get("action") or "confirm_negative_draft").strip()
    raw_shop = str(payload.get("shopName") or payload.get("shop_name") or "").strip()
    shop_name = normalize_jzt_shop_name(raw_shop)
    config_id = payload.get("configId") or payload.get("config_id")

    cfg = None
    if config_id:
        cfg = JztAutopilotConfig.objects.filter(id=config_id).first()
    elif shop_name:
        cfg = JztAutopilotConfig.objects.filter(shop_name=shop_name).first()

    if action == "run_patrol":
        if not shop_name and cfg is not None:
            shop_name = cfg.shop_name
        return run_daily_patrol(shop_name=shop_name or None, dry_run=payload.get("dryRun"))  # type: ignore[arg-type]

    if cfg is None:
        raise NetshopApiError("未找到对应的京准通托管配置", code="not_found", status=404)

    if action == "reset_fuse":
        with transaction.atomic():
            updated_cfg = reset_fuse(
                cfg,
                actor_email,
                role=role,
                scope=scope,
                reason=str(payload.get("reason") or ""),
            )
        return {
            "ok": True,
            "action": "reset_fuse",
            "shopName": updated_cfg.shop_name,
            "fused": updated_cfg.fused,
            "fuseResetBy": updated_cfg.fuse_reset_by,
            "fuseResetAt": updated_cfg.fuse_reset_at.isoformat() if updated_cfg.fuse_reset_at else None,
        }

    # Write-side mandatory fuse enforcement before any confirmation action!
    _assert_not_blocked_by_fuse(cfg, action, payload)

    if action == "verify_negatives":
        as_of_raw = payload.get("asOf")
        as_of = date.fromisoformat(str(as_of_raw)) if as_of_raw else timezone.localdate()
        clean_days = int(payload.get("cleanDaysRequired") or jzt_negatives.VERIFY_CLEAN_DAYS)
        res = jzt_negatives.verify_negative_tickets(cfg, as_of=as_of, clean_days_required=clean_days)
        return {"ok": True, "action": "verify_negatives", "shopName": cfg.shop_name, **res}

    if action in {"confirm_negative_draft", "apply_negatives", "live_dispatch", "manual_export_confirm"}:
        as_of_raw = payload.get("asOf")
        patrol_run_id = payload.get("patrolRunId")
        check_as_of: date | None = date.fromisoformat(str(as_of_raw)) if as_of_raw else None
        if check_as_of is None and patrol_run_id:
            pr = JztPatrolRun.objects.filter(id=patrol_run_id, config=cfg).first()
            if pr and pr.patrol_date:
                check_as_of = date.fromisoformat(pr.patrol_date)

        # Pre-collect protected natural/CS keywords BEFORE opening any transaction.atomic()!
        ticket_ids = [int(x) for x in (payload.get("ticketIds") or [])]
        existing_tickets_pre = (
            list(JztNegativeTicket.objects.select_related("patrol_run").filter(config=cfg, id__in=ticket_ids))
            if ticket_ids
            else []
        )
        as_of_dates_needed: set[date | None] = {check_as_of}
        for t in existing_tickets_pre:
            if check_as_of is None and t.patrol_run and t.patrol_run.patrol_date:
                as_of_dates_needed.add(date.fromisoformat(t.patrol_run.patrol_date))
        protected_by_as_of = {
            d: jzt_negatives.collect_protected_terms(cfg.shop_name, as_of=d)
            for d in as_of_dates_needed
        }

        # 1) Defense-in-depth: never negate natural/CS protected keywords
        items = payload.get("items")
        if isinstance(items, list) and items:
            check = jzt_negatives.filter_negative_candidates(
                cfg.shop_name,
                items,
                as_of=check_as_of,
                protected_override=protected_by_as_of[check_as_of],
            )
            if check["blockedProtected"]:
                raise NetshopApiError(
                    "否词清单包含自然流量词或客服高频咨询词，已被保护拦截",
                    code="protected_keyword_blocked",
                    status=422,
                    payload={"blockedProtected": check["blockedProtected"]},
                )

        gate = check_live_write_gate(cfg, oauth_dispatcher=oauth_dispatcher)
        draft_id = str(payload.get("draftId") or "").strip()[:128]

        # Manual export / shadow confirmation flow: never fakes external API execution!
        if action == "manual_export_confirm" or str(payload.get("executionMode") or "") == "manual_export":
            with transaction.atomic():
                if ticket_ids:
                    qs = JztNegativeTicket.objects.select_for_update().filter(config=cfg, id__in=ticket_ids)
                    for ticket in qs:
                        t_as_of = check_as_of
                        if t_as_of is None and ticket.patrol_run and ticket.patrol_run.patrol_date:
                            t_as_of = date.fromisoformat(ticket.patrol_run.patrol_date)
                        prot_check = jzt_negatives.filter_negative_candidates(
                            cfg.shop_name,
                            [{"campaign_id": ticket.campaign_id, "adgroup_id": ticket.adgroup_id, "words": ticket.words_json}],
                            as_of=t_as_of,
                            protected_override=protected_by_as_of.get(t_as_of) or protected_by_as_of[check_as_of],
                        )
                        if prot_check["blockedProtected"]:
                            raise NetshopApiError(
                                f"工单 #{ticket.id} 包含受保护关键词，禁止确认导出",
                                code="protected_keyword_blocked",
                                status=422,
                                payload={"blockedProtected": prot_check["blockedProtected"]},
                            )
                        ticket.status = "draft" if cfg.dry_run else "open"
                        if draft_id:
                            ticket.draft_id = draft_id
                        ticket.save(update_fields=["status", "draft_id"])
                elif isinstance(items, list) and items:
                    created = jzt_negatives.create_negative_tickets(
                        cfg,
                        items,
                        patrol_run=JztPatrolRun.objects.filter(id=patrol_run_id, config=cfg).first() if patrol_run_id else None,
                        as_of=check_as_of,
                        force_shadow=cfg.dry_run,
                        draft_id=draft_id,
                        protected_override=protected_by_as_of[check_as_of],
                    )
                    ticket_ids.extend(created["ticketIds"])  # type: ignore[arg-type]
            return {
                "ok": True,
                "action": "manual_export_confirm",
                "executionMode": "manual_export_receipt",
                "externalDispatched": False,
                "liveDispatchSupported": bool(gate["liveDispatchSupported"]),
                "shopName": cfg.shop_name,
                "ticketIds": ticket_ids,
                "liveGate": gate,
                "status": "draft" if cfg.dry_run else "open",
            }

        # 2) Enforce mandatory 7 distinct ready shadow days + dry_run=False + real OAuth dispatch!
        if not gate["allowed"] or not callable(oauth_dispatcher):
            raise NetshopApiError(
                "京准通实时下发门禁未通过（须满足：dry_run=False、至少 7 个不同自然日且数据就绪的 shadow_logged 巡检记录、已配置真实 OAuth 凭据与下发客户端）",
                code="jzt_live_write_blocked",
                status=409,
                payload={"liveGate": gate},
            )

        # Pre-validate ticket words before external OAuth call
        dispatch_items: list[dict[str, object]] = []
        for ticket in existing_tickets_pre:
            t_as_of = check_as_of
            if t_as_of is None and ticket.patrol_run and ticket.patrol_run.patrol_date:
                t_as_of = date.fromisoformat(ticket.patrol_run.patrol_date)
            prot_check = jzt_negatives.filter_negative_candidates(
                cfg.shop_name,
                [{"campaign_id": ticket.campaign_id, "adgroup_id": ticket.adgroup_id, "words": ticket.words_json}],
                as_of=t_as_of,
                protected_override=protected_by_as_of.get(t_as_of) or protected_by_as_of[check_as_of],
            )
            if prot_check["blockedProtected"]:
                raise NetshopApiError(
                    f"工单 #{ticket.id} 包含受保护关键词，禁止下发",
                    code="protected_keyword_blocked",
                    status=422,
                    payload={"blockedProtected": prot_check["blockedProtected"]},
                )
            dispatch_items.append(
                {
                    "ticketId": ticket.id,
                    "campaign_id": ticket.campaign_id,
                    "adgroup_id": ticket.adgroup_id,
                    "words": ticket.words_json,
                }
            )
        if not dispatch_items and isinstance(items, list) and items:
            dispatch_items = list(jzt_negatives.normalize_negative_items(items))

        # Execute real external OAuth dispatch BEFORE marking tickets/patrol externally applied!
        external_receipt = oauth_dispatcher(config=cfg, items=dispatch_items, actor_email=actor_email)
        if not isinstance(external_receipt, Mapping) or external_receipt.get("ok") is not True:
            raise NetshopApiError(
                "京准通开放平台 OAuth 下发未确认成功，工单保持未生效状态",
                code="jzt_oauth_dispatch_failed",
                status=502,
            )

        with transaction.atomic():
            if ticket_ids:
                qs = JztNegativeTicket.objects.select_for_update().filter(config=cfg, id__in=ticket_ids)
                for ticket in qs:
                    ticket.status = "open"
                    if draft_id:
                        ticket.draft_id = draft_id
                    ticket.save(update_fields=["status", "draft_id"])
            elif isinstance(items, list) and items:
                created = jzt_negatives.create_negative_tickets(
                    cfg,
                    items,
                    patrol_run=JztPatrolRun.objects.filter(id=patrol_run_id, config=cfg).first() if patrol_run_id else None,
                    as_of=check_as_of,
                    force_shadow=False,
                    draft_id=draft_id,
                    protected_override=protected_by_as_of[check_as_of],
                )
                for ticket in created["tickets"]:
                    ticket.status = "open"
                    ticket.save(update_fields=["status"])
                    ticket_ids.append(ticket.id)
            if patrol_run_id:
                JztPatrolRun.objects.filter(id=patrol_run_id, config=cfg).update(
                    status="applied",
                    draft_id=draft_id,
                )
        return {
            "ok": True,
            "action": action,
            "executionMode": "live_oauth_dispatch",
            "externalDispatched": True,
            "externalReceipt": dict(external_receipt),
            "shopName": cfg.shop_name,
            "ticketIds": ticket_ids,
            "liveGate": gate,
            "status": "open",
        }

    raise NetshopApiError(f"不支持的京准通操作：{action}", code="invalid_request", status=400)


def read_jzt_status(*, shop_name: str | None = None, limit: int = 20) -> dict[str, object]:
    """Read-only status summary of JZT autopilot configs, shadow/live gates, runs & tickets."""
    qs = JztAutopilotConfig.objects.all().order_by("shop_name")
    if shop_name:
        qs = qs.filter(shop_name=normalize_jzt_shop_name(shop_name))
    configs = list(qs[:50])
    items: list[dict[str, object]] = []
    for cfg in configs:
        gate = check_live_write_gate(cfg)
        readiness = data_readiness(cfg.shop_name)
        runs = list(
            JztPatrolRun.objects.filter(config=cfg)
            .order_by("-created_at", "-id")[: max(1, min(limit, 50))]
        )
        tickets = list(
            JztNegativeTicket.objects.filter(config=cfg)
            .order_by("-created_at", "-id")[: max(1, min(limit, 50))]
        )
        items.append(
            {
                "config": {
                    "id": cfg.id,
                    "shopName": cfg.shop_name,
                    "accountId": cfg.account_id,
                    "dryRun": cfg.dry_run,
                    "shadowStartedAt": cfg.shadow_started_at.isoformat() if cfg.shadow_started_at else None,
                    "enabled": cfg.enabled,
                    "fused": cfg.fused,
                    "fusedAt": cfg.fused_at.isoformat() if cfg.fused_at else None,
                    "fuseKind": cfg.fuse_kind,
                    "fuseReason": cfg.fuse_reason,
                    "fuseResetAt": cfg.fuse_reset_at.isoformat() if cfg.fuse_reset_at else None,
                    "fuseResetBy": cfg.fuse_reset_by,
                    "roiFuseWindowDays": cfg.roi_fuse_window_days,
                    "roiFuseThreshold": float(cfg.roi_fuse_threshold),
                    "maxTotalDayBudgetCents": cfg.max_total_day_budget_cents,
                    "targetMarginBps": cfg.target_margin_bps,
                },
                "liveWriteGate": gate,
                "dataReadiness": readiness,
                "recentRuns": [
                    {
                        "id": r.id,
                        "patrolDate": r.patrol_date,
                        "dryRun": r.dry_run,
                        "status": r.status,
                        "matureRoi": r.mature_roi_payload,
                        "proposalsCount": len(r.proposals_json or []),
                        "verification": r.verification_json,
                        "draftId": r.draft_id,
                        "createdAt": r.created_at.isoformat(),
                        "completedAt": r.completed_at.isoformat() if r.completed_at else None,
                    }
                    for r in runs
                ],
                "tickets": [
                    {
                        "id": t.id,
                        "patrolRunId": t.patrol_run_id,
                        "campaignId": t.campaign_id,
                        "adgroupId": t.adgroup_id,
                        "words": t.words_json,
                        "reason": t.reason,
                        "status": t.status,
                        "draftId": t.draft_id,
                        "verifiedAt": t.verified_at.isoformat() if t.verified_at else None,
                        "createdAt": t.created_at.isoformat(),
                    }
                    for t in tickets
                ],
            }
        )
    return {"items": items, "count": len(items)}
