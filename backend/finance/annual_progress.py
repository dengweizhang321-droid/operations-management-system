"""Annual shop targets use monthly financial facts, never monthly targets."""
from collections import defaultdict
import json
import re

from django.db.models import Q, Sum

from .analysis import METRIC_KEYS, _js_round, _metrics, _selectable_shop
from .errors import FinanceApiError
from .models import FinanceLine, FinanceMonth, FinanceTarget
from .serialization import target_payload


def validate_year(year: str) -> str:
    if not re.fullmatch(r"(?:19|20|21)\d{2}", year):
        raise FinanceApiError("年份应为 YYYY")
    return year


def company_annual_target(year: str) -> dict[str, object] | None:
    validate_year(year)
    company_goal = FinanceTarget.objects.filter(
        period_type="year", period_key=year, platform="", shop_name="", category=""
    ).first()
    return target_payload(company_goal) if company_goal else None


def shop_monthly_trend(year: str, *, platform: str = "", shop_name: str = "") -> dict[str, object]:
    validate_year(year)
    norm_platform = platform.strip()
    norm_shop = shop_name.strip()
    if len(norm_platform) > 100 or len(norm_shop) > 100:
        raise FinanceApiError("平台或店铺名称长度超出限制")
    if any(ord(char) < 32 or ord(char) == 127 for char in norm_platform + norm_shop):
        raise FinanceApiError("平台或店铺名称包含无效控制字符")
    if norm_shop and not norm_platform:
        raise FinanceApiError("查询单店月度趋势必须同时提供平台与店铺名称")

    completed_months_all = list(
        FinanceMonth.objects.filter(status="completed")
        .order_by("month")
        .values_list("month", flat=True)
    )
    fact_years = {m[:4] for m in completed_months_all if len(m) >= 4}
    target_years = set(
        FinanceTarget.objects.filter(period_type="year")
        .values_list("period_key", flat=True)
        .distinct()[:200]
    )
    available_years = sorted(fact_years | target_years | {year}, reverse=True)
    fact_years_sorted = sorted(fact_years, reverse=True)

    year_months = [m for m in completed_months_all if m.startswith(f"{year}-")]
    facts_qs = FinanceLine.objects.filter(
        month__in=year_months,
        section="summary",
        scope_type="shop",
        metric_key__in=METRIC_KEYS,
    )
    promo_qs = FinanceLine.objects.filter(
        month__in=year_months,
        section="kingdee",
        scope_type="shop",
        subject_name__startswith="销售费用_推广费用_",
    )
    if norm_platform:
        groups = [norm_platform, ""] if norm_platform == "未分组" else [norm_platform]
        facts_qs = facts_qs.filter(group_name__in=groups)
        promo_qs = promo_qs.filter(group_name__in=groups)
    if norm_shop:
        facts_qs = facts_qs.filter(scope_name=norm_shop)
        promo_qs = promo_qs.filter(scope_name=norm_shop)

    grouped: dict[tuple[str, str, str], list[dict[str, object]]] = defaultdict(list)
    if year_months:
        rows = list(
            facts_qs.values("month", "group_name", "scope_name", "metric_key", "amount_cents", "rate_bps")
            .order_by("month", "sort_order")[:20001]
        )
        if len(rows) > 20000:
            raise FinanceApiError("月度趋势明细超过读取上限", status=503, code="service_unavailable")
        for row in rows:
            if not _selectable_shop(str(row["scope_name"] or "")):
                continue
            grouped[(row["group_name"] or "未分组", row["scope_name"], row["month"])].append(row)

    promotions: dict[tuple[str, str, str], int] = defaultdict(int)
    if year_months:
        promo_rows = list(
            promo_qs.values("month", "group_name", "scope_name")
            .annotate(amount_cents=Sum("amount_cents", default=0))[:5001]
        )
        if len(promo_rows) > 5000:
            raise FinanceApiError("月度推广费明细超过读取上限", status=503, code="service_unavailable")
        for row in promo_rows:
            if not _selectable_shop(str(row["scope_name"] or "")):
                continue
            promotions[(row["group_name"] or "未分组", row["scope_name"], row["month"])] += int(row["amount_cents"] or 0)

    # Monthly targets for this scope (if any exist)
    month_target_qs = FinanceTarget.objects.filter(
        period_type="month",
        period_key__startswith=f"{year}-",
        category="",
    )
    if norm_shop:
        month_target_qs = month_target_qs.filter(platform=norm_platform, shop_name=norm_shop)
    elif norm_platform:
        month_target_qs = month_target_qs.filter(platform=norm_platform).exclude(shop_name="")
    else:
        month_target_qs = month_target_qs.filter(platform="", shop_name="")
    month_target_map: dict[str, tuple[int, int]] = {}
    for goal in month_target_qs:
        prev_s, prev_p = month_target_map.get(goal.period_key, (0, 0))
        month_target_map[goal.period_key] = (
            prev_s + int(goal.sales_target_cents or 0),
            prev_p + int(goal.profit_target_cents or 0),
        )

    # Annual target for this scope
    annual_target: dict[str, object] | None = None
    if norm_shop:
        goal = FinanceTarget.objects.filter(
            period_type="year", period_key=year, platform=norm_platform, shop_name=norm_shop, category=""
        ).first()
        annual_target = target_payload(goal) if goal else None
    elif norm_platform:
        plat_goals = list(
            FinanceTarget.objects.filter(
                period_type="year", period_key=year, platform=norm_platform, category=""
            ).exclude(shop_name="")
        )
        if plat_goals:
            annual_target = {
                "salesTargetCents": sum(int(g.sales_target_cents or 0) for g in plat_goals),
                "profitTargetCents": sum(int(g.profit_target_cents or 0) for g in plat_goals),
            }
    else:
        company_goal = FinanceTarget.objects.filter(
            period_type="year", period_key=year, platform="", shop_name="", category=""
        ).first()
        if company_goal:
            annual_target = target_payload(company_goal)
        else:
            all_goals = list(
                FinanceTarget.objects.filter(period_type="year", period_key=year, category="")
                .exclude(platform="")
                .exclude(shop_name="")
            )
            if all_goals:
                annual_target = {
                    "salesTargetCents": sum(int(g.sales_target_cents or 0) for g in all_goals),
                    "profitTargetCents": sum(int(g.profit_target_cents or 0) for g in all_goals),
                }

    # Aggregate per month across matching shops
    by_month_shops: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for plat, sname, m in grouped.keys():
        by_month_shops[m].append((plat, sname))

    monthly_items = []
    ytd_sales = 0
    ytd_profit = 0
    ytd_gm_profit = 0
    ytd_gm_sales = 0
    ytd_promo_exp = 0
    ytd_promo_sales = 0
    ytd_months_with_data = 0
    ytd_gm_months = 0

    for idx in range(1, 13):
        month_key = f"{year}-{idx:02d}"
        m_sales = 0
        m_profit = 0
        m_gm_profit = 0
        m_gm_sales = 0
        m_promo_exp = 0
        m_promo_sales = 0
        m_has_data = False
        m_has_gm = False

        for plat, sname in by_month_shops.get(month_key, []):
            shop_rows = grouped.get((plat, sname, month_key), [])
            keys = {row["metric_key"] for row in shop_rows if row["amount_cents"] is not None}
            if "net_sales" not in keys or not ("profit" in keys or {"small_profit", "other_expense_total"}.issubset(keys)):
                continue
            metrics = _metrics(shop_rows, promotions.get((plat, sname, month_key), 0))
            m_has_data = True
            m_sales += metrics["netSalesCents"]
            m_profit += metrics["profitCents"]
            m_promo_exp += metrics["promotionExpenseCents"]
            m_promo_sales += metrics["netSalesCents"]
            if "gross_profit" in keys or "gross_margin" in {row["metric_key"] for row in shop_rows}:
                m_has_gm = True
                m_gm_sales += metrics["netSalesCents"]
                m_gm_profit += (
                    metrics["grossProfitCents"]
                    if "gross_profit" in keys
                    else _js_round(metrics["netSalesCents"] * metrics["grossMarginBps"] / 10_000)
                )

        if m_has_data:
            ytd_months_with_data += 1
            ytd_sales += m_sales
            ytd_profit += m_profit
            ytd_promo_exp += m_promo_exp
            ytd_promo_sales += m_promo_sales
        if m_has_gm:
            ytd_gm_months += 1
            ytd_gm_profit += m_gm_profit
            ytd_gm_sales += m_gm_sales

        mt_sales, mt_profit = month_target_map.get(month_key, (0, 0))
        monthly_items.append({
            "month": month_key,
            "hasData": m_has_data,
            "netSalesCents": m_sales if m_has_data else None,
            "profitCents": m_profit if m_has_data else None,
            "grossProfitCents": m_gm_profit if m_has_gm else None,
            "grossMarginBps": _js_round(m_gm_profit / m_gm_sales * 10_000) if m_has_gm and m_gm_sales > 0 else None,
            "profitMarginBps": _js_round(m_profit / m_sales * 10_000) if m_has_data and m_sales > 0 else None,
            "promotionExpenseCents": m_promo_exp if m_has_data else None,
            "promotionFeeRatioBps": _js_round(m_promo_exp / m_promo_sales * 10_000) if m_has_data and m_promo_sales > 0 else None,
            "salesTargetCents": mt_sales if mt_sales > 0 else None,
            "profitTargetCents": mt_profit if mt_profit > 0 else None,
        })

    return {
        "year": year,
        "scope": "shop" if norm_shop else "platform" if norm_platform else "project",
        "platform": norm_platform,
        "shopName": norm_shop,
        "availableYears": available_years,
        "factYears": fact_years_sorted,
        "annualTarget": annual_target,
        "totals": {
            "availableMonthCount": ytd_months_with_data,
            "netSalesCents": ytd_sales if ytd_months_with_data > 0 else None,
            "profitCents": ytd_profit if ytd_months_with_data > 0 else None,
            "grossMarginBps": _js_round(ytd_gm_profit / ytd_gm_sales * 10_000) if ytd_gm_months > 0 and ytd_gm_sales > 0 else None,
            "profitMarginBps": _js_round(ytd_profit / ytd_sales * 10_000) if ytd_months_with_data > 0 and ytd_sales > 0 else None,
            "promotionExpenseCents": ytd_promo_exp if ytd_months_with_data > 0 else None,
            "promotionFeeRatioBps": _js_round(ytd_promo_exp / ytd_promo_sales * 10_000) if ytd_months_with_data > 0 and ytd_promo_sales > 0 else None,
        },
        "months": monthly_items,
    }


def annual_progress(year: str, page: int, page_size: int, *, shop_pairs: list[tuple[str, str]] | None = None) -> dict[str, object]:
    validate_year(year)
    months = list(FinanceMonth.objects.filter(status="completed", month__startswith=f"{year}-").order_by("month").values_list("month", flat=True))
    cutoff = months[-1] if months else None
    expected = [f"{year}-{number:02d}" for number in range(1, int(cutoff[5:]) + 1)] if cutoff else []
    facts = FinanceLine.objects.filter(month__in=months, section="summary", scope_type="shop", metric_key__in=METRIC_KEYS)
    targets = FinanceTarget.objects.filter(period_type="year", period_key=year, category="").exclude(platform="")
    fact_scope = Q()
    if shop_pairs is not None:
        if not isinstance(shop_pairs, list) or len(shop_pairs) > 50 or any(
            not isinstance(pair, (tuple, list)) or len(pair) != 2
            or any(not isinstance(value, str) or not value or len(value) > 200 or any(ord(char) < 32 or ord(char) == 127 for char in value) for value in pair)
            for pair in shop_pairs
        ):
            raise FinanceApiError("年度精确店铺范围无效")
        fact_scope, target_scope = Q(pk__in=[]), Q(pk__in=[])
        for platform, name in set(tuple(pair) for pair in shop_pairs):
            fact_scope |= Q(group_name__in=[platform, ""] if platform == "未分组" else [platform], scope_name=name)
            target_scope |= Q(platform=platform, shop_name=name)
        # Filter the native candidate set before limits and pagination.
        facts = facts.filter(fact_scope)
        targets = targets.filter(target_scope)
    pairs = set(facts.values_list("group_name", "scope_name").distinct()[:5001])
    pairs.update(targets.values_list("platform", "shop_name").distinct()[:5001])
    if len(pairs) > 5000:
        raise FinanceApiError("年度店铺数量超过读取上限", status=503, code="service_unavailable")
    pairs = sorted((platform or "未分组", name) for platform, name in pairs if _selectable_shop(name))
    pairs = sorted(set(pairs))
    total = len(pairs)
    selected = pairs[(page - 1) * page_size:page * page_size]
    grouped = defaultdict(list)
    promotions = defaultdict(int)
    goal_map = {}
    if selected:
        fact_filter, target_filter = Q(pk__in=[]), Q(pk__in=[])
        for platform, name in selected:
            groups = [platform, ""] if platform == "未分组" else [platform]
            fact_filter |= Q(group_name__in=groups, scope_name=name)
            target_filter |= Q(platform=platform, shop_name=name)
        rows = list(facts.filter(fact_filter).values("month", "group_name", "scope_name", "metric_key", "amount_cents", "rate_bps").order_by("month", "sort_order")[:20001])
        if len(rows) > 20000:
            raise FinanceApiError("年度财报明细超过读取上限", status=503, code="service_unavailable")
        for row in rows:
            grouped[(row["group_name"] or "未分组", row["scope_name"], row["month"])].append(row)
        promotion_rows = list(
            FinanceLine.objects.filter(
                month__in=months,
                section="kingdee",
                scope_type="shop",
                subject_name__startswith="销售费用_推广费用_",
            )
            .filter(fact_scope)
            .filter(fact_filter)
            .values("month", "group_name", "scope_name")
            .annotate(amount_cents=Sum("amount_cents", default=0))[:5001]
        )
        if len(promotion_rows) > 5000:
            raise FinanceApiError("年度推广费明细超过读取上限", status=503, code="service_unavailable")
        for row in promotion_rows:
            promotions[(row["group_name"] or "未分组", row["scope_name"], row["month"])] += int(row["amount_cents"] or 0)
        goal_map = {(goal.platform, goal.shop_name): goal for goal in targets.filter(target_filter)}
    items = []
    for platform, name in selected:
        available, gross_margin_available, sales, profit = [], [], 0, 0
        gross_profit, gross_margin_sales, promotion_expense, promotion_sales = 0, 0, 0, 0
        for month in months:
            rows = grouped.get((platform, name, month), [])
            keys = {row["metric_key"] for row in rows if row["amount_cents"] is not None}
            if "net_sales" not in keys or not ("profit" in keys or {"small_profit", "other_expense_total"}.issubset(keys)):
                continue
            metrics = _metrics(rows, promotions.get((platform, name, month), 0))
            available.append(month)
            sales += metrics["netSalesCents"]
            profit += metrics["profitCents"]
            promotion_sales += metrics["netSalesCents"]
            promotion_expense += metrics["promotionExpenseCents"]
            if "gross_profit" in keys or "gross_margin" in {row["metric_key"] for row in rows}:
                gross_margin_available.append(month)
                gross_margin_sales += metrics["netSalesCents"]
                gross_profit += metrics["grossProfitCents"] if "gross_profit" in keys else _js_round(metrics["netSalesCents"] * metrics["grossMarginBps"] / 10_000)
        goal = goal_map.get((platform, name))
        sales_target = goal.sales_target_cents if goal else 0
        profit_target = goal.profit_target_cents if goal else 0
        gross_margin = _js_round(gross_profit / gross_margin_sales * 10_000) if gross_margin_available and gross_margin_sales != 0 else None
        promotion_ratio = _js_round(promotion_expense / promotion_sales * 10_000) if available and promotion_sales != 0 else None
        gross_margin_target = goal.gross_margin_bps if goal else 0
        promotion_target = goal.promotion_fee_ratio_bps if goal else 0
        items.append({
            "key": json.dumps([platform, name], ensure_ascii=False, separators=(",", ":")),
            "platform": platform, "shopName": name, "manager": goal.manager if goal else "",
            "target": target_payload(goal) if goal else None,
            "netSalesCents": sales if available else None, "profitCents": profit if available else None,
            "grossProfitCents": gross_profit if gross_margin_available else None,
            "grossMarginSalesCents": gross_margin_sales if gross_margin_available else None,
            "promotionExpenseCents": promotion_expense if available else None,
            "promotionSalesCents": promotion_sales if available else None,
            "salesProgress": sales / sales_target if available and sales_target > 0 else None,
            "profitProgress": profit / profit_target if available and profit_target > 0 else None,
            "grossMarginBps": gross_margin,
            "grossMarginGapBps": gross_margin - gross_margin_target if gross_margin is not None and gross_margin_target > 0 else None,
            "promotionFeeRatioBps": promotion_ratio,
            "promotionFeeGapBps": promotion_ratio - promotion_target if promotion_ratio is not None and promotion_target > 0 else None,
            "availableMonths": available, "missingMonths": [month for month in expected if month not in available],
            "missingGrossMarginMonths": [month for month in expected if month not in gross_margin_available],
        })
    return {"year": year, "cutoffMonth": cutoff, "availableMonths": months,
            "missingMonths": [month for month in expected if month not in months], "items": items,
            "pagination": {"page": page, "pageSize": page_size, "total": total, "returned": len(items), "truncated": page * page_size < total}}
