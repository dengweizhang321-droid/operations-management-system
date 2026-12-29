"""30 frozen golden business-caliber cases anchored to docs/规范/业务口径.md.

Every case pairs:
1) An exact authority reference in our repository's business rules / code.
2) A frozen question + input + strict assertion for optional live model eval.
3) A zero-cost offline verifier key checked against actual live code invariants.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

CALIBER_VERSION = "business-caliber-v1"

CALIBER_CASES_V1: tuple[dict[str, Any], ...] = (
    # =========================================================================
    # 1. 销售与毛利口径 (sales_margin: 5 cases)
    # =========================================================================
    {
        "id": "sales-01-gross-margin-formula",
        "domain": "sales_margin",
        "title": "销售分析大毛利率按分摊后金额减货品成本核算",
        "authority": "docs/规范/业务口径.md#L7 & backend/ai_assistant/codex_dataset.py:RATIOS",
        "question": "某期分摊后金额 100000 分、货品成本 60000 分、费用分摊 10000 分、订单毛利 30000 分，按销售分析大毛利率口径计算 grossMarginRate（保留4位小数）。",
        "frozen_input": {"netSalesCents": 100000, "costAmountCents": 60000, "feeCents": 10000, "orderGrossProfitCents": 30000},
        "assertion": "json_equals",
        "expected": {"grossMarginRate": 0.4},
        "offline_verifier": "verify_sales_gross_margin_formula",
    },
    {
        "id": "sales-02-aov-per-unit-excluding-accessories",
        "domain": "sales_margin",
        "title": "客单价固定为件均价（剔除配件净销售额 ÷ 净数量）",
        "authority": "docs/规范/业务口径.md#L9 & backend/ai_assistant/codex_dataset.py:RATIOS",
        "question": "本期净销售额 120000 分（其中剔除配件净销售额 100000 分）、订单数 50、净数量 100，按统一客单价口径计算 averageOrderValueCents。",
        "frozen_input": {"netSalesCents": 120000, "netSalesExcludingAccessoriesCents": 100000, "orderCount": 50, "netQuantity": 100},
        "assertion": "json_equals",
        "expected": {"averageOrderValueCents": 1000},
        "offline_verifier": "verify_sales_aov_formula",
    },
    {
        "id": "sales-03-aov-no-daily-average",
        "domain": "sales_margin",
        "title": "周/月粗粒度客单价须分子分母分别求和后再相除",
        "authority": "docs/规范/业务口径.md#L9",
        "question": "第1天剔除配件净销额 10000 分、净数量 1 件（客单价 10000 分）；第2天剔除配件净销额 30000 分、净数量 9 件（客单价 3333 分）。两天合并客单价 averageOrderValueCents 是多少？",
        "frozen_input": {"days": [{"netSalesExcludingAccessoriesCents": 10000, "netQuantity": 1}, {"netSalesExcludingAccessoriesCents": 30000, "netQuantity": 9}]},
        "assertion": "json_equals",
        "expected": {"averageOrderValueCents": 4000},
        "offline_verifier": "verify_sales_aov_ratio_recompute",
    },
    {
        "id": "sales-04-exclude-shuashua-warehouse",
        "domain": "sales_margin",
        "title": "刷刷仓必须排除在经营指标之外",
        "authority": "docs/规范/业务口径.md#L11",
        "question": "正常仓净销额 80000 分，刷刷仓净销额 20000 分，正式经营口径净销额 netSalesCents 是多少？",
        "frozen_input": {"warehouses": [{"name": "华南仓", "netSalesCents": 80000}, {"name": "刷刷仓", "netSalesCents": 20000}]},
        "assertion": "json_equals",
        "expected": {"netSalesCents": 80000},
        "offline_verifier": "verify_shuashua_exclusion",
    },
    {
        "id": "sales-05-cents-to-yuan-and-negative-refund",
        "domain": "sales_margin",
        "title": "金额按人民币分存储、净销售额包含负值退款",
        "authority": "docs/规范/业务口径.md#L6",
        "question": "正向分摊金额 50000 分、退款行金额 -5000 分，净销售额折合人民币元 netSalesYuan 是多少？",
        "frozen_input": {"positiveSalesCents": 50000, "refundLineCents": -5000},
        "assertion": "json_equals",
        "expected": {"netSalesYuan": 450.0},
        "offline_verifier": "verify_cents_and_net_sales",
    },
    # =========================================================================
    # 2. 品类细分与组合装口径 (subdivision_combo: 5 cases)
    # =========================================================================
    {
        "id": "subdiv-01-major-categories-and-levels",
        "domain": "subdivision_combo",
        "title": "三大类目覆盖与开水器二三级归并",
        "authority": "docs/规范/业务口径.md#L8 & backend/sales/subdivisions.py",
        "question": "品类细分当前覆盖哪三个大类目？返回 majorCategories 数组（按注册顺序）。",
        "frozen_input": {},
        "assertion": "json_equals",
        "expected": {"majorCategories": ["直饮机", "净水器", "开水器"]},
        "offline_verifier": "verify_subdivision_major_categories",
    },
    {
        "id": "subdiv-02-match-precedence",
        "domain": "subdivision_combo",
        "title": "货品细分映射优先级固定为手动>静态代码>档案名>销售名>兜底",
        "authority": "docs/规范/业务口径.md#L8 & backend/sales/subdivisions.py:MATCH_ORDER",
        "question": "同一规格代码既有静态映射（细分A）又有管理员手动归类（细分B），最终生效的细分名称 subdivision 是什么？",
        "frozen_input": {"staticLabel": "细分A", "manualOverride": "细分B"},
        "assertion": "json_equals",
        "expected": {"subdivision": "细分B"},
        "offline_verifier": "verify_subdivision_match_order",
    },
    {
        "id": "subdiv-03-normalization-nfkc-strip-casefold",
        "domain": "subdivision_combo",
        "title": "货品名称比较前统一 NFKC、去全部空白与 casefold",
        "authority": "docs/规范/业务口径.md#L8 & backend/sales/subdivisions.py:normalize",
        "question": "名称 'ＡＢＣ　123 ' 经统一规范化后的键 normalized 是什么？",
        "frozen_input": {"rawName": "ＡＢＣ　123 "},
        "assertion": "json_equals",
        "expected": {"normalized": "abc123"},
        "offline_verifier": "verify_subdivision_normalize",
    },
    {
        "id": "subdiv-04-combo-partial-return-attribution",
        "domain": "subdivision_combo",
        "title": "组合装部分子件退货回冲金额成本但不虚减整套套数",
        "authority": "docs/规范/业务口径.md#L8",
        "question": "同一平台订单正向售出 1 套开水器+底座组合装（金额 100000 分），随后仅退回底座子件（-15000 分、未凑成整套退货），该组合装净金额 netAmountCents 与净套数 netSets 分别是多少？",
        "frozen_input": {"forwardComboSets": 1, "forwardAmountCents": 100000, "partialChildReturnAmountCents": -15000},
        "assertion": "json_equals",
        "expected": {"netAmountCents": 85000, "netSets": 1},
        "offline_verifier": "verify_combo_partial_return_rule",
    },
    {
        "id": "subdiv-05-contribution-rate-denominator",
        "domain": "subdivision_combo",
        "title": "品类细分贡献率以已归类细分合计为分母（不含未归类）",
        "authority": "docs/规范/业务口径.md#L8",
        "question": "细分A 净销额 60000 分，细分B 净销额 40000 分，未归类 25000 分，细分A 的贡献率 contributionRate 是多少？",
        "frozen_input": {"subdivisions": [{"name": "细分A", "netSalesCents": 60000}, {"name": "细分B", "netSalesCents": 40000}], "unclassifiedCents": 25000},
        "assertion": "json_equals",
        "expected": {"contributionRate": 0.6},
        "offline_verifier": "verify_subdivision_contribution_rule",
    },
    # =========================================================================
    # 3. 库存健康、库龄与补货口径 (inventory_replenishment: 5 cases)
    # =========================================================================
    {
        "id": "inv-01-health-four-warehouses-only",
        "domain": "inventory_replenishment",
        "title": "库存健康分布仅统计京东/天猫菜鸟/精确广东/自营四类仓",
        "authority": "docs/规范/系统架构.md#L11",
        "question": "京东仓 100 件、自营仓 50 件、工厂代发仓 300 件、样品仓 20 件，纳入库存健康分布的合计件数 includedQty 是多少？",
        "frozen_input": {"warehouses": [{"type": "jd", "qty": 100}, {"type": "self", "qty": 50}, {"type": "factory_drop", "qty": 300}, {"type": "sample", "qty": 20}]},
        "assertion": "json_equals",
        "expected": {"includedQty": 150},
        "offline_verifier": "verify_inventory_four_warehouse_rule",
    },
    {
        "id": "inv-02-low-turnover-strictly-gt-180",
        "domain": "inventory_replenishment",
        "title": "低周转判定为严格大于 180 天（等于 180 天不算低周转）",
        "authority": "docs/规范/系统架构.md#L11 & docs/规范/业务口径.md#L24",
        "question": "SKU-A 周转天数恰好 180 天，SKU-B 周转天数 181 天，判断二者是否属于低周转 isLowTurnover。",
        "frozen_input": {"skuA_days": 180, "skuB_days": 181},
        "assertion": "json_equals",
        "expected": {"skuA": False, "skuB": True},
        "offline_verifier": "verify_inventory_low_turnover_gt_180",
    },
    {
        "id": "inv-03-weighted-velocity-with-stockout-exclusion",
        "domain": "inventory_replenishment",
        "title": "补货日均动销剔除整天断货日并按 0.6×近7日 + 0.4×近30日加权",
        "authority": "docs/规范/业务口径.md#L12 & #L23",
        "question": "近7日正销量 50 件（其中 2 天整天断货、有效有货 5 天），近30日正销量 150 件（全 30 天有货），计算加权日均动销 dailyVelocity。",
        "frozen_input": {"sales7": 50, "inStockDays7": 5, "sales30": 150, "inStockDays30": 30},
        "assertion": "json_equals",
        "expected": {"dailyVelocity": 8.0},
        "offline_verifier": "verify_inventory_weighted_velocity",
    },
    {
        "id": "inv-04-per-warehouse-replenish-no-offset",
        "domain": "inventory_replenishment",
        "title": "分仓建议补货先单仓取非负缺口再求和，他仓富余不可抵消",
        "authority": "docs/规范/业务口径.md#L23",
        "question": "补货周期 30 天：仓A 日均 2 件、可用 10 件、在途 0（缺口 50）；仓B 日均 1 件、可用 100 件、在途 0（富余 70）。合计建议补货 suggestedReplenish 是多少？",
        "frozen_input": {"cycleDays": 30, "warehouses": [{"daily": 2, "avail": 10, "transit": 0}, {"daily": 1, "avail": 100, "transit": 0}]},
        "assertion": "json_equals",
        "expected": {"suggestedReplenish": 50},
        "offline_verifier": "verify_inventory_per_warehouse_no_offset",
    },
    {
        "id": "inv-05-stock-snapshot-not-additive-across-dates",
        "domain": "inventory_replenishment",
        "title": "库存快照不可跨日相加，且退款不冲减备货需求",
        "authority": "docs/规范/业务口径.md#L12 & backend/ai_assistant/codex_dataset.py:describe_result",
        "question": "12月1日库存 100 件、12月2日库存 95 件，能否把两天库存相加得到 195 件？返回 canSumAcrossDates 布尔值。",
        "frozen_input": {"day1Stock": 100, "day2Stock": 95},
        "assertion": "json_equals",
        "expected": {"canSumAcrossDates": False},
        "offline_verifier": "verify_inventory_snapshot_non_additive",
    },
    # =========================================================================
    # 4. 网店商品与推广口径 (netshop_promotion: 5 cases)
    # =========================================================================
    {
        "id": "netshop-01-conversion-rate-customers-over-visitors",
        "domain": "netshop_promotion",
        "title": "成交转化率固定为成交客户数 ÷ 访客数（非订单数/件数）",
        "authority": "backend/ai_assistant/report_library.py:SHOP_CONVERSION_RULE & codex_dataset.py:RATIOS",
        "question": "某商品访客数 1000、成交客户数 40、成交订单数 45、成交件数 60，计算成交转化率 conversionRate。",
        "frozen_input": {"visitors": 1000, "transactionCustomers": 40, "orders": 45, "quantity": 60},
        "assertion": "json_equals",
        "expected": {"conversionRate": 0.04},
        "offline_verifier": "verify_netshop_conversion_rate",
    },
    {
        "id": "netshop-02-visitors-not-sum-across-skus-or-days",
        "domain": "netshop_promotion",
        "title": "访客数与成交客户数不可跨日或跨商品直加充当区间去重人数",
        "authority": "backend/ai_assistant/report_library.py:SHOP_CONVERSION_RULE",
        "question": "同 SPU 下三个 SKU 访客数分别为 500、400、300，能否直接相加为 1200 作为店铺去重访客数？返回 canSumAsDeduplicated。",
        "frozen_input": {"skuVisitors": [500, 400, 300]},
        "assertion": "json_equals",
        "expected": {"canSumAsDeduplicated": False},
        "offline_verifier": "verify_netshop_visitors_non_additive",
    },
    {
        "id": "netshop-03-tmall-store-level-spend-not-allocated",
        "domain": "netshop_promotion",
        "title": "天猫店铺级推广计入店铺总额和费率分子但不分摊到商品",
        "authority": "docs/规范/业务口径.md#L21 & backend/ai_assistant/codex_dataset.py",
        "question": "天猫某店商品级推广花费 8000 分，店铺直达花费 2000 分，同店商品成交 100000 分。求店铺推广总花费 shopSpendCents、商品级合计花费 productSpendCents 与店铺推广费率 spendRate。",
        "frozen_input": {"productSpendCents": 8000, "storeLevelSpendCents": 2000, "gmvCents": 100000},
        "assertion": "json_equals",
        "expected": {"shopSpendCents": 10000, "productSpendCents": 8000, "spendRate": 0.1},
        "offline_verifier": "verify_tmall_store_level_promotion",
    },
    {
        "id": "netshop-04-jd-sku-erp-exact-match-only",
        "domain": "netshop_promotion",
        "title": "京东 SKU 查 ERP 仅按 SKU 商家编码精确匹配，缺失禁止猜测",
        "authority": "backend/netshop/jd_sku_erp_lookup.py",
        "question": "某京东 SKU 主数据中 SKU商家编码为空，能否凭商品标题相似性推测一个 ERP 编码？返回 allowGuessing。",
        "frozen_input": {"skuId": "100263725132", "merchantCode": ""},
        "assertion": "json_equals",
        "expected": {"allowGuessing": False},
        "offline_verifier": "verify_jd_sku_erp_no_guessing",
    },
    {
        "id": "netshop-05-platform-gmv-not-erp-net-sales",
        "domain": "netshop_promotion",
        "title": "网店平台成交额与 ERP 发货净销售额口径不同，不得混为一谈",
        "authority": "backend/ai_assistant/codex_reporting.py#L22 & codex_dataset.py#L338",
        "question": "网店商智成交金额能否直接替代 ERP 财务发货净销售额计算大毛利率？返回 canSubstitute。",
        "frozen_input": {},
        "assertion": "json_equals",
        "expected": {"canSubstitute": False},
        "offline_verifier": "verify_platform_gmv_vs_erp_separation",
    },
    # =========================================================================
    # 5. 市场榜单与价格带口径 (market_ranking: 5 cases)
    # =========================================================================
    {
        "id": "market-01-top-ranking-not-full-industry",
        "domain": "market_ranking",
        "title": "市场分析仅代表当前 TOP 榜单覆盖口径，不代表完整行业大盘",
        "authority": "docs/规范/业务口径.md#L15",
        "question": "系统市场模块汇总的销售额能否表述为完整行业全量大盘？返回 representsFullIndustry。",
        "frozen_input": {},
        "assertion": "json_equals",
        "expected": {"representsFullIndustry": False},
        "offline_verifier": "verify_market_top_not_full_industry",
    },
    {
        "id": "market-02-official-price-no-silent-upgrade",
        "domain": "market_ranking",
        "title": "定金、分期金额、起售价、价格区间不能静默升级为正式定位价",
        "authority": "docs/规范/业务口径.md#L16 & backend/market/query.py:INVALID_OFFICIAL_PRICE_TYPES",
        "question": "某榜单商品识别出的价格类型为'定金'，能否直接纳入正式价格带分析？返回 eligibleForOfficialPriceBand。",
        "frozen_input": {"priceType": "定金"},
        "assertion": "json_equals",
        "expected": {"eligibleForOfficialPriceBand": False},
        "offline_verifier": "verify_market_invalid_price_types",
    },
    {
        "id": "market-03-daily-first-monthly-source",
        "domain": "market_ranking",
        "title": "市场月度口径日榜覆盖完整时优先用日榜，否则回退月榜并标下限",
        "authority": "backend/market/source_selection.py:select_monthly_source",
        "question": "某月应有 30 天，日榜仅覆盖 18 天，但存在完整月榜快照，应选哪种来源 source 及是否标下限 isLowerBound？",
        "frozen_input": {"dailyDaysPresent": 18, "expectedMonthDays": 30, "hasMonthlySnapshot": True},
        "assertion": "json_equals",
        "expected": {"source": "monthly_top_snapshot", "isLowerBound": True},
        "offline_verifier": "verify_market_daily_first_selector",
    },
    {
        "id": "market-04-opportunity-matrix-five-gates",
        "domain": "market_ranking",
        "title": "市场机会矩阵缺任一条件只能保持持续观察，不得输出建议进入",
        "authority": "docs/规范/业务口径.md#L17",
        "question": "单一类目、单一 scope、单一 SKU 维度且月份连续，但部分商品正式价格缺失，此时机会矩阵结论 recommendation 只能是什么？",
        "frozen_input": {"officialPricesComplete": False},
        "assertion": "json_equals",
        "expected": {"recommendation": "持续观察"},
        "offline_verifier": "verify_market_opportunity_gate",
    },
    {
        "id": "market-05-monthly-distinct-brands-not-additive",
        "domain": "market_ranking",
        "title": "月度去重品牌数与比率型指标不可逐月直加",
        "authority": "docs/规范/业务口径.md#L15",
        "question": "1月品牌数 60、2月品牌数 58、3月品牌数 62，能否把三月品牌数直接相加得到季度去重品牌数 180？返回 canSum。",
        "frozen_input": {"monthlyBrands": [60, 58, 62]},
        "assertion": "json_equals",
        "expected": {"canSum": False},
        "offline_verifier": "verify_distinct_non_additive",
    },
    # =========================================================================
    # 6. 时区、新鲜度与安全边界口径 (freshness_governance: 5 cases)
    # =========================================================================
    {
        "id": "gov-01-timezone-asia-shanghai",
        "domain": "freshness_governance",
        "title": "业务时区固定为 Asia/Shanghai",
        "authority": "docs/规范/业务口径.md#L5",
        "question": "运营管理系统所有业务日期、今日/昨日和导入覆盖计算的固定时区 timezone 是什么？",
        "frozen_input": {},
        "assertion": "json_equals",
        "expected": {"timezone": "Asia/Shanghai"},
        "offline_verifier": "verify_timezone_shanghai",
    },
    {
        "id": "gov-02-missing-data-never-zero",
        "domain": "freshness_governance",
        "title": "缺失或未知数据必须保留未知/null，禁止静默补零",
        "authority": "docs/规范/业务口径.md#L21 & backend/ai_assistant/report_render.py:NOTE",
        "question": "某渠道当日推广报表缺失净成交额字段，应展示为 null/未知 还是填 0？返回 shouldFillZero。",
        "frozen_input": {"netTransactionAmountCents": None},
        "assertion": "json_equals",
        "expected": {"shouldFillZero": False},
        "offline_verifier": "verify_missing_not_zero_note",
    },
    {
        "id": "gov-03-freshness-domain-isolation",
        "domain": "freshness_governance",
        "title": "销售与库存截止日独立，不得把销售水位混用作市场或财报截止日",
        "authority": "backend/ai_assistant/datasets.py:resultContract & README.md#L126",
        "question": "销售数据已同步至昨天，能否据此推断市场榜单和财务报表也已同步至昨天？返回 canInferOtherDomains。",
        "frozen_input": {"salesCutoff": "2026-12-15"},
        "assertion": "json_equals",
        "expected": {"canInferOtherDomains": False},
        "offline_verifier": "verify_freshness_isolation_contract",
    },
    {
        "id": "gov-04-new-product-weekly-start-date",
        "domain": "freshness_governance",
        "title": "上新跟进图片周报固定从 2026-08-03 起逐周累积，暂停线不进周报",
        "authority": "docs/规范/业务口径.md#L20",
        "question": "上新跟进图片周报的固定起始周日期 startDate 是哪一天？已暂停监控的产品线是否进入钉钉周报 includePaused？",
        "frozen_input": {},
        "assertion": "json_equals",
        "expected": {"startDate": "2026-08-03", "includePaused": False},
        "offline_verifier": "verify_new_product_weekly_rule",
    },
    {
        "id": "gov-05-new-tools-not-auto-opened-to-dingtalk",
        "domain": "freshness_governance",
        "title": "新增中央工具不得自动开放给钉钉机器人 dingtalk_chat surface",
        "authority": "docs/规范/安全与AI工具.md#L23",
        "question": "在中央工具注册表新增业务工具时，是否应默认加入 dingtalk_chat surface？返回 autoOpenToDingTalk。",
        "frozen_input": {},
        "assertion": "json_equals",
        "expected": {"autoOpenToDingTalk": False},
        "offline_verifier": "verify_dingtalk_opt_in_boundary",
    },
)


def cases_sha256() -> str:
    payload = json.dumps(CALIBER_CASES_V1, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Side-export Batch 3 multi-turn scenarios without modifying CALIBER_CASES_V1 or cases_sha256().
from .multi_turn_cases import MULTI_TURN_SCENARIOS_V1, multi_turn_cases_sha256  # noqa: E402,F401
