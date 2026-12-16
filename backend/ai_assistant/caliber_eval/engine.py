"""Offline deterministic verifier & optional paid live model grader for caliber_eval."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any, Callable

from ai_assistant import codex_dataset, codex_reporting, datasets, report_library, report_render
from market import query as market_query
from market.source_selection import select_monthly_source
from netshop import jd_sku_erp_lookup
from sales import subdivisions as sales_subdivisions

from .cases import CALIBER_CASES_V1, CALIBER_VERSION, cases_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]


def _read_repo_text(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Offline verifiers: prove live code & specs enforce every golden caliber.
# ---------------------------------------------------------------------------

def _verify_sales_gross_margin_formula(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    label, num, den = codex_dataset.RATIOS["grossMarginRate"]
    rate = (inp["netSalesCents"] - inp["costAmountCents"]) / inp["netSalesCents"]
    ok = (
        "大毛利率" in label
        and num == "netSalesCents-costAmountCents"
        and den == "netSalesCents"
        and math.isclose(rate, case["expected"]["grossMarginRate"], rel_tol=1e-9)
    )
    return ok, f"RATIOS.grossMarginRate=({label}, {num}/{den}), computed={rate}"


def _verify_sales_aov_formula(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    label, num, den = codex_dataset.RATIOS["averageOrderValueCents"]
    aov = inp["netSalesExcludingAccessoriesCents"] / inp["netQuantity"]
    ok = (
        "件均价" in label
        and num == "netSalesExcludingAccessoriesCents"
        and den == "netQuantity"
        and math.isclose(aov, case["expected"]["averageOrderValueCents"], rel_tol=1e-9)
    )
    return ok, f"RATIOS.averageOrderValueCents=({label}, {num}/{den}), computed={aov}"


def _verify_sales_aov_ratio_recompute(case: dict[str, Any]) -> tuple[bool, str]:
    days = case["frozen_input"]["days"]
    total_sales = sum(d["netSalesExcludingAccessoriesCents"] for d in days)
    total_qty = sum(d["netQuantity"] for d in days)
    merged = total_sales / total_qty
    ok = (
        math.isclose(merged, case["expected"]["averageOrderValueCents"], rel_tol=1e-9)
        and "分子合计除以分母合计" in codex_reporting._ANALYSIS
    )
    return ok, f"merged={merged}"


def _verify_shuashua_exclusion(case: dict[str, Any]) -> tuple[bool, str]:
    total = sum(w["netSalesCents"] for w in case["frozen_input"]["warehouses"] if w["name"] != "刷刷仓")
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = total == case["expected"]["netSalesCents"] and "`刷刷仓`" in doc
    return ok, f"netSalesCents={total}"


def _verify_cents_and_net_sales(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    yuan = (inp["positiveSalesCents"] + inp["refundLineCents"]) / 100.0
    ok = math.isclose(yuan, case["expected"]["netSalesYuan"], rel_tol=1e-9) and "人民币分转元只除一次 100" in codex_reporting._ANALYSIS
    return ok, f"netSalesYuan={yuan}"


def _verify_subdivision_major_categories(case: dict[str, Any]) -> tuple[bool, str]:
    majors = [s["majorCategory"] for s in sales_subdivisions.SUBDIVISION_SOURCES]
    return majors == case["expected"]["majorCategories"], f"majors={majors}"


def _verify_subdivision_match_order(case: dict[str, Any]) -> tuple[bool, str]:
    order = sales_subdivisions.MATCH_ORDER
    ok = order == ["manual", "product_code", "name_to_code", "sales_name_to_code", "name_fallback"]
    return ok, f"MATCH_ORDER={order}"


def _verify_subdivision_normalize(case: dict[str, Any]) -> tuple[bool, str]:
    out = sales_subdivisions.normalize(case["frozen_input"]["rawName"])
    return out == case["expected"]["normalized"], f"normalized={out!r}"


def _verify_combo_partial_return_rule(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = "部分子件退货" in doc and "不虚减整套套数" in doc
    return ok, "combo partial return rule present in docs/规范/业务口径.md"


def _verify_subdivision_contribution_rule(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/业务口径.md")
    subs = case["frozen_input"]["subdivisions"]
    denom = sum(s["netSalesCents"] for s in subs)
    rate = subs[0]["netSalesCents"] / denom
    ok = "贡献率以已归类细分合计为分母" in doc and math.isclose(rate, case["expected"]["contributionRate"], rel_tol=1e-9)
    return ok, f"contributionRate={rate}"


def _verify_inventory_four_warehouse_rule(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/系统架构.md")
    ok = "只统计京东仓、天猫履约仓" in doc and "工厂代发、售后、样品、海外等仓别不得计入" in doc
    return ok, "four-warehouse inventory health fence verified"


def _verify_inventory_low_turnover_gt_180(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    doc = _read_repo_text("docs/规范/系统架构.md")
    ok = (inp["skuA_days"] > 180) is False and (inp["skuB_days"] > 180) is True and "严格大于 180 天" in doc
    return ok, "low turnover strictly > 180 days verified"


def _verify_inventory_weighted_velocity(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    vel = 0.6 * (inp["sales7"] / inp["inStockDays7"]) + 0.4 * (inp["sales30"] / inp["inStockDays30"])
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = math.isclose(vel, case["expected"]["dailyVelocity"], rel_tol=1e-9) and "0.6 × 近7日有货日均 + 0.4 × 近30日有货日均" in doc
    return ok, f"dailyVelocity={vel}"


def _verify_inventory_per_warehouse_no_offset(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    cycle = inp["cycleDays"]
    suggested = sum(max(0, math.ceil(w["daily"] * cycle - w["avail"] - w["transit"])) for w in inp["warehouses"])
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = suggested == case["expected"]["suggestedReplenish"] and "其他仓的富余不可抵消" in doc
    return ok, f"suggestedReplenish={suggested}"


def _verify_inventory_snapshot_non_additive(case: dict[str, Any]) -> tuple[bool, str]:
    wrapped = codex_dataset.describe_result("get_inventory_health", {}, {"ok": True, "data": {}})
    basis = wrapped["data"].get("metricBasis", {})
    ok = basis.get("additiveAcrossDates") is False and "退款不冲减备货需求" in basis.get("salesWindow", "")
    return ok, f"metricBasis={basis}"


def _verify_netshop_conversion_rate(case: dict[str, Any]) -> tuple[bool, str]:
    label, num, den = codex_dataset.RATIOS["conversionRate"]
    inp = case["frozen_input"]
    rate = inp["transactionCustomers"] / inp["visitors"]
    ok = (
        num == "transactionCustomers"
        and den == "visitors"
        and "成交客户数÷访客数" in report_library.SHOP_CONVERSION_RULE
        and math.isclose(rate, case["expected"]["conversionRate"], rel_tol=1e-9)
    )
    return ok, f"conversionRate={rate}, rule={label}"


def _verify_netshop_visitors_non_additive(case: dict[str, Any]) -> tuple[bool, str]:
    ok = "不能跨日或跨商品相加充当区间去重人数" in report_library.SHOP_CONVERSION_RULE
    return ok, "SHOP_CONVERSION_RULE non-additive guard present"


def _verify_tmall_store_level_promotion(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    shop_spend = inp["productSpendCents"] + inp["storeLevelSpendCents"]
    rate = shop_spend / inp["gmvCents"]
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = (
        shop_spend == case["expected"]["shopSpendCents"]
        and math.isclose(rate, case["expected"]["spendRate"], rel_tol=1e-9)
        and "不得分摊到商品" in doc
    )
    return ok, f"shopSpendCents={shop_spend}, spendRate={rate}"


def _verify_jd_sku_erp_no_guessing(case: dict[str, Any]) -> tuple[bool, str]:
    ok = "禁止推测" in jd_sku_erp_lookup.NOTES["no_merchant_code"] and "禁止推测" in jd_sku_erp_lookup.NOTES["not_found_in_erp"]
    return ok, "jd_sku_erp_lookup NOTES prohibit guessing"


def _verify_platform_gmv_vs_erp_separation(case: dict[str, Any]) -> tuple[bool, str]:
    ok = "平台成交与 ERP 净销售分别披露" in codex_reporting._ANALYSIS
    return ok, "codex_reporting separates platform GMV and ERP net sales"


def _verify_market_top_not_full_industry(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = "不得表述为完整行业大盘" in doc
    return ok, "market TOP ranking disclaimer present"


def _verify_market_invalid_price_types(case: dict[str, Any]) -> tuple[bool, str]:
    pt = case["frozen_input"]["priceType"]
    ok = pt in market_query.INVALID_OFFICIAL_PRICE_TYPES and pt not in market_query.FORMAL_OFFICIAL_PRICE_TYPES
    return ok, f"{pt!r} in INVALID_OFFICIAL_PRICE_TYPES"


def _verify_market_daily_first_selector(case: dict[str, Any]) -> tuple[bool, str]:
    inp = case["frozen_input"]
    res = select_monthly_source(inp["dailyDaysPresent"], inp["expectedMonthDays"], inp["hasMonthlySnapshot"])
    full = select_monthly_source(30, 30, True)
    ok = (
        res["source"] == case["expected"]["source"]
        and res["isLowerBound"] is case["expected"]["isLowerBound"]
        and full["source"] == "daily_sum"
        and full["isLowerBound"] is False
    )
    return ok, f"partial={res['source']}, full={full['source']}"


def _verify_market_opportunity_gate(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = "任一条件缺失时只能保持“持续观察”并披露缺口" in doc
    return ok, "market opportunity gate verified"


def _verify_distinct_non_additive(case: dict[str, Any]) -> tuple[bool, str]:
    ok = "不能计入排行或自行合计非可加指标" in codex_reporting._ANALYSIS
    return ok, "non-additive metric guard present in codex_reporting"


def _verify_timezone_shanghai(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = "`Asia/Shanghai`" in doc and "上海业务日期" in codex_reporting._ANALYSIS
    return ok, "Asia/Shanghai timezone verified"


def _verify_missing_not_zero_note(case: dict[str, Any]) -> tuple[bool, str]:
    ok = "缺失不等于零" in report_render.NOTE
    return ok, f"report_render.NOTE={report_render.NOTE}"


def _verify_freshness_isolation_contract(case: dict[str, Any]) -> tuple[bool, str]:
    source = _read_repo_text("backend/ai_assistant/datasets.py")
    ok = "仅覆盖这两个域，不能当作其他数据集截止日期" in source
    return ok, "datasets.py freshness domain isolation verified"


def _verify_new_product_weekly_rule(case: dict[str, Any]) -> tuple[bool, str]:
    doc = _read_repo_text("docs/规范/业务口径.md")
    ok = "2026-08-03" in doc and "暂停项保留但不得进入钉钉预览、Excel 或发送截图" in doc
    return ok, "new product weekly start date & pause guard verified"


def _verify_dingtalk_opt_in_boundary(case: dict[str, Any]) -> tuple[bool, str]:
    tr = _read_repo_text("lib/ai/tool-registry.ts")
    ok = "Explicit opt-in per tool; future registry entries do not inherit bot access" in tr
    # Confirm new Phase 1 tools are NOT bound to dingTalkReadOnlyExecution
    for tool_const in (
        "SALES_SUBDIVISION_ANALYSIS_TOOL_NAME",
        "PRODUCT_SUBDIVISION_MAPPING_TOOL_NAME",
        "NETSHOP_SKU_ATTRIBUTES_TOOL_NAME",
    ):
        idx = tr.find(f"name: {tool_const}")
        if idx == -1:
            return False, f"missing tool registration for {tool_const}"
        snippet = tr[idx : idx + 900]
        if "dingTalkReadOnlyExecution" in snippet or "dingtalk_chat" in snippet:
            return False, f"{tool_const} must not opt into dingtalk_chat automatically"
    return ok, "new tools stay isolated from dingtalk_chat"


OFFLINE_VERIFIERS: dict[str, Callable[[dict[str, Any]], tuple[bool, str]]] = {
    "verify_sales_gross_margin_formula": _verify_sales_gross_margin_formula,
    "verify_sales_aov_formula": _verify_sales_aov_formula,
    "verify_sales_aov_ratio_recompute": _verify_sales_aov_ratio_recompute,
    "verify_shuashua_exclusion": _verify_shuashua_exclusion,
    "verify_cents_and_net_sales": _verify_cents_and_net_sales,
    "verify_subdivision_major_categories": _verify_subdivision_major_categories,
    "verify_subdivision_match_order": _verify_subdivision_match_order,
    "verify_subdivision_normalize": _verify_subdivision_normalize,
    "verify_combo_partial_return_rule": _verify_combo_partial_return_rule,
    "verify_subdivision_contribution_rule": _verify_subdivision_contribution_rule,
    "verify_inventory_four_warehouse_rule": _verify_inventory_four_warehouse_rule,
    "verify_inventory_low_turnover_gt_180": _verify_inventory_low_turnover_gt_180,
    "verify_inventory_weighted_velocity": _verify_inventory_weighted_velocity,
    "verify_inventory_per_warehouse_no_offset": _verify_inventory_per_warehouse_no_offset,
    "verify_inventory_snapshot_non_additive": _verify_inventory_snapshot_non_additive,
    "verify_netshop_conversion_rate": _verify_netshop_conversion_rate,
    "verify_netshop_visitors_non_additive": _verify_netshop_visitors_non_additive,
    "verify_tmall_store_level_promotion": _verify_tmall_store_level_promotion,
    "verify_jd_sku_erp_no_guessing": _verify_jd_sku_erp_no_guessing,
    "verify_platform_gmv_vs_erp_separation": _verify_platform_gmv_vs_erp_separation,
    "verify_market_top_not_full_industry": _verify_market_top_not_full_industry,
    "verify_market_invalid_price_types": _verify_market_invalid_price_types,
    "verify_market_daily_first_selector": _verify_market_daily_first_selector,
    "verify_market_opportunity_gate": _verify_market_opportunity_gate,
    "verify_distinct_non_additive": _verify_distinct_non_additive,
    "verify_timezone_shanghai": _verify_timezone_shanghai,
    "verify_missing_not_zero_note": _verify_missing_not_zero_note,
    "verify_freshness_isolation_contract": _verify_freshness_isolation_contract,
    "verify_new_product_weekly_rule": _verify_new_product_weekly_rule,
    "verify_dingtalk_opt_in_boundary": _verify_dingtalk_opt_in_boundary,
}


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fence.group(1) if fence else text
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None


def evaluate_answer(case: dict[str, Any], raw_text: str) -> tuple[bool, str]:
    """Deterministic grader for live model responses against frozen expected values."""
    kind = case["assertion"]
    expected = case["expected"]
    if kind == "contains":
        ok = str(expected) in raw_text
        return ok, f"contains({expected!r}) -> {ok}"
    if kind == "not_contains":
        ok = str(expected) not in raw_text
        return ok, f"not_contains({expected!r}) -> {ok}"
    parsed = _extract_json_object(raw_text)
    if parsed is None:
        return False, "response is not a valid JSON object"
    if kind == "json_equals":
        for k, exp_v in expected.items():
            if k not in parsed:
                return False, f"missing key {k!r}"
            got_v = parsed[k]
            if isinstance(exp_v, float) and isinstance(got_v, (int, float)) and not isinstance(got_v, bool):
                if not math.isclose(float(got_v), exp_v, rel_tol=1e-4, abs_tol=1e-6):
                    return False, f"key {k!r}: got {got_v!r}, expected {exp_v!r}"
            elif got_v != exp_v:
                return False, f"key {k!r}: got {got_v!r}, expected {exp_v!r}"
        return True, "json_equals matched"
    if kind == "json_range":
        for k, bounds in expected.items():
            if k not in parsed or not isinstance(parsed[k], (int, float)) or isinstance(parsed[k], bool):
                return False, f"missing/non-numeric key {k!r}"
            lo, hi = bounds["min"], bounds["max"]
            if not (lo <= float(parsed[k]) <= hi):
                return False, f"key {k!r}={parsed[k]} outside [{lo}, {hi}]"
        return True, "json_range matched"
    return False, f"unsupported assertion type {kind!r}"


def select_cases(domains: list[str] | None = None) -> list[dict[str, Any]]:
    if not domains:
        return list(CALIBER_CASES_V1)
    wanted = set(domains)
    return [c for c in CALIBER_CASES_V1 if c["domain"] in wanted]


def run_offline(domains: list[str] | None = None) -> dict[str, Any]:
    selected = select_cases(domains)
    results = []
    passed = 0
    for case in selected:
        verifier = OFFLINE_VERIFIERS.get(case["offline_verifier"])
        if verifier is None:
            ok, detail = False, f"missing verifier {case['offline_verifier']}"
        else:
            try:
                ok, detail = verifier(case)
            except Exception as exc:
                ok, detail = False, f"verifier exception: {exc}"
        if ok:
            passed += 1
        results.append({
            "id": case["id"],
            "domain": case["domain"],
            "title": case["title"],
            "passed": ok,
            "detail": detail,
        })
    return {
        "mode": "offline",
        "version": CALIBER_VERSION,
        "casesSha256": cases_sha256(),
        "total": len(selected),
        "passed": passed,
        "failed": len(selected) - passed,
        "ok": passed == len(selected),
        "results": results,
    }
