"""Stage 3-C: Breakeven ROI & max CPC economics from margin, fee ratios & ERP cost history."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

from django.db.models import Q
from django.utils import timezone

from .models import NetshopRow


TIERS = ("brand", "hot", "potential", "longtail")
DEFAULT_TIER_MULTIPLIERS = {
    "brand": Decimal("1.00"),
    "hot": Decimal("1.10"),
    "potential": Decimal("1.20"),
    "longtail": Decimal("1.35"),
}
_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")


@dataclass
class SkuEconomics:
    sku_id: str
    product_code: str | None = None
    sale_price_cents: int | None = None
    cost_cents: int | None = None
    variable_fee_rate: Decimal = Decimal("0")
    fixed_fee_rate: Decimal = Decimal("0")
    be_roi_marginal: Decimal | None = None
    be_roi_full: Decimal | None = None
    no_profit_marginal: bool = False
    no_profit_full: bool = False
    economics_source: str = "target_margin_bps"
    missing: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        out = asdict(self)
        for k, v in list(out.items()):
            if isinstance(v, Decimal):
                out[k] = float(v)
        return out


def _dec(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def breakeven(
    *,
    to_hand_price,
    cost,
    revenue=None,
    variable_fee_rate=Decimal("0"),
    fixed_fee_rate=None,
    min_profit_ratio=Decimal("0"),
) -> tuple[Decimal | None, Decimal | None, bool, bool]:
    """Compute marginal and full breakeven ROI (ported from colleague jzt/economics.py)."""
    price = _dec(to_hand_price)
    cost_d = _dec(cost)
    rev = _dec(revenue) if revenue is not None else price
    var = _dec(variable_fee_rate)
    fixed = _dec(fixed_fee_rate)
    ratio = _dec(min_profit_ratio) or Decimal("0")
    if price is None or cost_d is None or rev is None or var is None or price <= 0:
        return None, None, False, False

    floor = price * ratio
    pi_var = rev * (Decimal("1") - var) - cost_d
    no_var = pi_var <= floor
    be_var = None if no_var else (price / pi_var).quantize(_Q4, rounding=ROUND_HALF_UP)

    be_full: Decimal | None = None
    no_full = False
    if fixed is not None:
        pi_full = rev * (Decimal("1") - var - fixed) - cost_d
        no_full = pi_full <= floor
        be_full = None if no_full else (price / pi_full).quantize(_Q4, rounding=ROUND_HALF_UP)
    return be_var, be_full, no_var, no_full


def breakeven_from_margin_bps(
    *,
    target_margin_bps: int,
    variable_fee_rate: Decimal | float = Decimal("0"),
    fixed_fee_rate: Decimal | float = Decimal("0"),
) -> dict[str, object]:
    """Fallback breakeven ROI from gross margin bps & fee ratios when SKU cost is absent."""
    margin_ratio = Decimal(int(target_margin_bps)) / Decimal("10000")
    var = _dec(variable_fee_rate) or Decimal("0")
    fixed = _dec(fixed_fee_rate) or Decimal("0")
    net_marg = margin_ratio - var
    net_full = margin_ratio - var - fixed
    be_var = None if net_marg <= 0 else (Decimal("1") / net_marg).quantize(_Q4, rounding=ROUND_HALF_UP)
    be_full = None if net_full <= 0 else (Decimal("1") / net_full).quantize(_Q4, rounding=ROUND_HALF_UP)
    return {
        "beRoiMarginal": float(be_var) if be_var is not None else None,
        "beRoiFull": float(be_full) if be_full is not None else None,
        "noProfitMarginal": net_marg <= 0,
        "noProfitFull": net_full <= 0,
        "marginBps": int(target_margin_bps),
    }


def target_roi(
    be_roi_marginal,
    *,
    tier: str = "potential",
    multiplier=None,
    min_target_roi=Decimal("1.50"),
) -> Decimal | None:
    if tier not in TIERS:
        raise ValueError(f"层级 {tier!r} 无效，可选：{TIERS}")
    be = _dec(be_roi_marginal)
    if be is None:
        return None
    mult = _dec(multiplier) if multiplier is not None else DEFAULT_TIER_MULTIPLIERS[tier]
    if mult is None or mult <= 0:
        raise ValueError("目标 ROI 倍数必须大于 0")
    floor = _dec(min_target_roi) or Decimal("0")
    return max(be * mult, floor).quantize(_Q4, rounding=ROUND_HALF_UP)


def max_cpc_cents(pred_cvr, aov_cents: int, target_roi_val) -> int | None:
    """Compute max CPC ceiling in cents (integer floored): floor(cvr * aov_cents / target_roi)."""
    cvr = _dec(pred_cvr)
    roi = _dec(target_roi_val)
    if cvr is None or roi is None or roi <= 0 or aov_cents <= 0 or cvr < 0:
        return None
    raw = (cvr * Decimal(int(aov_cents)) / roi).quantize(Decimal("1"), rounding=ROUND_DOWN)
    return int(raw)


def max_cpc_yuan(pred_cvr, aov_yuan, target_roi_val) -> Decimal | None:
    cvr = _dec(pred_cvr)
    aov = _dec(aov_yuan)
    roi = _dec(target_roi_val)
    if None in (cvr, aov, roi) or roi <= 0 or aov <= 0 or cvr < 0:
        return None
    return (cvr * aov / roi).quantize(_Q2, rounding=ROUND_DOWN)


def _lookup_erp_unit_cost_cents(product_codes: list[str], as_of: date) -> dict[str, int]:
    """Read effective historical cost from ErpProductCostHistory when accessible."""
    if not product_codes:
        return {}
    try:
        from erp_reference.models import ErpProductCostHistory

        rows = (
            ErpProductCostHistory.objects.filter(
                product_code__in=product_codes,
                effective_from__lte=as_of,
            )
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=as_of))
            .order_by("product_code", "-effective_from")
            .values_list("product_code", "unit_cost_cents")
        )
        costs: dict[str, int] = {}
        for code, unit_cost_cents in rows:
            if code not in costs:
                costs[code] = int(unit_cost_cents)
        return costs
    except Exception:
        return {}


def sku_economics(
    shop_name: str,
    sku_ids: list[str],
    *,
    as_of: date | None = None,
    target_margin_bps: int = 2500,
    variable_fee_rate=Decimal("0.08"),
    fixed_fee_rate=Decimal("0.05"),
    min_profit_ratio=Decimal("0"),
    platform: str = "京东",
) -> dict[str, SkuEconomics]:
    as_of = as_of or timezone.localdate()
    var_d = _dec(variable_fee_rate) or Decimal("0")
    fixed_d = _dec(fixed_fee_rate)
    clean_skus = list(dict.fromkeys(str(s).strip() for s in sku_ids if str(s).strip()))
    if not clean_skus:
        return {}

    master_rows = (
        NetshopRow.objects.filter(
            platform=platform,
            shop_name=shop_name,
            source="jd_product_master",
            sku_id__in=clean_skus,
        )
        .order_by("sku_id", "-snapshot_date", "-id")
        .values("sku_id", "product_code", "price_cents", "raw_json")
    )
    by_sku: dict[str, dict[str, object]] = {}
    for r in master_rows:
        sid = str(r["sku_id"])
        if sid not in by_sku:
            by_sku[sid] = r

    product_codes = []
    for sid, r in by_sku.items():
        raw = r.get("raw_json") if isinstance(r.get("raw_json"), dict) else {}
        code = str(raw.get("SKU商家编码") or r.get("product_code") or "").strip()
        if code:
            product_codes.append(code)
            r["_merchant_code"] = code

    cost_map = _lookup_erp_unit_cost_cents(list(dict.fromkeys(product_codes)), as_of)
    margin_fallback = breakeven_from_margin_bps(
        target_margin_bps=target_margin_bps,
        variable_fee_rate=var_d,
        fixed_fee_rate=fixed_d or Decimal("0"),
    )

    out: dict[str, SkuEconomics] = {}
    for sid in clean_skus:
        info = by_sku.get(sid)
        pcode = str(info.get("_merchant_code") or "") if info else None
        price_cents = int(info["price_cents"]) if (info and info.get("price_cents") is not None) else None
        cost_cents = cost_map.get(pcode) if pcode else None
        econ = SkuEconomics(
            sku_id=sid,
            product_code=pcode or None,
            sale_price_cents=price_cents,
            cost_cents=cost_cents,
            variable_fee_rate=var_d,
            fixed_fee_rate=fixed_d or Decimal("0"),
        )
        if price_cents is not None and price_cents > 0 and cost_cents is not None:
            be_var, be_full, no_var, no_full = breakeven(
                to_hand_price=price_cents,
                cost=cost_cents,
                revenue=price_cents,
                variable_fee_rate=var_d,
                fixed_fee_rate=fixed_d,
                min_profit_ratio=min_profit_ratio,
            )
            econ.be_roi_marginal = be_var
            econ.be_roi_full = be_full
            econ.no_profit_marginal = no_var
            econ.no_profit_full = no_full
            econ.economics_source = "erp_cost_history"
        else:
            if price_cents is None:
                econ.missing.append("no_price")
            if cost_cents is None:
                econ.missing.append("no_cost")
            econ.be_roi_marginal = _dec(margin_fallback["beRoiMarginal"])
            econ.be_roi_full = _dec(margin_fallback["beRoiFull"])
            econ.no_profit_marginal = bool(margin_fallback["noProfitMarginal"])
            econ.no_profit_full = bool(margin_fallback["noProfitFull"])
            econ.economics_source = "target_margin_bps"
        out[sid] = econ
    return out
