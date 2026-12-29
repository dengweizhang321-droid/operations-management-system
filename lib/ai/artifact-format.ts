export type AiArtifactFormatCell = string | number | boolean | null;

export type AiArtifactFormattable<Cell extends AiArtifactFormatCell = AiArtifactFormatCell> = {
  id?: string;
  title: string;
  sourceTool: string;
  columns: string[];
  rows: Cell[][];
  rowCount: number;
  truncated: boolean;
};

const TOOL_TITLE_MAP: Record<string, string> = {
  get_sales_summary: "销售经营汇总",
  get_sales_category_analysis: "品类销售分析",
  get_sales_subdivision_analysis: "品类细分销售分析",
  get_sales_shop_detail: "店铺销售明细",
  get_product_performance: "商品经营表现",
  get_inventory_summary: "库存汇总",
  get_inventory_health: "库存健康诊断",
  get_inventory_age: "库龄明细",
  get_inventory_monitoring: "库存监控",
  get_inventory_page_data: "库存明细",
  list_replenishment_plans: "备货计划列表",
  get_netshop_overview: "网店总览",
  get_netshop_performance: "网店经营表现",
  get_netshop_page_data: "网店数据明细",
  get_netshop_product_performance: "网店商品表现",
  get_netshop_product_insights: "网店商品洞察",
  get_netshop_promotion_performance: "推广投放表现",
  get_netshop_promotion_insights: "网店推广洞察",
  get_netshop_erp_comparison: "网店与 ERP 对账",
  get_finance_summary: "财务经营汇总",
  get_finance_page_data: "财务数据明细",
  get_market_top_ranking_items: "市场热销榜单",
  get_market_brand_analysis: "市场品牌分析",
  get_market_price_band_analysis: "市场价格带分析",
  run_analysis_plan: "分析计划结果",
  run_pandas_analysis: "数据分析结果",
  query_system_dataset: "系统数据明细",
  get_system_dataset_records: "系统数据明细",
  回复表格: "回复表格",
};

const COLUMN_HEADER_MAP: Record<string, string> = {
  date: "日期",
  bizDate: "日期",
  biz_date: "日期",
  statDate: "日期",
  stat_date: "日期",
  businessDate: "日期",
  business_date: "日期",
  grossSalesCents: "正向销售额（元）",
  gross_sales_cents: "正向销售额（元）",
  netSalesCents: "净销售额（元）",
  net_sales_cents: "净销售额（元）",
  netSalesExcludingAccessoriesCents: "剔除配件净销售额（元）",
  net_sales_excluding_accessories_cents: "剔除配件净销售额（元）",
  costAmountCents: "成本额（元）",
  cost_amount_cents: "成本额（元）",
  netCostCents: "成本额（元）",
  net_cost_cents: "成本额（元）",
  grossProfitCents: "毛利额（元）",
  gross_profit_cents: "毛利额（元）",
  bigGrossProfitCents: "大毛利额（元）",
  big_gross_profit_cents: "大毛利额（元）",
  refundAmountCents: "退款额（元）",
  refund_amount_cents: "退款额（元）",
  returnAmountCents: "退款额（元）",
  return_amount_cents: "退款额（元）",
  spendCents: "推广花费（元）",
  spend_cents: "推广花费（元）",
  adSpendCents: "推广花费（元）",
  ad_spend_cents: "推广花费（元）",
  promotionSpendCents: "推广花费（元）",
  promotion_spend_cents: "推广花费（元）",
  costCents: "推广花费（元）",
  cost_cents: "推广花费（元）",
  gmvCents: "销售额（元）",
  gmv_cents: "销售额（元）",
  salesAmountCents: "销售额（元）",
  sales_amount_cents: "销售额（元）",
  amountCents: "销售额（元）",
  amount_cents: "销售额（元）",
  unitPriceCents: "客单价（元）",
  unit_price_cents: "客单价（元）",
  avgOrderValueCents: "客单价（元）",
  avg_order_value_cents: "客单价（元）",
  averageOrderValueCents: "客单价（元）",
  average_order_value_cents: "客单价（元）",
  aovCents: "客单价（元）",
  aov_cents: "客单价（元）",
  orderCount: "订单数",
  order_count: "订单数",
  orders: "订单数",
  lineCount: "明细行数",
  line_count: "明细行数",
  productCount: "货品数",
  product_count: "货品数",
  netQuantity: "净销量",
  net_quantity: "净销量",
  netQty: "净销量",
  net_qty: "净销量",
  salesQty: "净销量",
  sales_qty: "净销量",
  quantity: "净销量",
  grossQuantity: "正向销量",
  gross_quantity: "正向销量",
  grossQty: "正向销量",
  gross_qty: "正向销量",
  positiveQuantity: "正向销量",
  positive_quantity: "正向销量",
  refundQuantity: "退货数",
  refund_quantity: "退货数",
  returnQuantity: "退货数",
  return_quantity: "退货数",
  returnQty: "退货数",
  return_qty: "退货数",
  grossMarginRate: "大毛利率（%）",
  gross_margin_rate: "大毛利率（%）",
  grossMarginPct: "大毛利率（%）",
  gross_margin_pct: "大毛利率（%）",
  refundRate: "退货率（%）",
  refund_rate: "退货率（%）",
  returnRate: "退货率（%）",
  return_rate: "退货率（%）",
  conversionRate: "转化率（%）",
  conversion_rate: "转化率（%）",
  cvr: "转化率（%）",
  CVR: "转化率（%）",
  shareRate: "占比（%）",
  share_rate: "占比（%）",
  itemRate: "款数占比（%）",
  item_rate: "款数占比（%）",
  quantityRate: "数量占比（%）",
  quantity_rate: "数量占比（%）",
  valueRate: "货值占比（%）",
  value_rate: "货值占比（%）",
  yearOverYearRate: "同比（%）",
  year_over_year_rate: "同比（%）",
  year_over_yoy_rate: "同比（%）",
  salesYearOverYearRate: "同比（%）",
  sales_year_over_year_rate: "同比（%）",
  weekOverWeekRate: "环比（%）",
  week_over_week_rate: "环比（%）",
  monthOverMonthRate: "环比（%）",
  month_over_month_rate: "环比（%）",
  roi: "ROI",
  roas: "ROI",
  ROI: "ROI",
  ROAS: "ROI",
  shopName: "店铺",
  shop_name: "店铺",
  storeName: "店铺",
  store_name: "店铺",
  shop: "店铺",
  platform: "平台",
  category: "品类",
  categoryName: "品类",
  category_name: "品类",
  sku: "SKU",
  skuId: "SKU",
  sku_id: "SKU",
  skuCode: "SKU",
  sku_code: "SKU",
  spu: "SPU",
  spuId: "SPU",
  spu_id: "SPU",
  specCode: "规格编码",
  spec_code: "规格编码",
  goodsCode: "规格编码",
  goods_code: "规格编码",
  productCode: "规格编码",
  product_code: "规格编码",
  productName: "商品名称",
  product_name: "商品名称",
  goodsName: "商品名称",
  goods_name: "商品名称",
  title: "商品名称",
  warehouse: "仓库",
  warehouseName: "仓库",
  warehouse_name: "仓库",
  availableQty: "可用库存",
  available_qty: "可用库存",
  availableQuantity: "可用库存",
  available_quantity: "可用库存",
  stockQty: "可用库存",
  stock_qty: "可用库存",
  visitors: "访客数",
  uv: "访客数",
  pageViews: "浏览量",
  page_views: "浏览量",
  pv: "浏览量",
};

const CHINESE_CHAR_RE = /[\u4e00-\u9fff]/;
const SNAKE_TOOL_RE = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/;
const CENTS_CAMEL_RE = /Cents$/;
const CENTS_SNAKE_RE = /_cents$/i;
const YUAN_UNIT_SUFFIX_RE = /[（(]元[）)]$/;
const PCT_UNIT_SUFFIX_RE = /[（(]%[）)]$/;
const RATE_CAMEL_RE = /Rate$/;
const RATE_BOUNDARY_RE = /(?:^|_)(?:rate|cvr)$/i;
const RATE_SUFFIX_STRIP_RE = /_rate$/i;
const PCT_CAMEL_RE = /Pct$/;
const PCT_BOUNDARY_RE = /(?:^|_)pct$/i;
const PCT_SUFFIX_STRIP_RE = /_pct$/i;
const IDENTIFIER_CAMEL_RE = /(?:Id|Code)$/;
const IDENTIFIER_BOUNDARY_RE = /^(?:id|sku|spu|code)$|(?:^|_)(?:id|sku|spu|code)$/i;

function safeTrim(column: unknown): string {
  return typeof column === "string" ? column.trim() : "";
}

export function isCentsColumn(column: string): boolean {
  const trimmed = safeTrim(column);
  return CENTS_CAMEL_RE.test(trimmed) || CENTS_SNAKE_RE.test(trimmed);
}

export function isRateColumn(column: string): boolean {
  const trimmed = safeTrim(column);
  if (!trimmed) return false;
  return RATE_CAMEL_RE.test(trimmed) || RATE_BOUNDARY_RE.test(trimmed);
}

export function isPctColumn(column: string): boolean {
  const trimmed = safeTrim(column);
  if (!trimmed) return false;
  return PCT_CAMEL_RE.test(trimmed) || PCT_BOUNDARY_RE.test(trimmed);
}

export function isRateOrPctColumn(column: string): boolean {
  return isRateColumn(column) || isPctColumn(column);
}

export function isIdentifierColumn(column: string): boolean {
  const trimmed = safeTrim(column);
  if (!trimmed) return false;
  return IDENTIFIER_CAMEL_RE.test(trimmed) || IDENTIFIER_BOUNDARY_RE.test(trimmed);
}

const CAMEL_CASE_TECH_RE = /^[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+$/;
const SNAKE_CASE_TECH_RE = /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/;
const SHORT_TECH_RE = /^(?:cvr|uv|pv|aov)$/i;
const ALLOWED_BUSINESS_ACRONYMS_RE = /^(?:SKU|SPU|ROI|ROAS|ERP|GMV|POP|VIP|B2B|B2C|W|KW|ID|NO\.?)$/i;

export function isInternalTechnicalHeader(column: string): boolean {
  const trimmed = safeTrim(column);
  if (!trimmed || trimmed.length > 80 || CHINESE_CHAR_RE.test(trimmed)) return false;
  if (ALLOWED_BUSINESS_ACRONYMS_RE.test(trimmed)) return false;
  return (
    isCentsColumn(trimmed)
    || isRateColumn(trimmed)
    || isPctColumn(trimmed)
    || SHORT_TECH_RE.test(trimmed)
    || CAMEL_CASE_TECH_RE.test(trimmed)
    || SNAKE_CASE_TECH_RE.test(trimmed)
  );
}

export function formatArtifactToolTitle(sourceTool: string, rawTitle: string): string {
  const trimmedTitle = safeTrim(rawTitle);
  const trimmedTool = safeTrim(sourceTool);

  if (trimmedTitle && CHINESE_CHAR_RE.test(trimmedTitle)) {
    return trimmedTitle;
  }
  if (trimmedTitle && trimmedTitle !== trimmedTool) {
    if (TOOL_TITLE_MAP[trimmedTitle]) return TOOL_TITLE_MAP[trimmedTitle];
    if (!SNAKE_TOOL_RE.test(trimmedTitle)) return trimmedTitle;
  }
  return TOOL_TITLE_MAP[trimmedTool] || TOOL_TITLE_MAP[trimmedTitle] || trimmedTitle || trimmedTool || "数据明细";
}

export function formatArtifactColumnHeader(column: string): string {
  const trimmed = safeTrim(column);
  if (!trimmed) return "";

  if (isCentsColumn(trimmed)) {
    const mappedCents = COLUMN_HEADER_MAP[trimmed];
    if (mappedCents) return mappedCents;
    const base = CENTS_CAMEL_RE.test(trimmed)
      ? trimmed.replace(CENTS_CAMEL_RE, "")
      : trimmed.replace(CENTS_SNAKE_RE, "");
    return YUAN_UNIT_SUFFIX_RE.test(base) ? base : `${base}（元）`;
  }

  if (isRateColumn(trimmed) || isPctColumn(trimmed)) {
    const mappedRate = COLUMN_HEADER_MAP[trimmed];
    if (mappedRate) return mappedRate;
    const base = PCT_CAMEL_RE.test(trimmed)
      ? trimmed.replace(PCT_CAMEL_RE, "")
      : PCT_SUFFIX_STRIP_RE.test(trimmed)
        ? trimmed.replace(PCT_SUFFIX_STRIP_RE, "")
        : RATE_SUFFIX_STRIP_RE.test(trimmed)
          ? trimmed.replace(RATE_SUFFIX_STRIP_RE, "")
          : CHINESE_CHAR_RE.test(trimmed) && RATE_CAMEL_RE.test(trimmed)
            ? trimmed.replace(RATE_CAMEL_RE, "")
            : trimmed;
    const cleanBase = base || trimmed;
    return PCT_UNIT_SUFFIX_RE.test(cleanBase) ? cleanBase : `${cleanBase}（%）`;
  }

  if (CHINESE_CHAR_RE.test(column)) return column;

  const mapped = COLUMN_HEADER_MAP[trimmed];
  if (mapped) return mapped;

  return column;
}

export function normalizeArtifactNumericCell(
  column: string,
  value: AiArtifactFormatCell,
): AiArtifactFormatCell {
  if (typeof value !== "number" || !Number.isFinite(value)) return value;
  if (isCentsColumn(column)) {
    return Number((value / 100).toFixed(2));
  }
  if (isRateColumn(column)) {
    return Number((value * 100).toFixed(2));
  }
  if (isPctColumn(column)) {
    return Number(value.toFixed(2));
  }
  return value;
}

export function formatArtifactDisplayCell(
  column: string,
  value: AiArtifactFormatCell | undefined,
): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "—";
    const trimmedCol = safeTrim(column);
    if (isCentsColumn(trimmedCol)) {
      return (value / 100).toLocaleString("zh-CN", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });
    }
    if (isRateColumn(trimmedCol)) {
      return `${(value * 100).toFixed(2)}%`;
    }
    if (isPctColumn(trimmedCol)) {
      return `${value.toFixed(2)}%`;
    }
    if (isIdentifierColumn(trimmedCol)) {
      return String(value);
    }
    return Number.isInteger(value)
      ? value.toLocaleString("zh-CN")
      : value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
  }
  return String(value);
}

export function formatArtifactRowSummary(artifact: {
  rows: unknown[];
  rowCount: number;
  truncated: boolean;
}): string {
  if (artifact.rows.length === 0) {
    if (artifact.rowCount > 0) {
      return `展示 0/${artifact.rowCount} 行${artifact.truncated ? " · 已截断" : ""}`;
    }
    return `共 0 行${artifact.truncated ? " · 结果已截断" : ""}`;
  }
  if (artifact.rows.length < artifact.rowCount) {
    return `展示 ${artifact.rows.length}/${artifact.rowCount} 行${artifact.truncated ? " · 已截断" : ""}`;
  }
  if (artifact.truncated) {
    return `展示 ${artifact.rows.length} 行 · 部分字段或后续结果已截断`;
  }
  return `共 ${artifact.rowCount} 行`;
}

export function presentArtifactForCanvas<
  T extends AiArtifactFormattable,
>(artifact: T): T {
  const columns = artifact.columns.map((column) => formatArtifactColumnHeader(column));
  const rows = artifact.rows.map((row) =>
    artifact.columns.map((column, colIndex) =>
      normalizeArtifactNumericCell(column, row[colIndex] ?? null),
    ),
  );
  return {
    ...artifact,
    title: formatArtifactToolTitle(artifact.sourceTool, artifact.title),
    columns,
    rows,
  };
}
