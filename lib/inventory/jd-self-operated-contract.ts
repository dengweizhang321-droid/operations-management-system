import type { JdInventoryHealthFilter, JdInventoryHealthState } from "./jd-logistics-contract";

export const JD_SELF_OPERATED_PATH = "/api/inventory/jd-self-operated";
export const JD_SELF_OPERATED_REPORT_URL = "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-scpro-detail-temp.html";
export const jdSelfOperatedQuantityLabels = {
  onHandQuantity: "库存件数", spotQuantity: "现货库存", availableQuantity: "可用库存", lockedQuantity: "已锁定", reservedQuantity: "订单预占",
  unsellableQuantity: "不可售", transferInQuantity: "内配入", transferOutQuantity: "内配出", transferInTransitQuantity: "内配在途", purchaseInTransitQuantity: "采购未到货",
  outbound1dQuantity: "昨日出库", outbound7dQuantity: "近7日出库", outbound14dQuantity: "近14日出库", outbound28dQuantity: "近28日出库", outbound30dQuantity: "近30日出库", outboundMtdQuantity: "月至今出库",
  received1dQuantity: "昨日收货地件数", received7dQuantity: "近7日收货地件数", received14dQuantity: "近14日收货地件数", received28dQuantity: "近28日收货地件数", received30dQuantity: "近30日收货地件数", receivedMtdQuantity: "月至今收货地件数",
} as const;
export type JdSelfOperatedQuantity = keyof typeof jdSelfOperatedQuantityLabels;
export const jdSelfOperatedQuantityKeys = Object.keys(jdSelfOperatedQuantityLabels) as JdSelfOperatedQuantity[];
export const jdSelfOperatedSorts = { risk: "风险优先", sales7d: "近7日出库", sales30d: "近30日出库", available: "可用库存", suggested: "建议补货" } as const;
export type JdSelfOperatedSort = keyof typeof jdSelfOperatedSorts;
export type JdSelfOperatedView = "matrix" | "warehouse" | "product";
/** 分仓总表的指标块，前七块与业务库存通报表的名称和顺序一致。 */
export const jdSelfOperatedMatrixMetrics = {
  spotQuantity: "现有库存", availableQuantity: "可用库存", outbound30dQuantity: "30天销量", availableDays: "30天周转天数", outbound7dQuantity: "7天销量",
  purchaseInTransitQuantity: "在途库存", postReplenishmentQuantity: "补货后总库存", suggestedReplenishmentQuantity: "建议补货",
} as const;
export type JdSelfOperatedMatrixMetric = keyof typeof jdSelfOperatedMatrixMetrics;

type Quantities = Record<JdSelfOperatedQuantity, number | null>;
export type JdSelfOperatedMetrics = Quantities & {
  suggestedReplenishmentQuantity: number | null; postReplenishmentQuantity: number | null;
  turnoverDays: number | null; availableDays: number | null; previous7dQuantity: number | null; change7dRate: number | null;
  inventoryHealthState: JdInventoryHealthState; hasStockout: boolean; hasReplenishmentNeed: boolean;
};
export type JdSelfOperatedDetail = JdSelfOperatedMetrics & {
  warehouseName: string; regionName: string;
  inStockDays7: number | null; inStockDays30: number | null; sellableDaysHundredths: number | null; pvInStockRateBps: number | null;
};
export type JdSelfOperatedSummary = JdSelfOperatedMetrics & { partialMetrics: string[]; stockoutCount: number; replenishCount: number };
export type JdSelfOperatedItem = JdSelfOperatedSummary & {
  key: string; goodsCode?: string; goodsName?: string; shopName?: string; brand?: string; category?: string; networkType?: string; sellOutOnly?: boolean; listingStatus?: string; warehouseCount?: number; warehouses?: JdSelfOperatedDetail[];
  warehouseName?: string; regionName?: string; productCount?: number;
};
export type JdSelfOperatedNetwork = { networkType: string; warehouses: Array<JdSelfOperatedItem & { warehouseName: string }>; totals: JdSelfOperatedSummary };
export type JdSelfOperatedDepartment = { id: string; name: string; supplierCode: string; replenishmentCycleDays: number; revision: number };
export type JdSelfOperatedBatch = {
  batchId: string; departmentId: string; supplierName: string; businessDate: string; fileName: string; rowCount: number; status: "imported" | "duplicate"; realtime: boolean;
  collectedAt: string; createdAt: string; actor: string; productCount: number; warehouseCount: number; sourceRowCount: number; summaryRowCount: number; emptyRowCount: number;
  missingColumns: string[]; unmappedColumns: string[]; granularity: string; nationalMismatches: string[];
};
export type JdSelfOperatedMonitor = {
  departments: JdSelfOperatedDepartment[]; departmentId: string; hasData: boolean; view: JdSelfOperatedView; snapshot: JdSelfOperatedBatch | null;
  options: { shops: string[]; warehouses: string[]; categories: string[]; networkTypes: string[] }; healthCounts: Record<JdInventoryHealthFilter, number>;
  totals: JdSelfOperatedSummary; productCount: number; warehouseCount: number; networks: JdSelfOperatedNetwork[]; items: JdSelfOperatedItem[]; total: number; page: number; pageSize: number; notes: string[];
};
export type JdSelfOperatedTrend = { goodsCode: string; points: Array<{ date: string; availableQuantity: number | null; outbound1dQuantity: number | null }>; truncated?: boolean };

export type JdSelfOperatedPurchaseLine = {
  poId: string;
  skuId: string;
  skuName: string;
  vendorSkuId: string;
  model: string;
  orderStatus: string;
  dcName: string;
  storeName: string;
  channelName: string;
  purchaser: string;
  orderTime: string;
  inStoreTime: string;
  reserveTime: string;
  originalQty: number;
  purchaseQty: number;
  receivedQty: number;
  diffQty: number;
  unitPriceCents: number;
  purchaseAmountCents: number;
  receivedAmountCents: number;
  remark: string;
};

export type JdSelfOperatedPurchaseOrdersResponse = {
  departments: JdSelfOperatedDepartment[];
  departmentId: string;
  hasData: boolean;
  snapshot: {
    batchId: string;
    supplierName: string;
    rangeStart: string;
    rangeEnd: string;
    collectedAt: string;
    rowCount: number;
    poCount: number;
    fileName: string;
  } | null;
  options: { statuses: string[]; dcs: string[] };
  summary: {
    poCount: number;
    lineCount: number;
    totalPurchaseQty: number;
    totalReceivedQty: number;
    pendingQty: number;
    diffLineCount: number;
    totalPurchaseAmountCents: number;
    totalReceivedAmountCents: number;
  };
  items: JdSelfOperatedPurchaseLine[];
  total: number;
  page: number;
  pageSize: number;
  notes: string[];
};

export type JdSelfOperatedReconciliationDoc = {
  docId: string;
  docCode: string;
  rootType: string;
  subType: string;
  purchaseNumber: string;
  bizDate: string;
  enteredAt: string;
  canSettleDate: string;
  settlementId: string;
  settlementState: string;
  confirmStatus: string;
  verifyStatus: string;
  channelName: string;
  departmentName: string;
  ouName: string;
  responsiblePerson: string;
  amountCents: number;
};

export type JdSelfOperatedReconciliationResponse = {
  departments: JdSelfOperatedDepartment[];
  departmentId: string;
  hasData: boolean;
  snapshot: {
    batchId: string;
    supplierName: string;
    rangeStart: string;
    rangeEnd: string;
    collectedAt: string;
    rowCount: number;
    listAmountCents: number | null;
    fileName: string;
  } | null;
  options: {
    rootTypes: string[];
    settlementStates: string[];
    confirmStatuses: string[];
    verifyStatuses: string[];
  };
  summary: {
    docCount: number;
    netAmountCents: number;
    positiveAmountCents: number;
    negativeAmountCents: number;
    positiveCount: number;
    negativeCount: number;
    unsettledCount: number;
    unsettledAmountCents: number;
    unverifiedCount: number;
    byType: Array<{ rootType: string; count: number; netAmountCents: number }>;
  };
  items: JdSelfOperatedReconciliationDoc[];
  total: number;
  page: number;
  pageSize: number;
  notes: string[];
};
