"use client";
import { toggleSingleFilter, toggleFilterGroup } from "@/lib/ui/summary-filter";
import { inventoryWarehouseCategoryLabel } from "@/lib/inventory/warehouse-classification";
import {
  DEFAULT_REPLENISHMENT_DEPARTMENT,
  REPLENISHMENT_DEPARTMENTS,
  REPLENISHMENT_NAME_JOINER,
  REPLENISHMENT_PLAN_TYPE_PRESETS,
  mergeReplenishmentChoices,
  splitReplenishmentNames,
  type ReplenishmentFieldOptions,
} from "@/lib/inventory/replenishment-field-options";

import { useAiPageDetails } from "./ai-page-context-provider";

import { StableReadContent } from "./ui/stable-read-content";
import { HintBadge, HoverTip } from "./ui/hover-tip";
import Dialog from "./ui/dialog";
import { requestJson } from "@/lib/http/api-client";
import type { ReactNode } from "react";
import { Fragment, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ModuleViewKey } from "./shell/navigation-catalog";
import { InventoryKpiCard } from "./module-view-business-ui";
import { AgeDualAxisChart } from "./ui/charts/AgeDualAxisChart";
import ModuleLoadingState from "./shell/module-loading-state";
import { createReloadableLazy } from "./shell/reloadable-lazy";
import { createNavigationPreloader } from "./shell/navigation-preload";

const { Component: GuangdongInventoryView, controller: guangdongCode } = createReloadableLazy(
  "inventory-guangdong",
  () => import("./inventory-guangdong-view"),
);
const { Component: JdLogisticsCwarehouseView, controller: jdCwarehouseCode } = createReloadableLazy(
  "inventory-jd-cwarehouse",
  () => import("./jd-logistics-cwarehouse-view"),
);
const { Component: TmallWarehouseView, controller: tmallWarehouseCode } = createReloadableLazy(
  "inventory-tmall-warehouse",
  () => import("./tmall-warehouse-view"),
);
const prepareInventorySubtab = createNavigationPreloader({
  guangdong: guangdongCode.preload,
  inbound: jdCwarehouseCode.preload,
  tmall_warehouse: tmallWarehouseCode.preload,
});
import { canonicalizeJdLogisticsLocation, readJdLogisticsLocation } from "@/lib/inventory/jd-logistics-contract";
import InventoryFilterBar, {
  effectiveAgeBuckets,
  readInventorySharedFilters,
  writeInventorySharedFilters,
  type InventorySharedFilters,
  type InventorySharedFilterOptions,
} from "./inventory-filter-bar";
import {
  getInventoryCleanupStrategy,
  InventoryAgeSummaryPanel,
  InventoryInboundActionPanel,
  InventoryPlanWorkflowPanel,
  InventoryStalePlaybookPanel,
} from "./inventory-workbench-panels";
import {
  type CurrentUser,
  type InventoryHealthStatus,
  type InventoryAgeStatus,
  type ReplenishmentPlanItem,
  type InventoryOverviewResponse,
  type UnseenArrivalNotice,
  type InventoryAgeAnalysisResponse,
  type InventoryAgeItem,
  type InventoryInboundMonitorResponse,
  type InventoryImportResponse,
  type InventoryChunkUploadResponse,
  MAX_INVENTORY_FILE_SIZE,
  DIRECT_INVENTORY_FILE_SIZE,
  INVENTORY_UPLOAD_CHUNK_SIZE,
  formatCurrencyFromCents,
  formatCount,
  formatRate,
  formatFileSize,
  shanghaiIsoToday,
  useDebouncedValue,
  effectivePageForScope,
  Dot,
  SectionHeader,
} from "./module-view-shared";
import { cancelReplenishmentPlans, confirmAndSyncDraftPlans, retainFailedPlanSelections } from "../lib/inventory/replenishment-batch";
import { readReplenishmentNameMemory, recallReplenishmentNames, rememberReplenishmentNames, type RecalledReplenishmentNames } from "@/lib/inventory/replenishment-name-memory";

import InventoryRegionNotice from "./inventory-region-notice";
import {
  PLAN_ARRIVAL_CSV_HEADERS,
  PlanArrivalCell,
  PlanArrivalDialog,
  PlanArrivalHead,
  planArrivalCsvCells,
  usePlanArrivals,
} from "./inventory-plan-arrivals";
import { readInventoryRegions, mergeInventoryRegion, type InventoryRegionState, type InventoryReadSection } from "@/lib/inventory/read-regions";
import { SectionOutline } from "./ui/section-outline";
import { DashboardGridSkeleton, SectionKpiSkeleton, SectionTableSkeleton } from "./ui/skeleton";

type InventoryTab = ModuleViewKey<"inventory">;

type InventoryWorkItemDraft = {
  kind: "procurement" | "stale_cleanup";
  label: string;
  planId?: string;
  inventoryKey?: string;
  owner: string;
  dueDate: string;
  expectedArrivalDate: string;
  planType: "daily" | "new_product";
  cleanupStrategy: "promotion" | "transfer" | "return" | "review";
  expectedConsumptionDays: number;
  notes: string;
};

type InventoryMappingItem = InventoryOverviewResponse["mapping"]["samples"][number];
type InventoryPlanWarehouseOption = InventoryMappingItem["warehouseOptions"][number];

type ReplenishmentPlanDraft = {
  productCode: string;
  productName: string;
  brand: string;
  category: string;
  supplier: string;
  warehouseOptions: InventoryPlanWarehouseOption[];
  warehouse: string;
  key: string;
  currentStockQuantity: number;
  sales30dQuantity: number | null;
  suggestedQuantity: number | null;
  unseenArrival?: UnseenArrivalNotice | null;
  plannedQuantity: number;
  expectedConsumptionDays: number | null;
  buyer: string;
  orderDate: string;
  planType: string;
  operatorName: string;
  department: string;
  expectedArrivalDate: string;
  status: "draft" | "confirmed";
  requiresInspection: boolean;
  notes: string;
};

type DingTalkSyncOutcome = "created" | "updated" | "already_synced";
type DingTalkGroupPreview = {
  ok: true;
  status: "preview" | "delivered" | "already_delivered";
  planIds: string[];
  planCount: number;
  targetGroupName: string;
  robotName: string;
  message: string;
  buyerNames: string[];
  previewToken: string;
};

type ReplenishmentImportResponse = {
  ok: boolean;
  status?: "imported" | "rejected";
  importedCount?: number;
  confirmedCount?: number;
  draftCount?: number;
  confirmedPlanIds?: string[];
  inventoryAsOf?: string | null;
  message?: string;
};

async function requestPlanDingTalkSync(planId: string) {
  const response = await fetch("/api/inventory/replenishment/dingtalk", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ id: planId }),
  });
  const payload = await response.json().catch(() => null) as {
    ok?: boolean;
    outcome?: DingTalkSyncOutcome;
    message?: string;
    error?: string;
  } | null;
  if (!response.ok || !payload?.ok) {
    throw new Error(payload?.message || payload?.error || "提交钉钉多维表失败");
  }
  return payload.outcome ?? "created";
}

type DraftPlanInlineEdit = {
  plannedQuantity?: number;
  expectedConsumptionDays?: number | null;
  planType?: string;
  department?: string;
  buyer?: string;
  operatorName?: string;
};

type ResolvedDraftPlanFields = {
  plannedQuantity: number;
  expectedConsumptionDays: number | null;
  planType: string;
  department: string;
  buyer: string;
  operatorName: string;
};

function resolveDraftPlanFields(plan: ReplenishmentPlanItem, edit?: DraftPlanInlineEdit): ResolvedDraftPlanFields {
  return {
    plannedQuantity: edit?.plannedQuantity ?? plan.plannedQuantity,
    expectedConsumptionDays: edit && "expectedConsumptionDays" in edit ? (edit.expectedConsumptionDays ?? null) : plan.coverageDays,
    planType: edit?.planType ?? plan.planType,
    department: edit?.department ?? plan.department,
    buyer: edit?.buyer ?? plan.buyer,
    operatorName: edit?.operatorName ?? plan.operatorName,
  };
}

function isDraftPlanDirty(plan: ReplenishmentPlanItem, edit?: DraftPlanInlineEdit) {
  if (!edit) return false;
  const resolved = resolveDraftPlanFields(plan, edit);
  return resolved.plannedQuantity !== plan.plannedQuantity
    || resolved.expectedConsumptionDays !== plan.coverageDays
    || resolved.planType !== plan.planType
    || resolved.department !== plan.department
    || resolved.buyer !== plan.buyer
    || resolved.operatorName !== plan.operatorName;
}

async function requestPlanStatusUpdate(
  planId: string,
  status: ReplenishmentPlanItem["status"],
  draftFields?: DraftPlanInlineEdit,
) {
  const body: Record<string, unknown> = { id: planId, status };
  if (draftFields) {
    if (draftFields.plannedQuantity !== undefined) body.plannedQuantity = draftFields.plannedQuantity;
    if ("expectedConsumptionDays" in draftFields) body.expectedConsumptionDays = draftFields.expectedConsumptionDays ?? null;
    if (draftFields.planType !== undefined) body.planType = draftFields.planType;
    if (draftFields.department !== undefined) body.department = draftFields.department;
    if (draftFields.buyer !== undefined) body.buyer = draftFields.buyer;
    if (draftFields.operatorName !== undefined) body.operatorName = draftFields.operatorName;
  }
  const response = await fetch("/api/inventory/replenishment", {
    method: "PATCH",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload = await response.json().catch(() => null) as {
    ok?: boolean;
    item?: ReplenishmentPlanItem;
    message?: string;
  } | null;
  if (!response.ok || !payload?.ok || !payload.item?.id) {
    throw new Error(payload?.message || "更新备货计划失败");
  }
  return payload.item;
}

async function requestDingTalkGroupMessage(
  action: "preview" | "send",
  planIds: string[],
  previewToken?: string,
) {
  const response = await fetch("/api/inventory/replenishment/dingtalk/group", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ action, planIds, ...(previewToken ? { previewToken } : {}) }),
  });
  const payload = await response.json().catch(() => null) as (Partial<DingTalkGroupPreview> & {
    message?: string;
    error?: string;
  }) | null;
  if (!response.ok || !payload?.ok || !payload.previewToken || !payload.targetGroupName
    || !payload.robotName || !Array.isArray(payload.planIds) || !Array.isArray(payload.buyerNames)) {
    throw new Error(payload?.message || payload?.error || "备货群消息处理失败");
  }
  return payload as DingTalkGroupPreview;
}

function addCalendarDays(value: string, days: number) {
  const date = new Date(`${value}T00:00:00Z`);
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}

function csvCell(value: string | number | null) {
  let text = value === null ? "" : String(value);
  if (/^[=+\-@]/.test(text)) text = `'${text}`;
  return `"${text.replace(/"/g, '""')}"`;
}

function downloadInventoryCsv(fileName: string, rows: Array<Array<string | number | null>>) {
  const content = `\ufeff${rows.map((row) => row.map(csvCell).join(",")).join("\r\n")}`;
  const url = URL.createObjectURL(new Blob([content], { type: "text/csv;charset=utf-8" }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = fileName;
  anchor.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
}

const planStatusLabel: Record<ReplenishmentPlanItem["status"], string> = {
    draft: "草稿",
    confirmed: "已确认",
    completed: "已完成",
    cancelled: "已取消",
  };

const inventoryStatusMeta: Record<InventoryHealthStatus, { label: string; tone: string }> = {
  no_stock: { label: "无库存可用", tone: "danger" },
  urgent: { label: "紧急补货", tone: "danger" },
  warning: { label: "补货预警", tone: "warning" },
  stale: { label: "积压风险", tone: "danger" },
  slow: { label: "低周转", tone: "purple" },
  healthy: { label: "库存健康", tone: "success" },
};

const inventoryAgeStatusMeta: Record<InventoryAgeStatus, { label: string; tone: string }> = {
  healthy: { label: "库龄健康", tone: "success" },
  missing_age: { label: "待补库龄", tone: "gray" },
  aged: { label: "高库龄", tone: "warning" },
  slow: { label: "低动销", tone: "purple" },
  stagnant: { label: "滞销清理", tone: "danger" },
  no_stock: { label: "无可用库存", tone: "gray" },
};

type InventoryAgeDistributionBucket = InventoryAgeAnalysisResponse["fineDistribution"][number];

function niceChartMaximum(value: number) {
  if (!Number.isFinite(value) || value <= 0) return 1;
  const roughStep = value / 4;
  const magnitude = 10 ** Math.floor(Math.log10(roughStep));
  const normalizedStep = roughStep / magnitude;
  const niceStep = normalizedStep <= 1 ? 1 : normalizedStep <= 2 ? 2 : normalizedStep <= 2.5 ? 2.5 : normalizedStep <= 5 ? 5 : 10;
  const step = niceStep * magnitude;
  return Math.ceil(value / step) * step;
}

function chartNumber(value: number) {
  return Math.round(value).toLocaleString("zh-CN");
}

function chartAmount(value: number) {
  return value.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

function warehouseTurnoverLabel(metric: { inventoryQuantity: number; salesQuantity: number | null; turnoverDays: number | null }) {
  if (metric.turnoverDays !== null) return `${metric.turnoverDays.toFixed(1)}天`;
  if (metric.salesQuantity === 0 && metric.inventoryQuantity > 0) return "∞";
  return "—";
}

function planDraftFromCandidate(candidate: {
  productCode: string;
  productName: string;
  brand: string;
  category: string;
  supplier: string;
  warehouseOptions: InventoryPlanWarehouseOption[];
  totalSalesQuantity: number | null;
}, preferredKey?: string, names?: RecalledReplenishmentNames): ReplenishmentPlanDraft {
  const option = candidate.warehouseOptions.find((item) => item.key === preferredKey)
    ?? candidate.warehouseOptions.find((item) => !item.inDraftPlan)
    ?? candidate.warehouseOptions[0];
  const sales = candidate.totalSalesQuantity;
  const consumptionDays = sales !== null && sales > 0 && option
    ? Math.min(3650, Math.round((Math.max(0, option.availableQuantity) / (sales / 30)) * 10) / 10)
    : null;
  return {
    productCode: candidate.productCode,
    productName: candidate.productName,
    brand: candidate.brand,
    category: candidate.category,
    supplier: candidate.supplier,
    warehouseOptions: candidate.warehouseOptions,
    warehouse: option?.warehouse ?? "",
    key: option?.key ?? "",
    currentStockQuantity: option?.availableQuantity ?? 0,
    sales30dQuantity: sales,
    suggestedQuantity: option?.suggestedQuantity ?? null,
    unseenArrival: option?.unseenArrival ?? null,
    plannedQuantity: Math.max(0, option?.suggestedQuantity ?? 0),
    expectedConsumptionDays: consumptionDays,
    buyer: names?.buyer ?? "",
    orderDate: shanghaiIsoToday(),
    planType: "常规",
    operatorName: names?.operatorName ?? "",
    department: DEFAULT_REPLENISHMENT_DEPARTMENT,
    expectedArrivalDate: "",
    status: "draft",
    requiresInspection: false,
    notes: "",
  };
}

const PLAN_OTHER_VALUE = "__other__";
const PLAN_MAX_OPERATORS = 10;

function PlanChoiceSelect({ label, value, options, maxLength, placeholder, onChange, blankLabel, title }: {
  label: string;
  value: string;
  options: readonly string[];
  maxLength: number;
  placeholder: string;
  onChange: (value: string) => void;
  blankLabel?: string;
  title?: string;
}) {
  const [otherMode, setOtherMode] = useState(false);
  const inList = value === "" || options.includes(value);
  const showOther = otherMode || !inList;
  return <label title={title}><span>{label}</span>
    <select value={showOther ? PLAN_OTHER_VALUE : value} onChange={(event) => {
      if (event.target.value === PLAN_OTHER_VALUE) { setOtherMode(true); return; }
      setOtherMode(false);
      onChange(event.target.value);
    }}>
      {blankLabel !== undefined && <option value="">{blankLabel}</option>}
      {options.map((option) => <option key={option} value={option}>{option}</option>)}
      <option value={PLAN_OTHER_VALUE}>其他（手动填写）</option>
    </select>
    {showOther && <input maxLength={maxLength} value={value} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} aria-label={`${label}手动填写`} />}
  </label>;
}

function InlinePlanChoiceInput({ value, options, maxLength, placeholder, blankLabel, ariaLabel, disabled, onChange }: {
  value: string;
  options: readonly string[];
  maxLength: number;
  placeholder: string;
  blankLabel?: string;
  ariaLabel: string;
  disabled?: boolean;
  onChange: (value: string) => void;
}) {
  const [otherMode, setOtherMode] = useState(false);
  const inList = value === "" || options.includes(value);
  const showOther = otherMode || !inList;
  return <>
    <select className="plan-inline-select" aria-label={ariaLabel} disabled={disabled} value={showOther ? PLAN_OTHER_VALUE : value} onChange={(event) => {
      if (event.target.value === PLAN_OTHER_VALUE) { setOtherMode(true); return; }
      setOtherMode(false);
      onChange(event.target.value);
    }}>
      {blankLabel !== undefined && <option value="">{blankLabel}</option>}
      {options.map((option) => <option key={option} value={option}>{option}</option>)}
      <option value={PLAN_OTHER_VALUE}>其他（手动输入）</option>
    </select>
    {showOther && <input className="plan-inline-input" type="text" maxLength={maxLength} disabled={disabled} value={value} onChange={(event) => onChange(event.target.value)} placeholder={placeholder} aria-label={`${ariaLabel}手动输入`} />}
  </>;
}

function PlanOperatorPicker({ value, options, onChange }: { value: string; options: readonly string[]; onChange: (value: string) => void }) {
  const [extra, setExtra] = useState("");
  const [otherOpen, setOtherOpen] = useState(false);
  const selected = splitReplenishmentNames(value);
  const choices = mergeReplenishmentChoices(options, selected);
  const commit = (names: string[]) => onChange(names.join(REPLENISHMENT_NAME_JOINER));
  const full = selected.length >= PLAN_MAX_OPERATORS;
  const toggle = (name: string) => {
    if (selected.includes(name)) commit(selected.filter((item) => item !== name));
    else if (!full) commit([...selected, name]);
  };
  const addExtra = () => {
    const names = splitReplenishmentNames(extra);
    if (names.length) commit([...new Set([...selected, ...names])].slice(0, PLAN_MAX_OPERATORS));
    setExtra("");
  };
  return <div className="plan-operator-field"><span>对应运营<small>（可多选，最多{PLAN_MAX_OPERATORS}人）</small></span>
    <div className="plan-operator-chips" role="group" aria-label="对应运营">
      {choices.map((name) => <button key={name} type="button" className={selected.includes(name) ? "selected" : ""} aria-pressed={selected.includes(name)} disabled={full && !selected.includes(name)} onClick={() => toggle(name)}>{selected.includes(name) ? "✓ " : ""}{name}</button>)}
      <button type="button" className={otherOpen ? "selected" : ""} onClick={() => setOtherOpen((open) => !open)}>其他（手动填写）</button>
      {full && <em>最多{PLAN_MAX_OPERATORS}人</em>}
      {choices.length === 0 && !otherOpen && <em>暂无历史运营，可手动填写</em>}
    </div>
    {otherOpen && <div className="plan-operator-extra"><input maxLength={50} value={extra} onChange={(event) => setExtra(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); addExtra(); } }} placeholder="输入姓名后添加" disabled={full} aria-label="手动添加运营" /><button type="button" className="row-action" disabled={full || !extra.trim()} onClick={addExtra}>添加</button></div>}
  </div>;
}

function InventoryThirtyDayTable({
  samples,
  loading,
  canManageInventory,
  planActionId,
  onCreatePlan,
}: {
  samples: InventoryMappingItem[];
  loading: boolean;
  canManageInventory: boolean;
  planActionId: string;
  onCreatePlan: (productCode: string) => void;
}) {
  return <div className="data-table-wrap data-refresh-region" aria-busy={loading}><table className="data-table inventory-mapping-table"><thead><tr>
    <th>货品编号</th><th>货品名称</th><th>品牌</th><th>分类</th><th>供应商</th>
    <th>京东仓库</th><th>京东仓销量</th><th>京东仓周转</th><th>京东仓在途</th>
    <th>供应商库存</th><th>供应商销量</th><th>供应商周转</th><th>供应商在途</th>
    <th>售后仓库存</th><th>售后仓销量</th>
    <th>广东仓库存</th><th>广东仓销量</th><th>广东仓周转</th><th>广东仓在途</th>
    <th>样品仓库存</th><th>样品仓销量</th><th>样品仓在途</th>
    <th>菜鸟仓库存</th><th>菜鸟仓销量</th><th>菜鸟仓周转</th><th>菜鸟仓在途</th>
    <th>海外仓库存</th><th>海外仓销量</th>
    <th>虚拟仓库存</th><th>虚拟仓销量</th>
    <th>异常仓库存</th><th>异常仓销量</th>
    <th>自营库存</th><th>自营销量</th><th>自营周转</th><th>自营在途</th>
    <th>总库存</th><th>总库存金额</th><th>总在途</th><th>总销量</th><th>总周转天数</th><th>建议补货</th><th>预警</th><th>创建备货计划</th>
  </tr></thead><tbody>{samples.map((gap) => {
    const alert = inventoryStatusMeta[gap.alertStatus];
    const metric = gap.warehouses;
    const quantity = (value: number | null) => value === null ? "—" : formatCount(value);
    return <tr key={gap.key}>
      <td><strong>{gap.productCode}</strong></td><td className="inventory-mapping-name" title={gap.productName}>{gap.productName}</td><td>{gap.brand || "—"}</td><td>{gap.category || "—"}</td><td>{gap.supplier || "未映射供应商"}</td>
      <td>{formatCount(metric.jd.inventoryQuantity)}</td><td>{quantity(metric.jd.salesQuantity)}</td><td>{warehouseTurnoverLabel(metric.jd)}</td><td>{formatCount(metric.jd.inTransitQuantity)}</td>
      <td>{formatCount(metric.dropship.inventoryQuantity)}</td><td>{quantity(metric.dropship.salesQuantity)}</td><td>{warehouseTurnoverLabel(metric.dropship)}</td><td>{formatCount(metric.dropship.inTransitQuantity)}</td>
      <td>{formatCount(metric.afterSales.inventoryQuantity)}</td><td>{quantity(metric.afterSales.salesQuantity)}</td>
      <td>{formatCount(metric.guangdong.inventoryQuantity)}</td><td>{quantity(metric.guangdong.salesQuantity)}</td><td>{warehouseTurnoverLabel(metric.guangdong)}</td><td>{formatCount(metric.guangdong.inTransitQuantity)}</td>
      <td>{formatCount(metric.sample.inventoryQuantity)}</td><td>{quantity(metric.sample.salesQuantity)}</td><td>{formatCount(metric.sample.inTransitQuantity)}</td>
      <td>{formatCount(metric.cainiao.inventoryQuantity)}</td><td>{quantity(metric.cainiao.salesQuantity)}</td><td>{warehouseTurnoverLabel(metric.cainiao)}</td><td>{formatCount(metric.cainiao.inTransitQuantity)}</td>
      <td>{formatCount(metric.overseas.inventoryQuantity)}</td><td>{quantity(metric.overseas.salesQuantity)}</td>
      <td>{formatCount(metric.virtual.inventoryQuantity)}</td><td>{quantity(metric.virtual.salesQuantity)}</td>
      <td>{formatCount(metric.exception.inventoryQuantity)}</td><td>{quantity(metric.exception.salesQuantity)}</td>
      <td>{formatCount(metric.selfOperated.inventoryQuantity)}</td><td>{quantity(metric.selfOperated.salesQuantity)}</td><td>{warehouseTurnoverLabel(metric.selfOperated)}</td><td>{formatCount(metric.selfOperated.inTransitQuantity)}</td>
      <td><strong>{formatCount(gap.totalInventoryQuantity)}</strong></td><td>{formatCurrencyFromCents(gap.totalStockValueCents)}</td><td>{formatCount(gap.totalInTransitQuantity)}</td><td>{quantity(gap.totalSalesQuantity)}</td><td>{warehouseTurnoverLabel({ inventoryQuantity: gap.totalInventoryQuantity, salesQuantity: gap.totalSalesQuantity, turnoverDays: gap.totalTurnoverDays })}</td><td className={(gap.suggestedQuantity ?? 0) > 0 ? "orange-text" : ""} title={(gap.suggestedQuantity ?? 0) > 0 && gap.unseenArrival ? gap.unseenArrival.fullNote : undefined}><strong>{quantity(gap.suggestedQuantity)}</strong>{(gap.suggestedQuantity ?? 0) > 0 && gap.unseenArrival && <small className="cell-note stock-wait">{gap.unseenArrival.shortNote}</small>}{(gap.manualReviewCount ?? 0) > 0 && <small className="cell-note" title="有货天数和销量太少，系统不给补货数量">{gap.manualReviewCount} 个仓需人工判断</small>}</td><td><span className={`status status-${alert.tone}`} title={`${gap.alertReason}；${gap.unmatchedWarehouseCount} 个仓库未匹配销量`}><Dot tone={alert.tone === "danger" ? "red" : alert.tone === "warning" ? "orange" : alert.tone === "success" ? "green" : alert.tone} />{gap.alertLabel}</span></td><td>{canManageInventory ? <button type="button" className="row-action primary-row-action" disabled={gap.warehouseOptions.every((option) => option.inDraftPlan) || planActionId === gap.key} onClick={() => onCreatePlan(gap.productCode)}>{gap.warehouseOptions.every((option) => option.inDraftPlan) ? "已在草稿" : "创建备货计划"}</button> : <span className="soft-text">只读</span>}</td>
    </tr>;
  })}{samples.length === 0 && <tr><td colSpan={44}><div className="table-state">当前筛选范围没有近30天销量或库存记录。</div></td></tr>}</tbody></table></div>;
}

function inventoryThirtyDayCsvRows(samples: InventoryMappingItem[]): Array<Array<string | number | null>> {
  const rows: Array<Array<string | number | null>> = [[
    "货品编号", "货品名称", "品牌", "分类", "供应商",
    "京东仓库", "京东仓销量", "京东仓周转", "京东仓在途",
    "供应商库存", "供应商销量", "供应商周转", "供应商在途",
    "售后仓库存", "售后仓销量",
    "广东仓库存", "广东仓销量", "广东仓周转", "广东仓在途",
    "样品仓库存", "样品仓销量", "样品仓在途",
    "菜鸟仓库存", "菜鸟仓销量", "菜鸟仓周转", "菜鸟仓在途",
    "海外仓库存", "海外仓销量",
    "虚拟仓库存", "虚拟仓销量",
    "异常仓库存", "异常仓销量",
    "自营库存", "自营销量", "自营周转", "自营在途",
    "总库存", "总库存金额（元）", "总在途", "总销量", "总周转天数", "建议补货", "预警", "预警说明",
  ]];
  for (const item of samples) {
    const metric = item.warehouses;
    rows.push([
      item.productCode, item.productName, item.brand, item.category, item.supplier,
      metric.jd.inventoryQuantity, metric.jd.salesQuantity, metric.jd.turnoverDays, metric.jd.inTransitQuantity,
      metric.dropship.inventoryQuantity, metric.dropship.salesQuantity, metric.dropship.turnoverDays, metric.dropship.inTransitQuantity,
      metric.afterSales.inventoryQuantity, metric.afterSales.salesQuantity,
      metric.guangdong.inventoryQuantity, metric.guangdong.salesQuantity, metric.guangdong.turnoverDays, metric.guangdong.inTransitQuantity,
      metric.sample.inventoryQuantity, metric.sample.salesQuantity, metric.sample.inTransitQuantity,
      metric.cainiao.inventoryQuantity, metric.cainiao.salesQuantity, metric.cainiao.turnoverDays, metric.cainiao.inTransitQuantity,
      metric.overseas.inventoryQuantity, metric.overseas.salesQuantity,
      metric.virtual.inventoryQuantity, metric.virtual.salesQuantity,
      metric.exception.inventoryQuantity, metric.exception.salesQuantity,
      metric.selfOperated.inventoryQuantity, metric.selfOperated.salesQuantity, metric.selfOperated.turnoverDays, metric.selfOperated.inTransitQuantity,
      item.totalInventoryQuantity, (item.totalStockValueCents / 100).toFixed(2), item.totalInTransitQuantity, item.totalSalesQuantity,
      item.totalTurnoverDays, item.suggestedQuantity, item.alertLabel, item.alertReason,
    ]);
  }
  return rows;
}

function InventoryAgeDistributionChart({ buckets, stockValueComplete }: { buckets: InventoryAgeDistributionBucket[]; stockValueComplete: boolean }) {
  return (
    <AgeDualAxisChart
      buckets={buckets}
      stockValueComplete={stockValueComplete}
      niceMaximum={niceChartMaximum}
      formatNumber={chartNumber}
      formatAmount={chartAmount}
      formatCurrencyFromCents={formatCurrencyFromCents}
    />
  );
}

const inboundRiskMeta: Record<InventoryInboundMonitorResponse["items"][number]["risk"], { label: string; tone: string; dot: string }> = {
  stale: { label: "滞销/长库龄", tone: "danger", dot: "red" },
  normal: { label: "正常", tone: "success", dot: "green" },
  unknown: { label: "数据不足", tone: "gray", dot: "gray" },
  no_stock: { label: "无可用库存", tone: "gray", dot: "gray" },
};

export default function InventoryView({ customStartDate, customEndDate, currentUser, moduleView, onModuleViewChange, onAskAi }: { customStartDate: string; customEndDate: string; currentUser: CurrentUser | null; moduleView: InventoryTab; onModuleViewChange: (view: InventoryTab) => void; onAskAi: (prompt: string) => void }) {
  const syncInputRef = useRef<HTMLInputElement>(null);
  const planImportInputRef = useRef<HTMLInputElement>(null);
  const activeTab = moduleView;
  const [jdLocation, setJdLocation] = useState(() => readJdLogisticsLocation(typeof window === "undefined" ? "/?module=inventory&view=inbound" : window.location.href));
  useEffect(() => {
    const restore = () => {
      const canonical = canonicalizeJdLogisticsLocation(window.location.href);
      const location = readJdLogisticsLocation(canonical);
      if (activeTab === "inbound" && location.workspace === "import") { window.location.replace(canonical); return; }
      if (canonical !== `${window.location.pathname}${window.location.search}${window.location.hash}`) window.history.replaceState(window.history.state, "", canonical);
      setJdLocation(location);
    };
    restore(); window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, [activeTab]);
  const usesInventoryOverview = activeTab === "overview" || activeTab === "plan";
  const usesInventoryAgeAnalysis = activeTab === "age" || activeTab === "stale";
  // The legacy ERP renderer is retained, but the merged JD workspace owns this entry.
  const usesInboundMonitor = false;
  const activeInventoryTabRef = useRef(activeTab);
  const [overviewState, setOverviewState] = useState<InventoryRegionState<InventoryOverviewResponse> | null>(null);
  const [ageState, setAgeState] = useState<InventoryRegionState<InventoryAgeAnalysisResponse> | null>(null);
  const [regionErrors, setRegionErrors] = useState<Record<string, Partial<Record<InventoryReadSection, string>>>>({});
  const [ageLoading, setAgeLoading] = useState(false);
  const [ageError, setAgeError] = useState("");
  const [ageRetryKey, setAgeRetryKey] = useState(0);
  const [inboundState, setInboundState] = useState<InventoryRegionState<InventoryInboundMonitorResponse> | null>(null);
  const [inboundLoading, setInboundLoading] = useState(false);
  const [inboundError, setInboundError] = useState("");
  const [inboundRetryKey, setInboundRetryKey] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [retryKey, setRetryKey] = useState(0);
  const [syncing, setSyncing] = useState(false);
  const [syncProgress, setSyncProgress] = useState(0);
  const [syncStage, setSyncStage] = useState("");
  const [snapshotDate, setSnapshotDate] = useState(shanghaiIsoToday);
  const [syncFeedback, setSyncFeedback] = useState<{ tone: "success" | "warning" | "error"; title: string; message: string } | null>(null);
  const [filters, setFilters] = useState<InventorySharedFilters>(readInventorySharedFilters);
  const [planActionId, setPlanActionId] = useState("");
  const [planEdits, setPlanEdits] = useState<Record<string, DraftPlanInlineEdit>>({});
  const [linkedPlanState, setLinkedPlanState] = useState<{ principalKey: string; item: ReplenishmentPlanItem } | null>(null);
  const [linkedPlanBusy, setLinkedPlanBusy] = useState(false);
  const [linkedPlanError, setLinkedPlanError] = useState("");
  const linkedPlanGeneration = useRef(0);
  const [planDraft, setPlanDraft] = useState<ReplenishmentPlanDraft | null>(null);
  const [planDraftScope, setPlanDraftScope] = useState("");
  const [planSaving, setPlanSaving] = useState(false);
  const [guangdongPlanSource, setGuangdongPlanSource] = useState<InventoryOverviewResponse | null>(null);
  const [guangdongRefresh, setGuangdongRefresh] = useState(0);
  const guangdongPlanController = useRef<AbortController | null>(null);
  const [selectedPlanIds, setSelectedPlanIds] = useState<Set<string>>(() => new Set());
  const [groupPreview, setGroupPreview] = useState<DingTalkGroupPreview | null>(null);
  const planDragRef = useRef<{ value: boolean } | null>(null);
  const planLastClickedRef = useRef<string | null>(null);
  const [fieldOptionsState, setFieldOptionsState] = useState<{ principalKey: string; value: ReplenishmentFieldOptions | null } | null>(null);
  const [groupMessageLoading, setGroupMessageLoading] = useState(false);
  const [planImporting, setPlanImporting] = useState(false);
  const [batchDingTalkLoading, setBatchDingTalkLoading] = useState(false);
  const [batchDraftConfirmLoading, setBatchDraftConfirmLoading] = useState(false);
  const [batchDeleteLoading, setBatchDeleteLoading] = useState(false);
  const [overviewPage, setOverviewPage] = useState(1);
  const [agePage, setAgePage] = useState(1);
  const [planPage, setPlanPage] = useState(1);
  const [inboundPage, setInboundPage] = useState(1);
  const [workItemDraft, setWorkItemDraft] = useState<InventoryWorkItemDraft | null>(null);
  const [workItemSaving, setWorkItemSaving] = useState(false);
  const overviewRegionRef = useRef(overviewState);
  useEffect(() => { overviewRegionRef.current = overviewState; }, [overviewState]);
  const overviewGenerationRef = useRef(0);
  const overviewControllerRef = useRef<AbortController | null>(null);
  const ageRegionRef = useRef(ageState);
  useEffect(() => { ageRegionRef.current = ageState; }, [ageState]);
  const ageGenerationRef = useRef(0);
  const ageControllerRef = useRef<AbortController | null>(null);
  const inboundRegionRef = useRef(inboundState);
  useEffect(() => { inboundRegionRef.current = inboundState; }, [inboundState]);
  const inboundGenerationRef = useRef(0);
  const inboundControllerRef = useRef<AbortController | null>(null);
  const debouncedInventoryQuery = useDebouncedValue(filters.productQuery);
  const aiInventoryAgeStatuses = activeTab === "stale"
    ? (filters.ageStatuses.filter(value => ["stagnant", "slow", "aged"].includes(value)).length > 0
      ? filters.ageStatuses.filter(value => ["stagnant", "slow", "aged"].includes(value))
      : ["stagnant", "slow", "aged"])
    : filters.ageStatuses;
  const [ageCard, setAgeCard] = useState<"" | "stagnant" | "aged90" | "zero_sales">("");
  const [inboundCard, setInboundCard] = useState<"" | "stale">("");
  const [hoveredHealthStatus, setHoveredHealthStatus] = useState<InventoryHealthStatus | null>(null);
  useAiPageDetails("inventory", {
    period: null,
    blockedReason: activeTab === "plan" && filters.planStatus === "overdue" ? "“超期未到”筛选尚未接入 AI 页面取数；请改选其他计划状态后提问，或移除页面上下文。" : activeTab === "inbound" ? "京东物流当前页面范围尚未接入AI取数，请移除页面上下文后提问。" : ((activeTab === "age" || activeTab === "stale") && ageCard) ? "当前统计卡片的精确条件尚未接入 AI 页面取数；请取消卡片筛选后提问，或移除页面上下文。" : undefined,
    filters: {
      query: debouncedInventoryQuery.trim(), warehouses: filters.warehouses, brands: filters.brands, categories: filters.categories,
      ...(activeTab === "overview" ? { warehouseTypes: filters.warehouseTypes, healthStatuses: filters.healthStatuses } : {}),
      ...(activeTab === "plan" ? { status: filters.planStatus === "overdue" ? "" : filters.planStatus, selectedIds: [...selectedPlanIds] } : {}),
      ...(activeTab === "age" || activeTab === "stale" ? { status: aiInventoryAgeStatuses, ageBuckets: effectiveAgeBuckets(activeTab, filters.ageBuckets, filters.staleAgeBuckets) } : {}),
      ...(activeTab === "inbound" ? { suppliers: filters.suppliers } : {}),
    },
  }, activeTab !== "guangdong");

  const overviewPageScopeKey = useMemo(() => JSON.stringify({
    query: debouncedInventoryQuery.trim(),
    warehouses: [...filters.warehouses].sort(),
    brands: [...filters.brands].sort(),
    categories: [...filters.categories].sort(),
    statuses: [...filters.healthStatuses].sort(),
    types: [...filters.warehouseTypes].sort(),
  }), [debouncedInventoryQuery, filters.brands, filters.categories, filters.healthStatuses, filters.warehouses, filters.warehouseTypes]);
  const planPageScopeKey = JSON.stringify({
    query: debouncedInventoryQuery.trim(),
    warehouses: [...filters.warehouses].sort(),
    brands: [...filters.brands].sort(),
    categories: [...filters.categories].sort(),
    status: filters.planStatus,
  });
  const agePageScopeKey = usesInventoryAgeAnalysis ? JSON.stringify({
    cardFilter: ageCard,
    tab: activeTab,
    query: debouncedInventoryQuery.trim(),
    warehouses: [...filters.warehouses].sort(),
    brands: [...filters.brands].sort(),
    categories: [...filters.categories].sort(),
    statuses: [...filters.ageStatuses].sort(),
    ageBuckets: [...effectiveAgeBuckets(activeTab, filters.ageBuckets, filters.staleAgeBuckets)].sort(),
  }) : "inactive";
  const inboundPageScopeKey = usesInboundMonitor ? JSON.stringify({
    cardFilter: inboundCard,
    query: debouncedInventoryQuery.trim(),
    warehouses: [...filters.warehouses].sort(),
    brands: [...filters.brands].sort(),
    categories: [...filters.categories].sort(),
    suppliers: [...filters.suppliers].sort(),
  }) : "inactive";
  const [committedOverviewPageScopeKey, setCommittedOverviewPageScopeKey] = useState(overviewPageScopeKey);
  const [committedPlanPageScopeKey, setCommittedPlanPageScopeKey] = useState(planPageScopeKey);
  const [committedAgePageScopeKey, setCommittedAgePageScopeKey] = useState(agePageScopeKey);
  const [committedInboundPageScopeKey, setCommittedInboundPageScopeKey] = useState(inboundPageScopeKey);
  const effectiveOverviewPage = effectivePageForScope(overviewPage, overviewPageScopeKey, committedOverviewPageScopeKey);
  const effectivePlanPage = effectivePageForScope(planPage, planPageScopeKey, committedPlanPageScopeKey);
  const effectiveAgePage = effectivePageForScope(agePage, agePageScopeKey, committedAgePageScopeKey);
  const effectiveInboundPage = effectivePageForScope(inboundPage, inboundPageScopeKey, committedInboundPageScopeKey);
  const principalKey = JSON.stringify(currentUser);
  const planNameMemoryIdentity = currentUser?.email ?? null;
  const linkedPlan = linkedPlanState?.principalKey === principalKey ? linkedPlanState.item : null;
  const overviewRequestKey = `${principalKey}:${activeTab}:${activeTab === "plan" ? planPageScopeKey : overviewPageScopeKey}:${activeTab === "plan" ? effectivePlanPage : effectiveOverviewPage}`;
  const ageRequestKey = `${principalKey}:${agePageScopeKey}:${effectiveAgePage}`;
  const inboundRequestKey = `${principalKey}:${inboundPageScopeKey}:${effectiveInboundPage}`;
  const searchPending = filters.productQuery.trim() !== debouncedInventoryQuery.trim();
  const overviewResponse = overviewState?.key.startsWith(`${principalKey}:`) ? overviewState.value : null;
  const overview = !searchPending && usesInventoryOverview && overviewState?.key === overviewRequestKey ? overviewState.value : null;
  const ageAnalysis = !searchPending && ageState?.key === ageRequestKey ? ageState.value : null;
  const inboundMonitor = !searchPending && inboundState?.key === inboundRequestKey ? inboundState.value : null;
  const canSyncInventory = currentUser?.role === "admin";
  const canManageInventory = currentUser?.role === "admin" || currentUser?.role === "operator";
  const closeLinkedPlan = useCallback(() => {
    linkedPlanGeneration.current += 1;
    setLinkedPlanState(null); setLinkedPlanError(""); setLinkedPlanBusy(false);
    const location = new URL(window.location.href);
    if (location.searchParams.get("objectType") === "replenishment_draft") {
      location.searchParams.delete("objectType"); location.searchParams.delete("objectId");
      window.history.replaceState(window.history.state, "", `${location.pathname}${location.search}${location.hash}`);
    }
  }, []);
  useEffect(() => {
    if (activeTab !== "plan" || !currentUser) return;
    let controller: AbortController | null = null;
    const restore = () => {
      controller?.abort();
      const generation = ++linkedPlanGeneration.current;
      setLinkedPlanState(null); setLinkedPlanError(""); setLinkedPlanBusy(false);
      const params = new URLSearchParams(window.location.search);
      if (params.get("module") !== "inventory" || params.get("objectType") !== "replenishment_draft") return;
      const ids = params.getAll("objectId");
      if (ids.length !== 1 || !/^[A-Za-z0-9_-]{1,128}$/.test(ids[0])) {
        setSyncFeedback({ tone: "error", title: "备货计划链接无效", message: "请使用包含唯一对象ID的正式计划链接。" }); return;
      }
      const id = ids[0], request = new AbortController(); controller = request;
      void requestJson<{ item: ReplenishmentPlanItem }>(`/api/inventory/replenishment?id=${encodeURIComponent(id)}`, { signal: request.signal })
        .then(payload => {
          if (request.signal.aborted || generation !== linkedPlanGeneration.current) return;
          if (!payload.item || payload.item.id !== id) throw new Error("指定备货计划响应不一致。");
          setLinkedPlanState({ principalKey, item: payload.item });
          setPlanEdits(current => {
            const next = { ...current };
            delete next[id];
            return next;
          });
        }).catch(reason => {
          if (!request.signal.aborted && generation === linkedPlanGeneration.current) setSyncFeedback({ tone: "error",
            title: "指定备货计划读取失败", message: reason instanceof Error ? reason.message : "计划不存在或当前账号无权查看。" });
        });
    };
    restore(); window.addEventListener("popstate", restore);
    return () => { controller?.abort(); linkedPlanGeneration.current += 1; window.removeEventListener("popstate", restore); };
  }, [activeTab, principalKey]);
  const selectablePlans = useMemo(
    () => canManageInventory
      ? (overview?.plans ?? []).filter((plan) => plan.status === "draft" || plan.status === "confirmed")
      : [],
    [canManageInventory, overview?.plans],
  );
  const selectablePlanIds = useMemo(() => new Set(selectablePlans.map((plan) => plan.id)), [selectablePlans]);
  const selectedPlanIdsRef = useRef(selectedPlanIds);
  useEffect(() => { selectedPlanIdsRef.current = selectedPlanIds; }, [selectedPlanIds]);
  const selectedPlans = useMemo(
    () => selectablePlans.filter((plan) => selectedPlanIds.has(plan.id)),
    [selectablePlans, selectedPlanIds],
  );
  const selectedDraftPlans = useMemo(
    () => selectedPlans.filter((plan) => plan.status === "draft"),
    [selectedPlans],
  );
  const selectedConfirmedPlans = useMemo(
    () => selectedPlans.filter((plan) => plan.status === "confirmed"),
    [selectedPlans],
  );
  const groupSelectionReady = selectedConfirmedPlans.length > 0
    && selectedConfirmedPlans.length === selectedPlanIds.size
    && selectedConfirmedPlans.every((plan) => plan.buyer.trim() && plan.supplier.trim());
  const allSelectablePlansSelected = selectablePlans.length > 0
    && selectablePlans.every((plan) => selectedPlanIds.has(plan.id));

  useEffect(() => {
    setSelectedPlanIds((current) => {
      const next = new Set([...current].filter((id) => selectablePlanIds.has(id)));
      return next.size === current.size && [...next].every((id) => current.has(id)) ? current : next;
    });
    setGroupPreview(null);
  }, [planPageScopeKey, selectablePlanIds]);

  const updateFilters = useCallback((next: InventorySharedFilters) => {
    setFilters(next);
    writeInventorySharedFilters(next);
  }, []);

  const toggleAgeBucket = useCallback((key: string) => {
    updateFilters({
      ...filters,
      ageBuckets: filters.ageBuckets.includes(key)
        ? filters.ageBuckets.filter((bucket) => bucket !== key)
        : [...filters.ageBuckets, key],
    });
  }, [filters, updateFilters]);

  useEffect(() => {
    const onPopState = () => setFilters(readInventorySharedFilters());
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  useEffect(() => {
    activeInventoryTabRef.current = activeTab;
  }, [activeTab]);

  const loadOverview = useCallback(async (section?: InventoryReadSection) => {
    const generation = overviewGenerationRef.current + 1;
    overviewGenerationRef.current = generation;
    overviewControllerRef.current?.abort();
    const controller = new AbortController();
    overviewControllerRef.current = controller;
    setLoading(true);
    setError("");
    try {
      const projection = activeTab === "plan" ? "plan" : "overview";
      const params = new URLSearchParams({ view: projection });
      if (debouncedInventoryQuery.trim()) params.set("q", debouncedInventoryQuery.trim());
      filters.warehouses.forEach((value) => params.append("warehouse", value));
      filters.brands.forEach((value) => params.append("brand", value));
      filters.categories.forEach((value) => params.append("category", value));
      if (projection === "plan") {
        params.set("planPage", String(effectivePlanPage));
        params.set("planPageSize", "50");
        if (filters.planStatus) params.set("planStatus", filters.planStatus);
      } else {
        params.set("page", String(effectiveOverviewPage));
        params.set("pageSize", "50");
        filters.warehouseTypes.forEach((value) => params.append("warehouseType", value));
        filters.healthStatuses.forEach((value) => params.append("status", value));
      }
      setRegionErrors(current => ({ [overviewRequestKey]: section ? { ...current[overviewRequestKey], [section]: "" } : {} }));
      await readInventoryRegions<InventoryOverviewResponse>(`/api/inventory/overview?${params}`, {
        signal: controller.signal, section, previous: overviewRegionRef.current?.key === overviewRequestKey ? overviewRegionRef.current : null,
        validate: payload => { if (!payload || payload.projection !== projection || !payload.metrics || !payload.sync || !Array.isArray(payload.items) || !Array.isArray(payload.plans)) throw new Error("库存响应格式不完整"); },
        onData: payload => {
          if (!controller.signal.aborted && generation === overviewGenerationRef.current) {
            setOverviewState(previous => mergeInventoryRegion(previous, overviewRequestKey, payload));
            setRegionErrors(current => ({ [overviewRequestKey]: { ...current[overviewRequestKey], [payload.readSection]: "" } }));
          }
        },
        onError: (part, message) => {
          if (!controller.signal.aborted && generation === overviewGenerationRef.current) setRegionErrors(current => ({ [overviewRequestKey]: { ...current[overviewRequestKey], [part]: message } }));
        },
        onReset: () => { if (!controller.signal.aborted && generation === overviewGenerationRef.current) setOverviewState(null); },
      });
    } catch (requestError) {
      if (!controller.signal.aborted && generation === overviewGenerationRef.current) setError(requestError instanceof Error ? requestError.message : "暂时无法读取库存数据");
    } finally {
      if (!controller.signal.aborted && generation === overviewGenerationRef.current) {
        setLoading(false);
        if (overviewControllerRef.current === controller) overviewControllerRef.current = null;
      }
    }
  }, [overviewRequestKey, activeTab, debouncedInventoryQuery, effectiveOverviewPage, effectivePlanPage, filters.brands, filters.categories, filters.healthStatuses, filters.planStatus, filters.warehouses, filters.warehouseTypes]);

  useEffect(() => {
    if (!usesInventoryOverview) return;
    const timer = window.setTimeout(() => void loadOverview(), 0);
    return () => {
      window.clearTimeout(timer);
      overviewGenerationRef.current += 1;
      overviewControllerRef.current?.abort();
    };
  }, [loadOverview, retryKey, usesInventoryOverview]);

  const loadAgeAnalysis = useCallback(async (tab: "age" | "stale", section?: InventoryReadSection) => {
    const generation = ageGenerationRef.current + 1;
    ageGenerationRef.current = generation;
    ageControllerRef.current?.abort();
    const controller = new AbortController();
    ageControllerRef.current = controller;
    setAgeLoading(true);
    setAgeError("");
    try {
      const params = new URLSearchParams({ page: String(effectiveAgePage), pageSize: "50" });
      if (debouncedInventoryQuery.trim()) params.set("q", debouncedInventoryQuery.trim());
      filters.warehouses.forEach((warehouse) => params.append("warehouse", warehouse));
      filters.brands.forEach((brand) => params.append("brand", brand));
      filters.categories.forEach((category) => params.append("category", category));
      if (ageCard) params.set("cardFilter", ageCard);
      effectiveAgeBuckets(tab, filters.ageBuckets, filters.staleAgeBuckets).forEach((bucket) => params.append("ageBucket", bucket));
      const cleanupStatuses = ["stagnant", "slow", "aged"];
      const selectedCleanupStatuses = filters.ageStatuses.filter((status) => cleanupStatuses.includes(status));
      const selectedAgeStatuses = tab === "stale"
        ? (selectedCleanupStatuses.length > 0 ? selectedCleanupStatuses : cleanupStatuses)
        : filters.ageStatuses;
      selectedAgeStatuses.forEach((status) => params.append("status", status));
      setRegionErrors(current => ({ [ageRequestKey]: section ? { ...current[ageRequestKey], [section]: "" } : {} }));
      await readInventoryRegions<InventoryAgeAnalysisResponse>(`/api/inventory/age-analysis?${params}`, {
        signal: controller.signal, section, previous: ageRegionRef.current?.key === ageRequestKey ? ageRegionRef.current : null,
        validate: payload => { if (!payload || !Array.isArray(payload.items) || !payload.metrics) throw new Error("库龄响应格式不完整"); },
        onData: payload => {
          if (!controller.signal.aborted && generation === ageGenerationRef.current) {
            setAgeState(previous => mergeInventoryRegion(previous, ageRequestKey, payload));
            setRegionErrors(current => ({ [ageRequestKey]: { ...current[ageRequestKey], [payload.readSection]: "" } }));
          }
        },
        onError: (part, message) => {
          if (!controller.signal.aborted && generation === ageGenerationRef.current) setRegionErrors(current => ({ [ageRequestKey]: { ...current[ageRequestKey], [part]: message } }));
        },
        onReset: () => { if (!controller.signal.aborted && generation === ageGenerationRef.current) setAgeState(null); },
      });
    } catch (requestError) {
      if (!controller.signal.aborted && generation === ageGenerationRef.current) setAgeError(requestError instanceof Error ? requestError.message : "暂时无法读取库龄分析数据");
    } finally {
      if (!controller.signal.aborted && generation === ageGenerationRef.current) {
        setAgeLoading(false);
        if (ageControllerRef.current === controller) ageControllerRef.current = null;
      }
    }
  }, [ageRequestKey, ageCard, debouncedInventoryQuery, effectiveAgePage, filters.ageBuckets, filters.staleAgeBuckets, filters.ageStatuses, filters.brands, filters.categories, filters.warehouses]);

  useEffect(() => {
    if (!usesInventoryAgeAnalysis) return;
    const timer = window.setTimeout(() => void loadAgeAnalysis(activeTab === "stale" ? "stale" : "age"), 0);
    return () => {
      window.clearTimeout(timer);
      ageGenerationRef.current += 1;
      ageControllerRef.current?.abort();
    };
  }, [activeTab, ageRetryKey, loadAgeAnalysis, usesInventoryAgeAnalysis]);

  const loadInboundMonitor = useCallback(async (section?: InventoryReadSection) => {
    const generation = inboundGenerationRef.current + 1;
    inboundGenerationRef.current = generation;
    inboundControllerRef.current?.abort();
    const controller = new AbortController();
    inboundControllerRef.current = controller;
    setInboundLoading(true);
    setInboundError("");
    try {
      const params = new URLSearchParams({ page: String(effectiveInboundPage), pageSize: "50" });
      if (debouncedInventoryQuery.trim()) params.set("q", debouncedInventoryQuery.trim());
      filters.warehouses.forEach((warehouse) => params.append("warehouse", warehouse));
      filters.brands.forEach((brand) => params.append("brand", brand));
      filters.categories.forEach((category) => params.append("category", category));
      if (inboundCard) params.set("cardFilter", inboundCard);
      filters.suppliers.forEach((supplier) => params.append("supplier", supplier));
      setRegionErrors(current => ({ [inboundRequestKey]: section ? { ...current[inboundRequestKey], [section]: "" } : {} }));
      await readInventoryRegions<InventoryInboundMonitorResponse>(`/api/inventory/inbound-monitor?${params}`, {
        signal: controller.signal, section, previous: inboundRegionRef.current?.key === inboundRequestKey ? inboundRegionRef.current : null,
        validate: payload => { if (!payload || !Array.isArray(payload.items) || !Array.isArray(payload.regions) || !payload.metrics) throw new Error("入仓响应格式不完整"); },
        onData: payload => {
          if (!controller.signal.aborted && generation === inboundGenerationRef.current) {
            setInboundState(previous => mergeInventoryRegion(previous, inboundRequestKey, payload));
            setRegionErrors(current => ({ [inboundRequestKey]: { ...current[inboundRequestKey], [payload.readSection]: "" } }));
          }
        },
        onError: (part, message) => {
          if (!controller.signal.aborted && generation === inboundGenerationRef.current) setRegionErrors(current => ({ [inboundRequestKey]: { ...current[inboundRequestKey], [part]: message } }));
        },
        onReset: () => { if (!controller.signal.aborted && generation === inboundGenerationRef.current) setInboundState(null); },
      });
    } catch (requestError) {
      if (!controller.signal.aborted && generation === inboundGenerationRef.current) setInboundError(requestError instanceof Error ? requestError.message : "暂时无法读取京东入仓监控");
    } finally {
      if (!controller.signal.aborted && generation === inboundGenerationRef.current) {
        setInboundLoading(false);
        if (inboundControllerRef.current === controller) inboundControllerRef.current = null;
      }
    }
  }, [inboundRequestKey, inboundCard, debouncedInventoryQuery, effectiveInboundPage, filters.brands, filters.categories, filters.suppliers, filters.warehouses]);

  useEffect(() => {
    if (!usesInboundMonitor) return;
    const timer = window.setTimeout(() => void loadInboundMonitor(), 0);
    return () => {
      window.clearTimeout(timer);
      inboundGenerationRef.current += 1;
      inboundControllerRef.current?.abort();
    };
  }, [inboundRetryKey, loadInboundMonitor, usesInboundMonitor]);

  useEffect(() => {
    setCommittedOverviewPageScopeKey(overviewPageScopeKey);
    setOverviewPage((current) => current === 1 ? current : 1);
  }, [overviewPageScopeKey]);
  useEffect(() => {
    setCommittedAgePageScopeKey(agePageScopeKey);
    setAgePage((current) => current === 1 ? current : 1);
  }, [agePageScopeKey]);
  useEffect(() => {
    setCommittedPlanPageScopeKey(planPageScopeKey);
    setPlanPage((current) => current === 1 ? current : 1);
  }, [planPageScopeKey]);
  useEffect(() => {
    setCommittedInboundPageScopeKey(inboundPageScopeKey);
    setInboundPage((current) => current === 1 ? current : 1);
  }, [inboundPageScopeKey]);

  const recommendations = useMemo(
    () => overview?.recommendations ?? [],
    [overview?.recommendations],
  );

  const refreshActiveInventoryTab = useCallback(async () => {
    const tab = activeInventoryTabRef.current;
    if (tab === "age" || tab === "stale") await loadAgeAnalysis(tab);
    else if (tab === "inbound") await loadInboundMonitor();
    else await loadOverview();
  }, [loadAgeAnalysis, loadInboundMonitor, loadOverview]);

  // 到货数单独读取；只有“超期未到”筛选下，到货数变了才需要重读列表。
  const refreshOverduePlans = useCallback(() => {
    if (filters.planStatus === "overdue") void refreshActiveInventoryTab();
  }, [filters.planStatus, refreshActiveInventoryTab]);
  const planArrivals = usePlanArrivals(activeTab === "plan" ? overview?.plans : undefined, {
    canManage: canManageInventory,
    onChanged: refreshOverduePlans,
    onError: (message) => window.alert(`到货计算没有完成：${message}`),
  });
  const { get: getPlanArrival, failed: planArrivalsFailed } = planArrivals;
  const [arrivalPlan, setArrivalPlan] = useState<ReplenishmentPlanItem | null>(null);

  const syncInventory = useCallback(async (file?: File) => {
    if (!file || !canSyncInventory) return;
    if (!file.name.toLowerCase().endsWith(".xlsx")) {
      setSyncFeedback({ tone: "error", title: "文件格式不支持", message: "请选择吉客云导出的 .xlsx 分仓库存查询报表。" });
      if (syncInputRef.current) syncInputRef.current.value = "";
      return;
    }
    if (file.size > MAX_INVENTORY_FILE_SIZE) {
      setSyncFeedback({ tone: "error", title: "文件超过 20MB", message: `当前文件为 ${formatFileSize(file.size)}，请拆分后再同步。` });
      if (syncInputRef.current) syncInputRef.current.value = "";
      return;
    }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(snapshotDate)) {
      setSyncFeedback({ tone: "error", title: "请填写快照日期", message: "库龄报表未包含日期时，需要填写 YYYY-MM-DD 格式的库存快照日期。" });
      return;
    }
    setSyncing(true);
    setSyncProgress(0);
    setSyncStage(file.size > DIRECT_INVENTORY_FILE_SIZE ? "正在分片上传库存报表…" : "正在上传库存报表…");
    setSyncFeedback(null);
    try {
      let payload: InventoryImportResponse | null;
      let responseStatus = 0;
      if (file.size <= DIRECT_INVENTORY_FILE_SIZE) {
        const formData = new FormData();
        formData.append("file", file, file.name);
        formData.append("snapshotDate", snapshotDate);
        const response = await fetch("/api/imports/inventory", { method: "POST", body: formData });
        responseStatus = response.status;
        payload = await response.json().catch(() => null) as InventoryImportResponse | null;
      } else {
        const chunkCount = Math.ceil(file.size / INVENTORY_UPLOAD_CHUNK_SIZE);
        const fingerprint = `inventory:${file.name}:${file.size}:${file.lastModified}:${INVENTORY_UPLOAD_CHUNK_SIZE}`;
        const initResponse = await fetch("/api/imports/inventory/chunks", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "init", fileName: file.name, fileSizeBytes: file.size, chunkCount, fingerprint, snapshotDate }),
        });
        const initPayload = await initResponse.json().catch(() => null) as InventoryChunkUploadResponse | null;
        if (!initResponse.ok || !initPayload?.ok || !initPayload.upload) throw new Error(initPayload?.message || "无法初始化库存分片上传");
        const uploadId = initPayload.upload.id;
        const received = new Set(initPayload.upload.receivedChunkIndexes ?? []);
        setSyncProgress(Math.round((initPayload.upload.receivedBytes / file.size) * 85));
        for (let index = 0; index < chunkCount; index += 1) {
          if (received.has(index)) continue;
          const start = index * INVENTORY_UPLOAD_CHUNK_SIZE;
          const end = Math.min(start + INVENTORY_UPLOAD_CHUNK_SIZE, file.size);
          const chunkResponse = await fetch("/api/imports/inventory/chunks", {
            method: "PUT",
            headers: {
              "content-type": "application/octet-stream",
              "x-upload-id": uploadId,
              "x-chunk-index": String(index),
            },
            body: file.slice(start, end),
          });
          const chunkPayload = await chunkResponse.json().catch(() => null) as InventoryChunkUploadResponse | null;
          if (!chunkResponse.ok || !chunkPayload?.ok) throw new Error(chunkPayload?.message || `第 ${index + 1} 个库存分片上传失败`);
          setSyncProgress(Math.min(85, Math.round((end / file.size) * 85)));
        }
        setSyncProgress(90);
        setSyncStage("分片已上传，正在合并并计算库存健康…");
        const completeResponse = await fetch("/api/imports/inventory/chunks", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ action: "complete", uploadId, snapshotDate }),
        });
        responseStatus = completeResponse.status;
        payload = await completeResponse.json().catch(() => null) as InventoryImportResponse | null;
      }
      if (responseStatus < 200 || responseStatus >= 300 || !payload?.ok) {
        const firstError = payload?.errors?.[0];
        const errorRow = firstError?.row ?? firstError?.sourceRowNumber;
        const errorDetail = firstError
          ? `${errorRow ? `第 ${errorRow} 行：` : ""}${firstError.message}${(payload?.errors?.length ?? 0) > 1 ? `（另有 ${(payload?.errors?.length ?? 1) - 1} 项）` : ""}`
          : payload?.message;
        throw new Error(errorDetail || `库存同步失败（${responseStatus}）`);
      }
      setSyncProgress(100);
      const warningText = payload.warnings?.length ? `；${payload.warnings[0].message}` : "";
      setSyncFeedback({
        tone: payload.status === "duplicate" ? "warning" : "success",
        title: payload.status === "duplicate" ? "库存快照已同步" : "库存数据同步成功",
        message: `${payload.batch?.snapshotDate ?? "最新"} · ${formatCount(payload.batch?.insertedCount ?? payload.batch?.rowCount ?? 0)} 行库存明细${warningText}`,
      });
      await refreshActiveInventoryTab();
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "库存同步失败", message: requestError instanceof Error ? requestError.message : "请检查文件后重试" });
    } finally {
      setSyncing(false);
      setSyncStage("");
      if (syncInputRef.current) syncInputRef.current.value = "";
    }
  }, [canSyncInventory, refreshActiveInventoryTab, snapshotDate]);

  const planSource = activeTab === "guangdong" ? guangdongPlanSource : overview;
  const planCandidates = useMemo(() => {
    const candidates = new Map<string, Parameters<typeof planDraftFromCandidate>[0]>();
    for (const item of planSource?.mapping.samples ?? []) {
      candidates.set(item.productCode, {
        productCode: item.productCode,
        productName: item.productName,
        brand: item.brand,
        category: item.category,
        supplier: item.supplier,
        warehouseOptions: [...item.warehouseOptions],
        totalSalesQuantity: item.totalSalesQuantity,
      });
    }
    for (const item of planSource?.items ?? []) {
      const current = candidates.get(item.productCode);
      const option: InventoryPlanWarehouseOption = {
        key: item.key,
        warehouse: item.warehouse,
        availableQuantity: item.availableQuantity,
        salesQuantity: item.sales30d,
        coverageDays: item.coverageDays,
        suggestedQuantity: item.suggestedQuantity,
        inDraftPlan: item.inDraftPlan,
        unseenArrival: item.unseenArrival ?? null,
      };
      if (current) {
        if (!current.warehouseOptions.some((candidate) => candidate.key === item.key)) current.warehouseOptions.push(option);
        continue;
      }
      candidates.set(item.productCode, {
        productCode: item.productCode,
        productName: item.productName,
        brand: item.brand,
        category: item.category,
        supplier: item.supplier,
        warehouseOptions: [option],
        totalSalesQuantity: item.productSales30d,
      });
    }
    return [...candidates.values()].sort((left, right) => left.productCode.localeCompare(right.productCode, "zh-CN"));
  }, [planSource]);

  const planModalOpen = planDraft !== null;
  const fieldOptionsLoaded = fieldOptionsState?.principalKey === principalKey;
  useEffect(() => {
    if ((!planModalOpen && !(activeTab === "plan" && canManageInventory)) || fieldOptionsLoaded) return;
    const controller = new AbortController();
    void requestJson<{ fieldOptions?: ReplenishmentFieldOptions }>("/api/inventory/replenishment?fieldOptions=true", { signal: controller.signal })
      .then((payload) => { if (!controller.signal.aborted) setFieldOptionsState({ principalKey, value: payload.fieldOptions ?? null }); })
      .catch(() => { /* 失败不缓存，下次重新拉取 */ });
    return () => controller.abort();
  }, [activeTab, canManageInventory, fieldOptionsLoaded, planModalOpen, principalKey]);
  const planFieldOptions = fieldOptionsState?.principalKey === principalKey ? fieldOptionsState.value : null;

  const openPlanModal = useCallback((productCode: string, preferredKey?: string) => {
    if (!canManageInventory) return;
    const candidate = planCandidates.find((item) => item.productCode === productCode);
    if (!candidate) return;
    setPlanDraft(planDraftFromCandidate(candidate, preferredKey, recallReplenishmentNames(readReplenishmentNameMemory(planNameMemoryIdentity), candidate.supplier)));
    setPlanDraftScope(`${principalKey}:${activeTab}`);
    setSyncFeedback(null);
  }, [activeTab, canManageInventory, planCandidates, planNameMemoryIdentity, principalKey]);

  useEffect(() => {
    return () => { guangdongPlanController.current?.abort(); };
  }, [principalKey, activeTab]);

  const openGuangdongPlan = useCallback(async (productCode: string) => {
    if (!canManageInventory || planSaving) return;
    guangdongPlanController.current?.abort();
    const controller = new AbortController();
    guangdongPlanController.current = controller;
    setPlanActionId(productCode);
    setPlanDraft(null);
    setGuangdongPlanSource(null);
    setSyncFeedback(null);
    try {
      const params = new URLSearchParams({ view: "overview", q: productCode, pageSize: "100" });
      const response = await fetch(`/api/inventory/overview?${params}`, { cache: "no-store", signal: controller.signal });
      const payload = await response.json() as InventoryOverviewResponse & { error?: string };
      if (controller.signal.aborted) return;
      if (!response.ok) throw new Error(payload.error || "读取备货计划候选失败");
      const candidate = payload.mapping.samples.find((item) => item.productCode === productCode);
      const option = candidate?.warehouseOptions.find((item) => item.warehouse === "广东仓");
      if (!candidate || !option) throw new Error("当前型号缺少可创建计划的广东仓库存记录，请先核对最新库存。");
      setGuangdongPlanSource({ ...payload, mapping: { ...payload.mapping, samples: [candidate] }, items: payload.items.filter((item) => item.productCode === productCode) });
      setPlanDraft(planDraftFromCandidate(candidate, option.key, recallReplenishmentNames(readReplenishmentNameMemory(planNameMemoryIdentity), candidate.supplier)));
      setPlanDraftScope(`${principalKey}:${activeTab}`);
    } catch (requestError) {
      if (!controller.signal.aborted) setSyncFeedback({ tone: "error", title: "备货计划未打开", message: requestError instanceof Error ? requestError.message : "请稍后重试" });
    } finally {
      if (guangdongPlanController.current === controller) setPlanActionId("");
    }
  }, [activeTab, canManageInventory, planNameMemoryIdentity, planSaving, principalKey]);

  const submitPlan = useCallback(async () => {
    if (!planDraft || planDraftScope !== `${principalKey}:${activeTab}` || planSaving || !canManageInventory) return;
    if (!planDraft.key || planDraft.plannedQuantity < 1) {
      setSyncFeedback({ tone: "error", title: "备货计划未保存", message: "请选择入库库房，并填写大于 0 的备货数量。" });
      return;
    }
    if (planSource?.sync.inventoryStale) {
      const confirmed = window.confirm(`库存快照日期为 ${planSource.sync.inventoryAsOf ?? "未知"}，已超过 3 天。建议先同步最新库存；是否仍按当前快照保存备货计划？`);
      if (!confirmed) return;
    }
    setPlanSaving(true);
    setPlanActionId(planDraft.key);
    setSyncFeedback(null);
    try {
      const response = await fetch("/api/inventory/replenishment", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          key: planDraft.key,
          plannedQuantity: planDraft.plannedQuantity,
          manual: true,
          acknowledgeStale: Boolean(planSource?.sync.inventoryStale),
          buyer: planDraft.buyer,
          operatorName: planDraft.operatorName,
          department: planDraft.department,
          planType: planDraft.planType,
          orderDate: planDraft.orderDate,
          expectedArrivalDate: planDraft.expectedArrivalDate,
          expectedConsumptionDays: planDraft.expectedConsumptionDays,
          status: planDraft.status,
          requiresInspection: planDraft.requiresInspection,
          notes: planDraft.notes,
        }),
      });
      const payload = await response.json().catch(() => null) as { ok?: boolean; item?: ReplenishmentPlanItem; message?: string } | null;
      if (!response.ok || !payload?.ok || !payload.item?.id) throw new Error(payload?.message || "创建备货计划失败");
      rememberReplenishmentNames(planNameMemoryIdentity, { supplier: planDraft.supplier, buyer: planDraft.buyer, operatorName: planDraft.operatorName });
      if (planDraft.status === "confirmed") {
        try {
          await requestPlanDingTalkSync(payload.item.id);
          setSyncFeedback({
            tone: "success",
            title: "备货计划已确认并提交钉钉多维表",
            message: `${planDraft.productName} · ${planDraft.warehouse} · ${formatCount(planDraft.plannedQuantity)} 件`,
          });
        } catch (syncError) {
          setSyncFeedback({
            tone: "warning",
            title: "备货计划已确认，钉钉提交失败",
            message: `${syncError instanceof Error ? syncError.message : "请稍后重试"}；可在“备货计划”中重试提交。`,
          });
        }
      } else {
        setSyncFeedback({
          tone: "success",
          title: "备货草稿已保存",
          message: `${planDraft.productName} · ${planDraft.warehouse} · ${formatCount(planDraft.plannedQuantity)} 件`,
        });
      }
      setPlanDraft(null);
      setFieldOptionsState(null);
      if (activeTab === "guangdong") setGuangdongRefresh((value) => value + 1);
      else await refreshActiveInventoryTab();
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "备货计划创建失败", message: requestError instanceof Error ? requestError.message : "请稍后重试" });
    } finally {
      setPlanSaving(false);
      setPlanActionId("");
    }
  }, [activeTab, canManageInventory, planSource, planDraft, planDraftScope, planNameMemoryIdentity, planSaving, principalKey, refreshActiveInventoryTab]);

  const updatePlanEdit = useCallback((planId: string, patch: Partial<DraftPlanInlineEdit>) => {
    setPlanEdits((current) => ({ ...current, [planId]: { ...(current[planId] ?? {}), ...patch } }));
  }, []);

  const saveDraftPlan = useCallback(async (plan: ReplenishmentPlanItem) => {
    if (!canManageInventory || plan.status !== "draft") return;
    const resolved = resolveDraftPlanFields(plan, planEdits[plan.id]);
    if (resolved.plannedQuantity < 1) {
      setSyncFeedback({ tone: "error", title: "备货草稿未保存", message: "备货数量必须大于等于 1。" });
      return;
    }
    setPlanActionId(plan.id);
    try {
      await requestPlanStatusUpdate(plan.id, "draft", resolved);
      setPlanEdits((current) => {
        const next = { ...current };
        delete next[plan.id];
        return next;
      });
      setFieldOptionsState(null);
      setSyncFeedback({
        tone: "success",
        title: "备货草稿已保存",
        message: `${plan.productName} · ${formatCount(resolved.plannedQuantity)} 件`,
      });
      await refreshActiveInventoryTab();
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "备货草稿保存失败", message: requestError instanceof Error ? requestError.message : "请稍后重试" });
    } finally {
      setPlanActionId("");
    }
  }, [canManageInventory, planEdits, refreshActiveInventoryTab]);

  const updatePlanStatus = useCallback(async (plan: ReplenishmentPlanItem, status: ReplenishmentPlanItem["status"]) => {
    if (!canManageInventory) return;
    const resolved = plan.status === "draft" ? resolveDraftPlanFields(plan, planEdits[plan.id]) : null;
    const confirmationText = status === "confirmed"
      ? `确认 ${plan.productName} 的备货计划、计入执行在途，并同时提交到钉钉多维表？`
      : status === "completed"
        ? `确认 ${plan.productName} 的备货已完成？完成数量会持续扣减建议，直到下一次库存同步。`
        : status === "cancelled"
          ? `确认取消 ${plan.productName} 的备货计划？`
          : "";
    if (confirmationText && !window.confirm(confirmationText)) return;
    setPlanActionId(plan.id);
    try {
      const updatedPlan = await requestPlanStatusUpdate(
        plan.id,
        status,
        plan.status === "draft" && status !== "cancelled" && resolved ? resolved : undefined,
      );
      if (plan.status === "draft") {
        setPlanEdits((current) => {
          const next = { ...current };
          delete next[plan.id];
          return next;
        });
        if (status !== "cancelled") setFieldOptionsState(null);
      }
      const displayQuantity = status === "cancelled" ? plan.plannedQuantity : (resolved?.plannedQuantity ?? plan.plannedQuantity);
      if (status === "confirmed") {
        try {
          await requestPlanDingTalkSync(updatedPlan.id);
          setSyncFeedback({
            tone: "success",
            title: "备货计划已确认并提交钉钉多维表",
            message: `${plan.productName} · ${formatCount(displayQuantity)} 件`,
          });
        } catch (syncError) {
          setSyncFeedback({
            tone: "warning",
            title: "备货计划已确认，钉钉提交失败",
            message: `${syncError instanceof Error ? syncError.message : "请稍后重试"}；本地计划已保留，可重试提交。`,
          });
        }
      } else {
        setSyncFeedback({
          tone: "success",
          title: status === "completed" ? "备货计划已完成" : "备货草稿已取消",
          message: `${plan.productName} · ${formatCount(displayQuantity)} 件`,
        });
      }
      await refreshActiveInventoryTab();
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "备货计划更新失败", message: requestError instanceof Error ? requestError.message : "请稍后重试" });
    } finally {
      setPlanActionId("");
    }
  }, [canManageInventory, planEdits, refreshActiveInventoryTab]);

  const saveLinkedPlan = useCallback(async () => {
    if (!linkedPlan || linkedPlan.status !== "draft" || !canManageInventory || linkedPlanBusy) return;
    const generation = linkedPlanGeneration.current;
    setLinkedPlanBusy(true); setLinkedPlanError("");
    try {
      const resolved = resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]);
      const item = await requestPlanStatusUpdate(linkedPlan.id, "draft", resolved);
      if (generation !== linkedPlanGeneration.current) return;
      if (item.id !== linkedPlan.id) throw new Error("备货草稿保存回执不一致。");
      setPlanEdits((current) => {
        const next = { ...current };
        delete next[linkedPlan.id];
        return next;
      });
      setFieldOptionsState(null);
      setLinkedPlanState({ principalKey, item });
      setSyncFeedback({ tone: "success", title: "备货草稿已保存", message: `${item.productName} · ${formatCount(item.plannedQuantity)} 件` });
      await refreshActiveInventoryTab();
    } catch (reason) {
      if (generation === linkedPlanGeneration.current) setLinkedPlanError(reason instanceof Error ? reason.message : "保存备货草稿失败。");
    } finally {
      if (generation === linkedPlanGeneration.current) setLinkedPlanBusy(false);
    }
  }, [canManageInventory, linkedPlan, linkedPlanBusy, planEdits, principalKey, refreshActiveInventoryTab]);

  const syncPlanToDingTalk = useCallback(async (plan: ReplenishmentPlanItem) => {
    if (!canManageInventory || plan.status !== "confirmed") return;
    setPlanActionId(plan.id);
    try {
      const outcome = await requestPlanDingTalkSync(plan.id);
      setSyncFeedback({
        tone: "success",
        title: outcome === "updated" ? "钉钉备货计划已更新" : outcome === "already_synced" ? "钉钉备货计划已是最新" : "钉钉备货计划已创建",
        message: `${plan.productName} · ${plan.warehouse} · ${formatCount(plan.plannedQuantity)} 件`,
      });
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "本地计划已确认，钉钉同步失败", message: requestError instanceof Error ? requestError.message : "请稍后重试原备货计划" });
    } finally {
      // Refresh once on either outcome so the persisted failure stays visible.
      await refreshActiveInventoryTab().catch(() => undefined);
      setPlanActionId("");
    }
  }, [canManageInventory, refreshActiveInventoryTab]);

  const importReplenishmentPlans = useCallback(async (file?: File) => {
    if (!file || !canManageInventory || planImporting || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading) return;
    if (!file.name.toLowerCase().endsWith(".xlsx")) {
      setSyncFeedback({ tone: "error", title: "文件格式不支持", message: "请使用下载的 .xlsx 备货计划导入模板。" });
      if (planImportInputRef.current) planImportInputRef.current.value = "";
      return;
    }
    if (file.size < 1 || file.size > 4 * 1024 * 1024) {
      setSyncFeedback({ tone: "error", title: "文件大小无效", message: "备货计划工作簿必须小于4MiB。" });
      if (planImportInputRef.current) planImportInputRef.current.value = "";
      return;
    }
    const acknowledgeStale = Boolean(overview?.sync.inventoryStale);
    if (acknowledgeStale && !window.confirm(`库存快照日期为 ${overview?.sync.inventoryAsOf ?? "未知"}，已超过3天。是否仍按当前快照批量创建备货计划？`)) {
      if (planImportInputRef.current) planImportInputRef.current.value = "";
      return;
    }
    setPlanImporting(true);
    setSyncFeedback(null);
    try {
      const response = await fetch(`/api/inventory/replenishment/import?acknowledgeStale=${acknowledgeStale ? "true" : "false"}`, {
        method: "POST",
        headers: { "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" },
        body: file,
      });
      const payload = await response.json().catch(() => null) as ReplenishmentImportResponse | null;
      if (!response.ok || !payload?.ok) throw new Error(payload?.message || "备货计划导入失败");
      setFieldOptionsState(null);
      await refreshActiveInventoryTab();
      const confirmedIds = Array.isArray(payload.confirmedPlanIds) ? payload.confirmedPlanIds : [];
      setSelectedPlanIds(new Set(confirmedIds));
      setGroupPreview(null);
      setSyncFeedback({
        tone: "success",
        title: `已导入 ${payload.importedCount ?? 0} 条备货计划`,
        message: `${payload.inventoryAsOf ?? "最新库存"} · 已确认 ${payload.confirmedCount ?? 0} 条、草稿 ${payload.draftCount ?? 0} 条${confirmedIds.length ? "；已自动勾选本页可见的已确认计划，可一键提交钉钉表" : ""}`,
      });
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "备货计划导入失败", message: requestError instanceof Error ? requestError.message : "请检查模板后重试" });
    } finally {
      setPlanImporting(false);
      if (planImportInputRef.current) planImportInputRef.current.value = "";
    }
  }, [batchDeleteLoading, batchDingTalkLoading, batchDraftConfirmLoading, canManageInventory, groupMessageLoading, overview?.sync.inventoryAsOf, overview?.sync.inventoryStale, planImporting, refreshActiveInventoryTab]);

  const batchConfirmDraftPlans = useCallback(async () => {
    if (!canManageInventory || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading || planImporting || selectedDraftPlans.length === 0) return;
    const plans = selectedDraftPlans.slice(0, 50).map((plan) => ({
      id: plan.id,
      ...resolveDraftPlanFields(plan, planEdits[plan.id]),
    }));
    const preservedConfirmedIds = selectedConfirmedPlans.map((plan) => plan.id);
    if (!window.confirm(`确认将所选 ${plans.length} 条草稿计入执行在途，并逐条提交到钉钉多维表？`)) return;
    setBatchDraftConfirmLoading(true);
    setGroupPreview(null);
    setSyncFeedback(null);
    try {
      const results = await confirmAndSyncDraftPlans(
        plans,
        async (plan) => { await requestPlanStatusUpdate(plan.id, "confirmed", plan); },
        async (plan) => { await requestPlanDingTalkSync(plan.id); },
        (message) => /授权已失效|访问权限不足|运行组件不可用/.test(message),
      );
      const failed = results.filter((result) => !result.ok);
      const succeeded = results.length - failed.length;
      const confirmedButUnsynced = failed.filter((result) => result.confirmed).length;
      setPlanEdits((current) => {
        const next = { ...current };
        for (const result of results) {
          if (result.confirmed) delete next[result.id];
        }
        return next;
      });
      if (results.some((result) => result.confirmed)) setFieldOptionsState(null);
      setSelectedPlanIds(new Set(retainFailedPlanSelections(preservedConfirmedIds, results)));
      setSyncFeedback({
        tone: failed.length ? "warning" : "success",
        title: failed.length
          ? `已确认并提交 ${succeeded} 条，待处理 ${failed.length} 条`
          : `已一键确认并提交 ${succeeded} 条钉钉备货计划`,
        message: failed[0]?.error
          ? `${failed[0].error}${confirmedButUnsynced ? `；其中 ${confirmedButUnsynced} 条已确认但钉钉未完成` : ""}${failed.length > 1 ? "；未完成项已保留勾选" : ""}`
          : "所有所选草稿均已确认、幂等写入并回查钉钉备货管理表。",
      });
      await refreshActiveInventoryTab();
    } finally {
      setBatchDraftConfirmLoading(false);
    }
  }, [batchDeleteLoading, batchDingTalkLoading, batchDraftConfirmLoading, canManageInventory, groupMessageLoading, planEdits, planImporting, refreshActiveInventoryTab, selectedConfirmedPlans, selectedDraftPlans]);

  const batchSyncPlansToDingTalk = useCallback(async () => {
    if (!canManageInventory || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading || planImporting || selectedConfirmedPlans.length === 0) return;
    const planIds = selectedConfirmedPlans.slice(0, 50).map((plan) => plan.id);
    const preservedDraftIds = selectedDraftPlans.map((plan) => plan.id);
    setBatchDingTalkLoading(true);
    setGroupPreview(null);
    setSyncFeedback(null);
    const results: Array<{ id: string; ok: boolean; error?: string }> = [];
    try {
      for (let index = 0; index < planIds.length; index += 1) {
        const id = planIds[index];
        try {
          await requestPlanDingTalkSync(id);
          results.push({ id, ok: true });
        } catch (error) {
          const message = error instanceof Error ? error.message : "提交失败";
          results.push({ id, ok: false, error: message });
          if (/授权已失效|访问权限不足|运行组件不可用/.test(message)) {
            for (const remainingId of planIds.slice(index + 1)) {
              results.push({ id: remainingId, ok: false, error: `批量提交已停止：${message}` });
            }
            break;
          }
        }
      }
      const failed = results.filter((result) => !result.ok);
      const succeeded = results.length - failed.length;
      setSelectedPlanIds(new Set(retainFailedPlanSelections(preservedDraftIds, results)));
      setSyncFeedback({
        tone: failed.length ? "warning" : "success",
        title: failed.length ? `钉钉表已提交 ${succeeded} 条，失败 ${failed.length} 条` : `已批量提交 ${succeeded} 条钉钉备货计划`,
        message: failed[0]?.error ? `${failed[0].error}${failed.length > 1 ? `（另有${failed.length - 1}条失败，已保留勾选）` : ""}` : "所有所选规格均已幂等写入并回查钉钉备货管理表。",
      });
      await refreshActiveInventoryTab();
    } finally {
      setBatchDingTalkLoading(false);
    }
  }, [batchDeleteLoading, batchDingTalkLoading, batchDraftConfirmLoading, canManageInventory, groupMessageLoading, planImporting, refreshActiveInventoryTab, selectedConfirmedPlans, selectedDraftPlans]);

  const batchDeletePlans = useCallback(async () => {
    if (!canManageInventory || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading || planImporting || selectedPlans.length === 0) return;
    const targets = selectedPlans.slice(0, 50);
    const draftCount = targets.filter((plan) => plan.status === "draft").length;
    const confirmedCount = targets.length - draftCount;
    const totalQty = targets.reduce((sum, plan) => sum + plan.plannedQuantity, 0);
    const confirmed = window.confirm([
      `确认批量删除所选 ${targets.length} 条备货计划？`,
      `其中草稿 ${draftCount} 条、已确认 ${confirmedCount} 条（合计 ${formatCount(totalQty)} 件）。`,
      "删除后将移出列表并释放计划在途，无法恢复；已提交到钉钉多维表的记录不会同步删除。",
    ].join("\n"));
    if (!confirmed) return;
    setBatchDeleteLoading(true);
    setGroupPreview(null);
    setSyncFeedback(null);
    try {
      const results = await cancelReplenishmentPlans(
        targets,
        async (plan) => { await requestPlanStatusUpdate(plan.id, "cancelled"); },
        (message) => /授权已失效|访问权限不足|运行组件不可用/.test(message),
      );
      const failed = results.filter((result) => !result.ok);
      const succeeded = results.length - failed.length;
      setPlanEdits((current) => {
        const next = { ...current };
        for (const result of results) {
          if (result.ok) delete next[result.id];
        }
        return next;
      });
      setSelectedPlanIds(new Set(retainFailedPlanSelections([], results)));
      setSyncFeedback({
        tone: failed.length ? "warning" : "success",
        title: failed.length ? `已删除 ${succeeded} 条，失败 ${failed.length} 条` : `已批量删除 ${succeeded} 条备货计划`,
        message: failed[0]?.error
          ? `${failed[0].error}${failed.length > 1 ? `（另有 ${failed.length - 1} 条失败，已保留勾选）` : ""}`
          : "所选备货计划已移出列表并释放计划在途。",
      });
      await refreshActiveInventoryTab();
    } finally {
      setBatchDeleteLoading(false);
    }
  }, [batchDeleteLoading, batchDingTalkLoading, batchDraftConfirmLoading, canManageInventory, groupMessageLoading, planImporting, refreshActiveInventoryTab, selectedPlans]);

  const togglePlanSelection = useCallback((planId: string) => {
    if (!selectablePlanIds.has(planId)) return;
    setSelectedPlanIds((current) => {
      const next = new Set(current);
      if (next.has(planId)) next.delete(planId);
      else next.add(planId);
      return next;
    });
    setGroupPreview(null);
  }, [selectablePlanIds]);

  const planOrderRef = useRef<{ id: string; ok: boolean }[]>([]);
  const setPlanSelectionValue = useCallback((ids: string[], value: boolean) => {
    if (ids.length === 0) return;
    setSelectedPlanIds((current) => {
      const next = new Set(current);
      for (const id of ids) {
        if (value) next.add(id);
        else next.delete(id);
      }
      return next.size === current.size && [...next].every((id) => current.has(id)) ? current : next;
    });
    setGroupPreview(null);
  }, []);
  const planSelectionMouseDown = useCallback((event: React.MouseEvent, planId: string) => {
    if (event.button !== 0) return;
    const order = planOrderRef.current;
    const row = order.find((item) => item.id === planId);
    if (!row?.ok) return;
    event.preventDefault();
    const value = !selectedPlanIdsRef.current.has(planId);
    const last = planLastClickedRef.current;
    if (event.shiftKey && last && last !== planId) {
      const from = order.findIndex((item) => item.id === last);
      const to = order.findIndex((item) => item.id === planId);
      if (from >= 0 && to >= 0) {
        const [start, end] = from < to ? [from, to] : [to, from];
        setPlanSelectionValue(order.slice(start, end + 1).filter((item) => item.ok).map((item) => item.id), value);
        planLastClickedRef.current = planId;
        return;
      }
    }
    planLastClickedRef.current = planId;
    planDragRef.current = { value };
    setPlanSelectionValue([planId], value);
  }, [setPlanSelectionValue]);
  const planSelectionMouseEnter = useCallback((event: React.MouseEvent, planId: string) => {
    const drag = planDragRef.current;
    if (!drag) return;
    if ((event.buttons & 1) === 0) { planDragRef.current = null; return; }
    if (!planOrderRef.current.some((item) => item.id === planId && item.ok)) return;
    setPlanSelectionValue([planId], drag.value);
  }, [setPlanSelectionValue]);
  useEffect(() => {
    const stop = () => { planDragRef.current = null; };
    window.addEventListener("mouseup", stop, true);
    return () => window.removeEventListener("mouseup", stop, true);
  }, []);

  const toggleAllPlanSelections = useCallback(() => {
    setSelectedPlanIds(allSelectablePlansSelected ? new Set() : new Set(selectablePlans.map((plan) => plan.id)));
    setGroupPreview(null);
  }, [allSelectablePlansSelected, selectablePlans]);

  const previewDingTalkGroupMessage = useCallback(async () => {
    if (!canManageInventory || !groupSelectionReady || groupMessageLoading) return;
    setGroupMessageLoading(true);
    try {
      const preview = await requestDingTalkGroupMessage("preview", [...selectedPlanIds]);
      setGroupPreview(preview);
    } catch (requestError) {
      setSyncFeedback({
        tone: "error",
        title: "备货群消息预览失败",
        message: requestError instanceof Error ? requestError.message : "请检查采购、工厂和钉钉设置后重试",
      });
    } finally {
      setGroupMessageLoading(false);
    }
  }, [canManageInventory, groupMessageLoading, groupSelectionReady, selectedPlanIds]);

  const sendDingTalkGroupMessage = useCallback(async () => {
    if (!canManageInventory || !groupPreview || groupMessageLoading) return;
    setGroupMessageLoading(true);
    try {
      const result = await requestDingTalkGroupMessage("send", groupPreview.planIds, groupPreview.previewToken);
      setSyncFeedback({
        tone: "success",
        title: result.status === "already_delivered" ? "该批备货消息已发送" : "备货消息已发送到钉钉群",
        message: `${result.targetGroupName} · ${result.planCount} 条计划 · 已提醒 ${result.buyerNames.join("、")}`,
      });
      setGroupPreview(null);
      setSelectedPlanIds(new Set());
      await refreshActiveInventoryTab();
    } catch (requestError) {
      setSyncFeedback({
        tone: "error",
        title: "备货群消息发送失败",
        message: requestError instanceof Error ? requestError.message : "发送结果不明确，请勿重复发送并联系管理员核对",
      });
    } finally {
      setGroupMessageLoading(false);
    }
  }, [canManageInventory, groupMessageLoading, groupPreview, refreshActiveInventoryTab]);

  const openProcurementWorkItem = useCallback((plan: ReplenishmentPlanItem) => {
    const expectedArrivalDate = addCalendarDays(shanghaiIsoToday(), 7);
    setWorkItemDraft({
      kind: "procurement",
      label: `${plan.productName} · ${plan.warehouse} · ${formatCount(plan.plannedQuantity)} 件`,
      planId: plan.id,
      owner: currentUser?.email ?? "",
      dueDate: expectedArrivalDate,
      expectedArrivalDate,
      planType: "daily",
      cleanupStrategy: "review",
      expectedConsumptionDays: 30,
      notes: "",
    });
  }, [currentUser?.email]);

  const openCleanupWorkItem = useCallback((item: InventoryAgeItem) => {
    setWorkItemDraft({
      kind: "stale_cleanup",
      label: `${item.productName} · ${item.warehouse}`,
      inventoryKey: item.key,
      owner: currentUser?.email ?? "",
      dueDate: addCalendarDays(shanghaiIsoToday(), 14),
      expectedArrivalDate: "",
      planType: "daily",
      cleanupStrategy: item.status === "stagnant" ? "promotion" : "review",
      expectedConsumptionDays: 30,
      notes: "",
    });
  }, [currentUser?.email]);

  const submitInventoryWorkItem = useCallback(async () => {
    if (!workItemDraft || workItemSaving || !canManageInventory) return;
    setWorkItemSaving(true);
    try {
      const response = await fetch("/api/inventory/work-items", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(workItemDraft),
      });
      const payload = await response.json().catch(() => null) as { ok?: boolean; created?: boolean; message?: string; task?: { title?: string } } | null;
      if (!response.ok || !payload?.ok) throw new Error(payload?.message || `创建执行事项失败（${response.status}）`);
      setSyncFeedback({
        tone: "success",
        title: payload.created ? "执行事项已创建" : "已有未完成执行事项",
        message: payload.task?.title || workItemDraft.label,
      });
      setWorkItemDraft(null);
    } catch (requestError) {
      setSyncFeedback({ tone: "error", title: "创建执行事项失败", message: requestError instanceof Error ? requestError.message : "请稍后重试" });
    } finally {
      setWorkItemSaving(false);
    }
  }, [canManageInventory, workItemDraft, workItemSaving]);

  const askInventoryAi = useCallback((intent: "analyze" | "explain" | "export") => {
    const viewLabel = activeTab === "overview" ? "库存总览" : activeTab === "age" ? "库龄分析" : activeTab === "plan" ? "备货计划" : activeTab === "stale" ? "滞销清理" : "京东入仓监控";
    const summarizeSelections = (values: string[]) => values.length > 0
      ? `${values.slice(0, 5).join("、")}${values.length > 5 ? `等 ${values.length} 项` : ""}`
      : "全部";
    const filterContext = `公共筛选=货品${filters.productQuery.trim() ? `“${filters.productQuery.trim()}”` : "全部"}；仓库=${summarizeSelections(filters.warehouses)}；品牌=${summarizeSelections(filters.brands)}；品类=${summarizeSelections(filters.categories)}`;
    const context = activeTab === "overview" && overview
      ? `库存快照=${overview.sync.inventoryAsOf ?? "未知"}；销售范围=${overview.sync.salesWindowStart ?? "未知"}至${overview.sync.salesThrough ?? "未知"}；SKU×仓库=${overview.metrics.skuWarehouseCount}；可用库存=${overview.metrics.totalAvailableQuantity}；销量匹配率=${formatRate(overview.metrics.salesDemandMatchRate)}；数据质量=${overview.quality.status}；质量问题=${overview.quality.issues.map((issue) => issue.message).join("、") || "无"}`
      : (activeTab === "age" || activeTab === "stale") && ageAnalysis
        ? `库存快照=${ageAnalysis.sync.inventoryAsOf ?? "未知"}；SKU×仓库=${ageAnalysis.metrics.skuWarehouseCount}；90天以上=${ageAnalysis.metrics.aged90Count}；滞销项=${ageAnalysis.metrics.stagnantCount}；缺库龄项=${ageAnalysis.coverage.unagedStockCount}`
        : activeTab === "inbound" && inboundMonitor
          ? `库存快照=${inboundMonitor.sync.inventoryAsOf ?? "未知"}；销售截至=${inboundMonitor.sync.salesThrough ?? "未知"}；京东入仓SKU×仓库=${inboundMonitor.metrics.itemCount}；可用库存=${inboundMonitor.metrics.availableQuantity}；30日计算周转=${inboundMonitor.metrics.turnoverDays ?? "未知"}天；销量匹配率=${formatRate(inboundMonitor.metrics.salesMatchRate)}；原生对账能力=${inboundMonitor.scope.nativeComparisonAvailable ? "已接入" : "未接入"}`
          : activeTab === "overview" || activeTab === "plan"
            ? "销量范围=最新销售截止日向前30个自然日"
            : `统计周期=${customStartDate}至${customEndDate}`;
    const request = intent === "analyze"
      ? "请分析本页最重要的库存风险、优先级和可执行动作，并明确数据缺口。"
      : intent === "explain"
        ? "请解释本页指标口径、彼此关系、适用边界，以及哪些数字不能直接用于决策。"
        : "请使用中央只读工具重新核验可获得的数据，并生成一个有界 CSV 表格产物；无法导出的字段请明确说明，不要估算。";
    onAskAi(`当前页面：库存管理 / ${viewLabel}\n页面上下文：${filterContext}；${context}\n要求：${request}\n必须遵守：刷刷仓排除；金额为人民币；销量口径需明确；低可信或缺少原生口径时不得输出精确执行结论。`);
  }, [activeTab, ageAnalysis, customEndDate, customStartDate, filters.brands, filters.categories, filters.productQuery, filters.warehouses, inboundMonitor, onAskAi, overview]);

  const sharedFilterOptions = useMemo<InventorySharedFilterOptions>(() => {
    const unique = (values: string[]) => [...new Set(values.filter(Boolean))].sort((left, right) => left.localeCompare(right, "zh-CN"));
    return {
      warehouses: unique([
        ...(overviewResponse?.filters.warehouses ?? []),
        ...(ageAnalysis?.filters.warehouses ?? []),
        ...(inboundMonitor?.filters.warehouses ?? []),
      ]),
      brands: unique([
        ...(overviewResponse?.filters.brands ?? []),
        ...(ageAnalysis?.filters.brands ?? []),
        ...(inboundMonitor?.filters.brands ?? []),
      ]),
      categories: unique([
        ...(overviewResponse?.filters.categories ?? []),
        ...(ageAnalysis?.filters.categories ?? []),
        ...(inboundMonitor?.filters.categories ?? []),
      ]),
      suppliers: unique(inboundMonitor?.filters.suppliers ?? []),
      ageBuckets: ageAnalysis?.filters.ageBuckets ?? [],
    };
  }, [ageAnalysis, inboundMonitor, overviewResponse]);
  const planRowsSource = overview?.plans;
  useEffect(() => {
    planOrderRef.current = (planRowsSource ?? []).map((plan) => ({
      id: plan.id,
      ok: selectablePlanIds.has(plan.id) && !(planActionId === plan.id || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading),
    }));
  }, [planRowsSource, selectablePlanIds, planActionId, batchDraftConfirmLoading, batchDingTalkLoading, batchDeleteLoading]);
  const planRows = useMemo(() => {
    if (!planRowsSource) return null;
    const planTypeChoices = mergeReplenishmentChoices(REPLENISHMENT_PLAN_TYPE_PRESETS, planFieldOptions?.planTypes ?? []);
    const buyerChoices = planFieldOptions?.buyers ?? [];
    return planRowsSource.map((plan) => {
              const selectable = selectablePlanIds.has(plan.id);
              const rowBusy = planActionId === plan.id || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading;
              const isDraftEditable = plan.status === "draft" && canManageInventory;
              const draftValues = isDraftEditable ? resolveDraftPlanFields(plan, planEdits[plan.id]) : null;
              const draftDirty = isDraftEditable && isDraftPlanDirty(plan, planEdits[plan.id]);
              const departmentOptions = draftValues && draftValues.department && !(REPLENISHMENT_DEPARTMENTS as readonly string[]).includes(draftValues.department)
                ? [draftValues.department, ...REPLENISHMENT_DEPARTMENTS]
                : REPLENISHMENT_DEPARTMENTS;
              return <tr key={plan.id} aria-selected={selectedPlanIds.has(plan.id) || undefined}>
                <td className="plan-selection-cell" onMouseDown={(event) => planSelectionMouseDown(event, plan.id)} onMouseEnter={(event) => planSelectionMouseEnter(event, plan.id)}><input
                  type="checkbox"
                  aria-label={`选择 ${plan.productName}`}
                  checked={selectedPlanIds.has(plan.id)}
                  disabled={!selectable || rowBusy}
                  title={selectable ? (plan.status === "draft" ? "加入批量确认、提交钉钉或批量删除" : "加入批量钉钉操作或批量删除") : "只有草稿或已确认计划可批量操作"}
                  onChange={(event) => { if ((event.nativeEvent as MouseEvent).detail > 0) return; planLastClickedRef.current = plan.id; togglePlanSelection(plan.id); }}
                /></td>
                <td><div className="product-cell"><span className="product-thumb">{plan.productName.slice(0, 1) || "货"}</span><span><strong title={plan.productName}>{plan.productName}</strong><small title={`${plan.productCode} · ${plan.category || "未分类"}`}>{plan.productCode} · {plan.category || "未分类"}</small></span></div></td>
                <td><div className="inventory-number-cell"><strong>{plan.brand || "—"}</strong><small>{plan.supplier || "未映射供应商"}</small></div></td>
                <td>{plan.warehouse}</td>
                <td>{isDraftEditable && draftValues ? <div className="plan-inline-stack">
                  <InlinePlanChoiceInput
                    value={draftValues.buyer}
                    options={buyerChoices}
                    maxLength={200}
                    placeholder="填写采购"
                    blankLabel="请选择采购"
                    ariaLabel={`${plan.productName}采购`}
                    disabled={rowBusy}
                    onChange={(value) => updatePlanEdit(plan.id, { buyer: value })}
                  />
                  <input
                    className="plan-inline-input"
                    type="text"
                    list="plan-inline-operator-options"
                    maxLength={200}
                    disabled={rowBusy}
                    value={draftValues.operatorName}
                    onChange={(event) => updatePlanEdit(plan.id, { operatorName: event.target.value })}
                    placeholder="运营（多人用、分隔）"
                    aria-label={`${plan.productName}运营`}
                  />
                </div> : <div className="inventory-number-cell"><strong>{plan.buyer || "—"}</strong><small>运营 {plan.operatorName || "—"}</small></div>}</td>
                <td>{isDraftEditable && draftValues ? <div className="plan-inline-stack">
                  <InlinePlanChoiceInput
                    value={draftValues.planType}
                    options={planTypeChoices}
                    maxLength={100}
                    placeholder="填写类型"
                    blankLabel="请选择类型"
                    ariaLabel={`${plan.productName}类型`}
                    disabled={rowBusy}
                    onChange={(value) => updatePlanEdit(plan.id, { planType: value })}
                  />
                  <select
                    className="plan-inline-select"
                    aria-label={`${plan.productName}部门`}
                    disabled={rowBusy}
                    value={draftValues.department}
                    onChange={(event) => updatePlanEdit(plan.id, { department: event.target.value })}
                  >
                    {!draftValues.department && <option value="">请选择部门</option>}
                    {departmentOptions.map((department) => <option key={department} value={department}>{department}</option>)}
                  </select>
                </div> : <div className="inventory-number-cell"><strong>{plan.planType || "—"}</strong><small>{plan.department || "—"}</small></div>}</td>
                <td><div className="inventory-number-cell"><strong>{formatCount(plan.currentStockQuantity)}</strong><small>销量 {plan.sales30dQuantity === null ? "—" : formatCount(plan.sales30dQuantity)}</small></div></td>
                <td>{isDraftEditable && draftValues ? <div className="plan-inline-days"><input
                  type="number"
                  min={0}
                  max={3650}
                  step={0.1}
                  disabled={rowBusy}
                  value={draftValues.expectedConsumptionDays ?? ""}
                  onChange={(event) => {
                    const raw = event.target.value.trim();
                    if (!raw) { updatePlanEdit(plan.id, { expectedConsumptionDays: null }); return; }
                    const value = event.target.valueAsNumber;
                    if (Number.isFinite(value)) updatePlanEdit(plan.id, { expectedConsumptionDays: Math.max(0, Math.min(3650, Math.round(value * 10) / 10)) });
                  }}
                  placeholder="—"
                  aria-label={`${plan.productName}预计消耗周期`}
                /><span>天</span></div> : (plan.coverageDays === null ? "—" : `${plan.coverageDays.toFixed(1)} 天`)}</td>
                <td>{isDraftEditable && draftValues ? <input
                  className="plan-quantity-input"
                  type="number"
                  min={1}
                  max={10000000}
                  disabled={rowBusy}
                  value={draftValues.plannedQuantity}
                  onChange={(event) => updatePlanEdit(plan.id, { plannedQuantity: Math.max(1, Math.min(10000000, Math.trunc(Number(event.target.value) || 1))) })}
                  aria-label={`${plan.productName}计划数量`}
                /> : <strong>{formatCount(plan.plannedQuantity)}</strong>}<small className="cell-note">建议 {formatCount(plan.suggestedQuantity)}</small></td>
                <td className="arrival-col"><PlanArrivalCell plan={plan} arrival={getPlanArrival(plan)} failed={planArrivalsFailed} onOpen={setArrivalPlan} /></td>
                <td><div className="inventory-number-cell"><strong>{plan.orderDate || "—"}</strong><small>到货 {plan.expectedArrivalDate || "—"}</small></div></td>
                <td><div className="inventory-number-cell"><span className={`status status-${plan.status === "draft" ? "warning" : plan.status === "confirmed" ? "success" : "purple"}`}><Dot tone={plan.status === "draft" ? "orange" : plan.status === "confirmed" ? "green" : "purple"} />{planStatusLabel[plan.status]}</span><small>{plan.requiresInspection ? "需要验货" : "无需验货"}</small>{plan.submittedApproval && plan.status !== "completed" && <small>已随 {plan.submittedApproval} 提交审批，改了这里，审批单不会变</small>}{plan.dingTalkSync.status === "failed" && <small className="plan-sync-error">钉钉同步失败：{plan.dingTalkSync.error || "请稍后重试原备货计划"}</small>}</div></td>
                <td><div className="plan-row-actions">{canManageInventory ? <>
                  {plan.status === "draft" && <><button type="button" className={draftDirty ? "row-action primary-row-action" : "row-action"} disabled={rowBusy || !draftDirty} onClick={() => void saveDraftPlan(plan)}>保存草稿</button><button className="row-action primary-row-action" disabled={rowBusy} onClick={() => void updatePlanStatus(plan, "confirmed")}>确认并提交钉钉</button><button className="row-action" disabled={rowBusy} onClick={() => void updatePlanStatus(plan, "cancelled")}>取消</button></>}
                  {plan.status === "confirmed" && <>{plan.dingTalkSync.status === "synced" ? <><span className="plan-done">✓ 钉钉已提交</span><button className="row-action" title="把历史标记更新为运营管理系统，并回查现有记录" disabled={rowBusy} onClick={() => void syncPlanToDingTalk(plan)}>{planActionId === plan.id ? "更新中…" : "更新钉钉记录"}</button></> : <button className="row-action primary-row-action" title={plan.dingTalkSync.error || "提交到钉钉备货管理表"} disabled={rowBusy || plan.dingTalkSync.status === "syncing"} onClick={() => void syncPlanToDingTalk(plan)}>{planActionId === plan.id || plan.dingTalkSync.status === "syncing" ? "提交中…" : plan.dingTalkSync.status === "failed" ? "重试提交钉钉" : "提交钉钉"}</button>}<button className="row-action" disabled={rowBusy} onClick={() => openProcurementWorkItem(plan)}>生成采购任务</button><button className="row-action" disabled={rowBusy} onClick={() => void updatePlanStatus(plan, "completed")}>完成</button><button className="row-action" disabled={rowBusy} onClick={() => void updatePlanStatus(plan, "cancelled")}>取消</button></>}
                  {plan.status === "completed" && <><span className="plan-done">✓ 已完成</span>{plan.dingTalkSync.status === "synced" && <span className="plan-done">✓ 钉钉已提交</span>}</>}
                  {plan.status === "cancelled" && <span className="soft-text">已取消</span>}
                </> : <span className="soft-text">只读</span>}</div></td>
              </tr>;
            });
  }, [planRowsSource, planFieldOptions, selectablePlanIds, selectedPlanIds, planActionId, batchDraftConfirmLoading,
      batchDingTalkLoading, batchDeleteLoading, canManageInventory, planEdits, togglePlanSelection,
      planSelectionMouseDown, planSelectionMouseEnter, updatePlanEdit, saveDraftPlan,
      updatePlanStatus, syncPlanToDingTalk, openProcurementWorkItem, getPlanArrival, planArrivalsFailed]);
  const activeRegionKey = usesInventoryAgeAnalysis ? ageRequestKey : usesInboundMonitor ? inboundRequestKey : overviewRequestKey;
  const activeRegions = usesInventoryAgeAnalysis ? ageState : usesInboundMonitor ? inboundState : overviewState;
  const activeRegionErrors = regionErrors[activeRegionKey] ?? {};
  const summaryReady = activeRegions?.key === activeRegionKey && activeRegions.summary;
  const detailReady = activeRegions?.key === activeRegionKey && activeRegions.detail;
  const regionNotice = <InventoryRegionNotice summary={Boolean(summaryReady)} detail={Boolean(detailReady)} errors={activeRegionErrors} onRetry={section => {
    if (usesInventoryAgeAnalysis) void loadAgeAnalysis(activeTab === "stale" ? "stale" : "age", section);
    else if (usesInboundMonitor) void loadInboundMonitor(section);
    else void loadOverview(section);
  }} />;
  const sharedFilterBar = <Fragment key="inventory-shared-filters"><InventoryFilterBar
    activeTab={activeTab}
    scopeKey={JSON.stringify([principalKey, customStartDate, customEndDate])}
    filters={filters}
    options={sharedFilterOptions}
    updating={usesInventoryAgeAnalysis ? ageLoading : usesInboundMonitor ? inboundLoading : loading}
    extraFilterActive={usesInventoryAgeAnalysis ? Boolean(ageCard) : usesInboundMonitor && Boolean(inboundCard)}
    onResetExtra={() => { if (usesInventoryAgeAnalysis) setAgeCard(""); if (usesInboundMonitor) setInboundCard(""); }}
    onChange={updateFilters}
  /></Fragment>;

  const subnav = (
    <><div className="subnav inventory-subnav" role="tablist" aria-label="库存管理子版块">
      <button type="button" role="tab" aria-selected={activeTab === "overview"} className={activeTab === "overview" ? "active" : ""} onClick={() => onModuleViewChange("overview")}>库存总览</button>
      <button type="button" role="tab" aria-selected={activeTab === "age"} className={activeTab === "age" ? "active" : ""} onClick={() => onModuleViewChange("age")}>库龄分析</button>
      <button type="button" role="tab" aria-selected={activeTab === "plan"} className={activeTab === "plan" ? "active" : ""} onClick={() => onModuleViewChange("plan")}>备货计划</button>
      <button type="button" role="tab" aria-selected={activeTab === "stale"} className={activeTab === "stale" ? "active" : ""} onClick={() => onModuleViewChange("stale")}>滞销清理</button>
      <button type="button" role="tab" aria-selected={activeTab === "inbound"} className={activeTab === "inbound" ? "active" : ""} onMouseEnter={() => prepareInventorySubtab("inbound")} onFocus={() => prepareInventorySubtab("inbound")} onClick={() => onModuleViewChange("inbound")}>京东入仓监控</button>
      <button type="button" role="tab" aria-selected={activeTab === "tmall_warehouse"} className={activeTab === "tmall_warehouse" ? "active" : ""} onMouseEnter={() => prepareInventorySubtab("tmall_warehouse")} onFocus={() => prepareInventorySubtab("tmall_warehouse")} onClick={() => onModuleViewChange("tmall_warehouse")}>天猫入仓监控</button>
      <button type="button" role="tab" aria-selected={activeTab === "guangdong"} className={activeTab === "guangdong" ? "active" : ""} onMouseEnter={() => prepareInventorySubtab("guangdong")} onFocus={() => prepareInventorySubtab("guangdong")} onClick={() => onModuleViewChange("guangdong")}>广东入仓监控</button>
    </div></>
  );

  const planModal = planDraft && planDraftScope === `${principalKey}:${activeTab}` && <div className="modal-backdrop inventory-work-item-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !planSaving) setPlanDraft(null); }}>
        <form className="inventory-work-item-modal inventory-plan-create-modal" role="dialog" aria-modal="true" aria-labelledby="inventory-plan-create-title" onSubmit={(event) => { event.preventDefault(); void submitPlan(); }}>
          <header><div><h2 id="inventory-plan-create-title">创建备货计划</h2><p>库存来自所选入库库房，销量固定为货品近30天正向总销量；人工字段会随计划保存。</p></div><button type="button" aria-label="关闭" disabled={planSaving} onClick={() => setPlanDraft(null)}>×</button></header>
          <div className="inventory-work-item-fields inventory-plan-create-fields">
            <label><span className="required-field">货品编号</span><select required value={planDraft.productCode} onChange={(event) => { const candidate = planCandidates.find((item) => item.productCode === event.target.value); if (candidate) setPlanDraft((current) => planDraftFromCandidate(candidate, undefined, recallReplenishmentNames(readReplenishmentNameMemory(planNameMemoryIdentity), candidate.supplier, current ?? undefined))); }}>{planCandidates.map((candidate) => <option key={candidate.productCode} value={candidate.productCode}>{candidate.productCode}</option>)}</select></label>
            <label className="inventory-plan-name-field"><span>货品名称</span><input readOnly value={planDraft.productName} /></label>
            <label><span>品牌</span><input readOnly value={planDraft.brand || "—"} /></label>
            <label><span>供应商</span><input readOnly value={planDraft.supplier || "未映射供应商"} /></label>
            <PlanChoiceSelect key={`buyer-${planDraft.productCode}`} label="对应采购" value={planDraft.buyer} options={planFieldOptions?.buyers ?? []} maxLength={200} placeholder="填写采购负责人" blankLabel="请选择" onChange={(value) => setPlanDraft((current) => current ? { ...current, buyer: value } : current)} />
            <label><span className="required-field">入库库房</span><select required value={planDraft.warehouse} onChange={(event) => setPlanDraft((current) => {
              if (!current) return current;
              const option = current.warehouseOptions.find((item) => item.warehouse === event.target.value);
              if (!option) return current;
              const expectedConsumptionDays = current.sales30dQuantity !== null && current.sales30dQuantity > 0
                ? Math.min(3650, Math.round((Math.max(0, option.availableQuantity) / (current.sales30dQuantity / 30)) * 10) / 10)
                : null;
              return { ...current, warehouse: option.warehouse, key: option.key, currentStockQuantity: option.availableQuantity, suggestedQuantity: option.suggestedQuantity, unseenArrival: option.unseenArrival ?? null, plannedQuantity: Math.max(0, option.suggestedQuantity ?? 0), expectedConsumptionDays };
            })}><option value="" disabled>选择库房</option>{planDraft.warehouseOptions.map((option) => <option key={option.key} value={option.warehouse}>{option.warehouse}{option.inDraftPlan ? "（已有草稿）" : ""}</option>)}</select></label>
            <label><span>现有库存</span><input readOnly value={formatCount(planDraft.currentStockQuantity)} /></label>
            <label><span>近30天总销量</span><input readOnly value={planDraft.sales30dQuantity === null ? "—" : formatCount(planDraft.sales30dQuantity)} /></label>
            <label><span className="required-field">备货数量</span><input required type="number" min={1} max={10000000} value={planDraft.plannedQuantity} onChange={(event) => setPlanDraft((current) => current ? { ...current, plannedQuantity: Math.max(0, Math.min(10000000, Math.trunc(Number(event.target.value) || 0))) } : current)} /></label>
            <label><span>预计消耗周期(天)</span><div className="inventory-plan-unit-input"><input type="number" min={0} max={3650} step={0.1} value={planDraft.expectedConsumptionDays ?? ""} onChange={(event) => { const value = event.target.valueAsNumber; setPlanDraft((current) => current ? { ...current, expectedConsumptionDays: Number.isFinite(value) ? Math.max(0, Math.min(3650, Math.round(value * 10) / 10)) : null } : current); }} placeholder="可手工调整" /><em>天</em></div></label>
            <label><span>下单日期</span><input type="date" value={planDraft.orderDate} onChange={(event) => setPlanDraft((current) => current ? { ...current, orderDate: event.target.value } : current)} /></label>
            <PlanChoiceSelect label="备货类型" value={planDraft.planType} options={mergeReplenishmentChoices(REPLENISHMENT_PLAN_TYPE_PRESETS, planFieldOptions?.planTypes ?? [])} maxLength={100} placeholder="填写备货类型" onChange={(value) => setPlanDraft((current) => current ? { ...current, planType: value } : current)} />
            <PlanOperatorPicker key={`operator-${planDraft.productCode}`} value={planDraft.operatorName} options={planFieldOptions?.operators ?? []} onChange={(value) => setPlanDraft((current) => current ? { ...current, operatorName: value } : current)} />
            <label title="只列钉钉能唯一识别的部门"><span>部门</span><select value={planDraft.department} onChange={(event) => setPlanDraft((current) => current ? { ...current, department: event.target.value } : current)}>{REPLENISHMENT_DEPARTMENTS.map((department) => <option key={department} value={department}>{department}</option>)}</select></label>
            <label><span>预计到货日</span><input type="date" value={planDraft.expectedArrivalDate} onChange={(event) => setPlanDraft((current) => current ? { ...current, expectedArrivalDate: event.target.value } : current)} /></label>
            <label><span>状态</span><select value={planDraft.status} onChange={(event) => setPlanDraft((current) => current ? { ...current, status: event.target.value as ReplenishmentPlanDraft["status"] } : current)}><option value="draft">草稿</option><option value="confirmed">已确认</option></select></label>
            <label><span>是否验货</span><select value={planDraft.requiresInspection ? "yes" : "no"} onChange={(event) => setPlanDraft((current) => current ? { ...current, requiresInspection: event.target.value === "yes" } : current)}><option value="no">否</option><option value="yes">是</option></select></label>
            <label className="inventory-work-item-notes"><span>备注</span><textarea rows={3} maxLength={1000} value={planDraft.notes} onChange={(event) => setPlanDraft((current) => current ? { ...current, notes: event.target.value } : current)} /></label>
          </div>
          <footer><span>{planDraft.suggestedQuantity === null || planDraft.suggestedQuantity <= 0 ? "当前无精确系统建议，可填写人工备货量并保留审计。" : <>系统建议 {formatCount(planDraft.suggestedQuantity)} 件；可按实际采购情况调整。{planDraft.unseenArrival && <span className="stock-wait" style={{ marginTop: "4px" }}>{planDraft.unseenArrival.fullNote}</span>}</>}</span><div><button type="button" className="secondary-button" disabled={planSaving} onClick={() => setPlanDraft(null)}>取消</button><button type="submit" className="primary-button" disabled={planSaving || !planDraft.key || planDraft.plannedQuantity < 1}>{planSaving ? (planDraft.status === "confirmed" ? "正在确认并提交…" : "正在保存…") : (planDraft.status === "confirmed" ? "确认并提交钉钉" : "保存草稿")}</button></div></footer>
        </form>
      </div>;

  if (activeTab === "guangdong") return <>{subnav}<Suspense fallback={<ModuleLoadingState title="正在加载广东入仓监控">正在按需载入广东入仓监控工作台…</ModuleLoadingState>}><GuangdongInventoryView identity={currentUser} key={principalKey} canManage={currentUser?.role === "operator" || currentUser?.role === "admin"} filters={filters} onFiltersChange={updateFilters} onAskAi={onAskAi} onCreatePlan={openGuangdongPlan} planActionId={planActionId} planSaving={planSaving} refreshKey={guangdongRefresh} /></Suspense>{syncFeedback && <div className={`sync-feedback ${syncFeedback.tone}`} role="status"><strong>{syncFeedback.title}</strong><p>{syncFeedback.message}</p></div>}{planModal}</>;
  if (activeTab === "inbound" && jdLocation.workspace === "import") return <>{subnav}<section className="panel data-state" role="status">正在转到数据导入运行记录…</section></>;
  if (activeTab === "inbound") return <>{subnav}<Suspense fallback={<ModuleLoadingState title="正在加载京东入仓监控">正在按需载入京东入仓监控工作台…</ModuleLoadingState>}><JdLogisticsCwarehouseView key={principalKey} currentUser={currentUser} /></Suspense></>;
  if (activeTab === "tmall_warehouse") return <>{subnav}<Suspense fallback={<ModuleLoadingState title="正在加载天猫入仓监控">正在按需载入天猫入仓监控工作台…</ModuleLoadingState>}><TmallWarehouseView key={principalKey} currentUser={currentUser} /></Suspense></>;

  const activeInventoryHasData = usesInventoryAgeAnalysis ? ageAnalysis?.hasInventory : usesInboundMonitor ? inboundMonitor?.hasInventory : overview?.hasInventory;
  const activeInventoryAsOf = usesInventoryAgeAnalysis ? ageAnalysis?.sync.inventoryAsOf : usesInboundMonitor ? inboundMonitor?.sync.inventoryAsOf : overview?.sync.inventoryAsOf;

  const syncBar = (
    <section className="inventory-sync-bar">
      <button type="button" className="row-action" onClick={() => void refreshActiveInventoryTab()} disabled={usesInventoryAgeAnalysis ? ageLoading : usesInboundMonitor ? inboundLoading : loading}>刷新数据</button>
      {(usesInventoryAgeAnalysis ? ageLoading : usesInboundMonitor ? inboundLoading : loading) && <span role="status">正在读取当前范围；同范围保留上次结果</span>}
      <div className="inventory-sync-title">
        <span className={`sync-pulse ${usesInventoryOverview && overview?.sync.inventoryStale ? "stale" : activeInventoryHasData ? "ready" : ""}`} aria-hidden="true" />
        <div><strong>{usesInventoryAgeAnalysis
          ? activeInventoryHasData ? "库龄与动销数据已同步" : "等待首次库龄库存同步"
          : usesInboundMonitor ? activeInventoryHasData ? "京东入仓库存监控已就绪" : "等待包含京东 RDC / DC 的库存快照"
          : overview?.hasInventory ? overview.sync.salesThrough ? "库存与近30天销量已联动" : "库存已同步，近30天暂无销售数据" : "等待首次库存同步"}</strong><small>{usesInventoryAgeAnalysis
            ? activeInventoryHasData ? `库存快照 ${activeInventoryAsOf ?? "—"} · ${ageAnalysis?.sync.hasAgeSales ? "包含前 7 天与前 30 天销量" : "当前报表未提供销量列"}` : "上传包含库龄字段的分仓库存报表后生成库龄与滞销分析"
            : usesInboundMonitor ? activeInventoryHasData ? `京东入仓快照 ${activeInventoryAsOf ?? "—"} · 销售截至 ${inboundMonitor?.sync.salesThrough ?? "暂无"}` : "同步包含京东 RDC / DC 仓库的库存报表后生成监控"
            : overview?.hasInventory ? `近30天正向销量 ${overview.sync.salesWindowStart ?? "暂无"} 至 ${overview.sync.salesThrough ?? "暂无"} · 库存快照 ${overview.sync.inventoryAsOf}` : "上传分仓库存报表后，按最新销售截止日计算近30天库存健康与备货建议"}</small></div>
      </div>
      <div className="inventory-source-status" aria-label="库存数据源状态">
        {usesInventoryOverview && (overview?.sources ?? []).map((source) => <span className={`source-status source-status-${source.status}`} key={source.key}><Dot tone={source.status === "ready" ? "green" : source.status === "stale" ? "orange" : "gray"} />{source.label}<small>{source.status === "ready" ? "已同步" : source.status === "stale" ? "待更新" : "未接入"}</small></span>)}
      </div>
      <div className="inventory-ai-actions" aria-label="库存上下文 AI"><button type="button" className="row-action" onClick={() => askInventoryAi("analyze")}>问问 AI 助理 · 分析</button><button type="button" className="row-action" onClick={() => askInventoryAi("explain")}>指标解读</button><button type="button" className="row-action" onClick={() => askInventoryAi("export")}>导出表格</button></div>
      {canSyncInventory ? <>
        <label className="inventory-snapshot-input"><span>快照日期</span><input type="date" value={snapshotDate} onChange={(event) => setSnapshotDate(event.target.value)} disabled={syncing} /></label>
        <input ref={syncInputRef} className="file-input-hidden" type="file" accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" onChange={(event) => void syncInventory(event.currentTarget.files?.[0])} />
        <button type="button" className="primary-button inventory-sync-button" disabled={syncing} onClick={() => syncInputRef.current?.click()}>{syncing ? `${syncProgress}%` : "↻ 同步库存"}</button>
      </> : <span className="soft-tag">仅管理员可同步库存；运营可维护执行计划</span>}
      {syncing && <div className="inventory-sync-progress" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={syncProgress} aria-label={syncStage}><span style={{ width: `${syncProgress}%` }} /><small>{syncStage}</small></div>}
    </section>
  );

  const feedback = syncFeedback && <section className={`inventory-feedback inventory-feedback-${syncFeedback.tone}`} role={syncFeedback.tone === "error" ? "alert" : "status"}><span>{syncFeedback.tone === "success" ? "✓" : syncFeedback.tone === "warning" ? "!" : "×"}</span><div><strong>{syncFeedback.title}</strong><p>{syncFeedback.message}</p></div></section>;
  const refreshError = usesInventoryOverview && error && overview && <section className="inventory-feedback inventory-feedback-error" role="alert"><span>!</span><div><strong>最新数据刷新失败</strong><p>{error}</p></div><button className="row-action" onClick={() => setRetryKey((key) => key + 1)}>重试</button></section>;
  const ageRefreshError = usesInventoryAgeAnalysis && ageError && ageAnalysis && <section className="inventory-feedback inventory-feedback-error" role="alert"><span>!</span><div><strong>库龄数据刷新失败</strong><p>{ageError}；当前仍显示上一次成功结果。</p></div><button className="row-action" onClick={() => setAgeRetryKey((key) => key + 1)}>重试</button></section>;
  const inboundRefreshError = usesInboundMonitor && inboundError && inboundMonitor && <section className="inventory-feedback inventory-feedback-error" role="alert"><span>!</span><div><strong>京东入仓监控刷新失败</strong><p>{inboundError}；当前仍显示上一次成功结果。</p></div><button className="row-action" onClick={() => setInboundRetryKey((key) => key + 1)}>重试</button></section>;

  const viewOwner = JSON.stringify([activeTab, principalKey, customStartDate, customEndDate]);
  const viewPending = (usesInventoryAgeAnalysis ? ageLoading : usesInboundMonitor ? inboundLoading : loading) || !summaryReady || !detailReady;
  const viewComplete = Boolean((usesInventoryAgeAnalysis ? ageAnalysis : usesInboundMonitor ? inboundMonitor : overview) && summaryReady && detailReady);
  const viewError = Boolean((usesInventoryAgeAnalysis ? ageError : usesInboundMonitor ? inboundError : error) || Object.values(activeRegionErrors).some(Boolean));
  const withInventoryContent = (content: ReactNode, overlays?: ReactNode) => <>{subnav}<StableReadContent owner={viewOwner} identity={currentUser}
    pending={viewPending} complete={viewComplete} error={viewError} notice={false} preserveViewport={false} preserveBlockHeight>{syncBar}</StableReadContent>
    {feedback}{sharedFilterBar}<StableReadContent owner={viewOwner} identity={currentUser} pending={viewPending}
      complete={viewComplete} error={viewError}>{regionNotice}{refreshError}{ageRefreshError}{inboundRefreshError}{content}</StableReadContent>{overlays}</>;

  if (usesInventoryAgeAnalysis && !ageAnalysis) {
    if (!ageLoading && (ageError || Object.values(activeRegionErrors).some(Boolean))) {
      return withInventoryContent(<section className="panel data-state inventory-data-state data-state-error" role="alert"><span className="state-symbol">!</span><strong>库龄数据加载失败</strong><p>{ageError || "请重试未就绪区域。"}</p><button className="secondary-button" onClick={() => setAgeRetryKey((key) => key + 1)}>重新加载</button></section>);
    }
    return withInventoryContent(<DashboardGridSkeleton title="正在汇总库龄与动销数据" note="正在读取最新库存快照中的库龄、前 7 天与前 30 天销量…" kpiCount={4} tableRows={6} showChart />);
  }

  if (usesInventoryAgeAnalysis && ageAnalysis && !ageAnalysis.hasInventory) {
    return withInventoryContent(<section className="panel data-state inventory-data-state inventory-empty-state"><span className="state-symbol">龄</span><strong>还没有可分析的库存快照</strong><p>请同步包含库龄字段的库存报表后再查看库龄分析和滞销清理。</p>{canSyncInventory && <button className="primary-button" onClick={() => syncInputRef.current?.click()}>选择库存报表</button>}</section>);
  }

  if (usesInboundMonitor && !inboundMonitor) {
    if (!inboundLoading && (inboundError || Object.values(activeRegionErrors).some(Boolean))) {
      return withInventoryContent(<section className="panel data-state inventory-data-state data-state-error" role="alert"><span className="state-symbol">!</span><strong>京东入仓监控加载失败</strong><p>{inboundError || "请重试未就绪区域。"}</p><button className="secondary-button" onClick={() => setInboundRetryKey((key) => key + 1)}>重新加载</button></section>);
    }
    return withInventoryContent(<DashboardGridSkeleton title="正在汇总京东入仓库存" note="正在关联 RDC / DC 库存、供应商和近 7/30/90 日正向出库…" kpiCount={4} tableRows={6} showChart={false} />);
  }

  if (usesInboundMonitor && inboundMonitor && !inboundMonitor.hasInventory) {
    return withInventoryContent(<section className="panel data-state inventory-data-state inventory-empty-state"><span className="state-symbol">仓</span><strong>暂无京东入仓库存</strong><p>当前快照中没有京东 RDC / DC 或可识别的京东区域平台仓。请核对仓名规则并同步最新库存。</p>{canSyncInventory && <button className="primary-button" onClick={() => syncInputRef.current?.click()}>选择库存报表</button>}</section>);
  }

  if (usesInventoryOverview && loading && !overview) {
    return withInventoryContent(<DashboardGridSkeleton title="正在同步库存健康数据" note="汇总与分布将优先到达，明细大表随后独立补齐…" kpiCount={4} tableRows={6} showChart />);
  }

  if (usesInventoryOverview && !overview) {
    return withInventoryContent(<section className="panel data-state inventory-data-state data-state-error" role="alert"><span className="state-symbol">!</span><strong>库存数据加载失败</strong><p>{error || "暂时无法读取库存数据"}</p><button className="secondary-button" onClick={() => setRetryKey((key) => key + 1)}>重新加载</button></section>);
  }

  if (usesInventoryOverview && overview && !overview.hasInventory) {
    return withInventoryContent(<section className="panel data-state inventory-data-state inventory-empty-state"><span className="state-symbol">库</span><strong>还没有库存快照</strong><p>请上传吉客云“分仓库存查询” .xlsx 报表。系统会保留批次、自动读取实盘库存与成本，并联动销售生成备货建议。</p>{canSyncInventory && <button className="primary-button" onClick={() => syncInputRef.current?.click()}>选择库存报表</button>}</section>);
  }

  const totalHealth = Math.max(1, overview ? overview.health.noStock + overview.health.urgent
    + overview.health.warning + overview.health.stale + overview.health.slow + overview.health.healthy : 0);

  const cleanupItems = (ageAnalysis?.items ?? []).filter((item) => item.status === "stagnant" || item.status === "slow" || item.status === "aged");
  const ageDistribution = ageAnalysis?.fineDistribution ?? [];
  const hasKnownAgeDistribution = ageDistribution.some((bucket) => bucket.quantity > 0);

  return withInventoryContent(
    <>
      {activeTab === "overview" && overview ? <>
        <SectionOutline
          ariaLabel="库存总览板块大纲"
          items={[
            { id: "inv-sec-diagnosis", label: "健康分布与补货建议", status: activeRegionErrors.summary ? "error" : summaryReady ? "ready" : "loading" },
            { id: "inv-sec-detail", label: "库存健康明细（近30天）", status: activeRegionErrors.detail ? "error" : detailReady ? "ready" : "loading" },
          ]}
        />
        {!summaryReady && !activeRegionErrors.summary && <SectionKpiSkeleton count={4} title="正在汇总库存健康分布与补货建议…" />}
        <section id="inv-sec-diagnosis" hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="inventory-diagnosis-grid ui-reveal-section">
          <article className="panel inventory-health-panel">
            <SectionHeader title="库存健康分布" note="仅统计京东仓、天猫仓、广东仓、自营仓" />
            <div className={`health-stack${hoveredHealthStatus ? " has-hover" : ""}`} aria-label="库存健康状态分布" onPointerLeave={() => setHoveredHealthStatus(null)}>
              {([
                ["no_stock", overview.health.noStock], ["urgent", overview.health.urgent], ["warning", overview.health.warning],
                ["stale", overview.health.stale], ["slow", overview.health.slow], ["healthy", overview.health.healthy],
              ] as [InventoryHealthStatus, number][]).map(([status, count], index) => count > 0 && (
                <i
                  className={`health-${status}${hoveredHealthStatus === status ? " is-hovered" : ""}`}
                  style={{ width: `${count / totalHealth * 100}%`, animationDelay: `${index * 45}ms` }}
                  title={`${inventoryStatusMeta[status].label} ${count}（占比 ${((count / totalHealth) * 100).toFixed(1)}%，点击筛选）`}
                  onPointerEnter={() => setHoveredHealthStatus(status)}
                  onClick={() => updateFilters({ ...filters, healthStatuses: toggleFilterGroup(filters.healthStatuses, [status]) })}
                  key={status}
                />
              ))}
            </div>
            <div className="health-legend" onPointerLeave={() => setHoveredHealthStatus(null)}>
              {([
                ["no_stock", overview.health.noStock], ["urgent", overview.health.urgent], ["warning", overview.health.warning],
                ["stale", overview.health.stale], ["slow", overview.health.slow], ["healthy", overview.health.healthy],
              ] as [InventoryHealthStatus, number][]).map(([status, count]) => {
                const isHovered = hoveredHealthStatus === status;
                const isDim = hoveredHealthStatus !== null && !isHovered;
                const isRiskPulse = count > 0 && (status === "no_stock" || status === "urgent");
                return (
                  <button
                    type="button"
                    className={isHovered ? "is-hovered" : isDim ? "is-dim" : undefined}
                    aria-pressed={filters.healthStatuses.length === 1 && filters.healthStatuses[0] === status}
                    onPointerEnter={() => setHoveredHealthStatus(status)}
                    onClick={() => updateFilters({ ...filters, healthStatuses: toggleFilterGroup(filters.healthStatuses, [status]) })}
                    key={status}
                  >
                    <span className={`health-swatch health-${status}${isRiskPulse ? " is-risk-pulse" : ""}`} />
                    <div><small>{inventoryStatusMeta[status].label}</small><strong>{formatCount(count)}</strong></div>
                  </button>
                );
              })}
            </div>
            <div className="inventory-health-note"><span>积压风险与低周转货值</span><strong>{formatCurrencyFromCents(overview.metrics.slowMovingValueCents)}</strong><small>低周转：库存周转大于 180 天；工厂代发仓不计入</small></div>
          </article>

          <article className="panel replenishment-opportunity-panel">
            <SectionHeader title="优先补货建议" note="已扣减库存、报表在途和备货计划" />
            <div className="replenishment-opportunity-list">
              {recommendations.slice(0, 5).map((item, index) => <div key={item.key}><span className={`opportunity-rank ${index < 3 ? `top-${index + 1}` : ""}`}>{index + 1}</span><div><strong title={item.productName}>{item.productName}</strong><small>{item.warehouse} · 可售 {item.coverageDays?.toFixed(1) ?? "—"} 天</small>{(item.suggestedQuantity ?? 0) > 0 && item.unseenArrival && <small className="stock-wait">{item.unseenArrival.fullNote}</small>}</div><em>+{formatCount(item.suggestedQuantity ?? 0)}</em></div>)}
              {recommendations.length === 0 && <div className="inventory-mini-empty">{!overview.controls.autoReplenishmentEnabled ? "系统设置已关闭自动补货建议" : overview.quality.recommendationsSuppressed ? "先修复数据质量或仓库映射，再生成补货建议" : "当前没有需要补货的货品"}</div>}
            </div>
            {(overview.manualReview?.total ?? 0) > 0 && <details className="replenishment-manual-review">
              <summary>另有 {formatCount(overview.manualReview!.total)} 个需人工判断</summary>
              <p>近 30 天有货不足 7 天、只卖出 1–3 件，依据太少，系统不给数量。</p>
              <ul>{overview.manualReview!.items.map((item) => <li key={item.key}><strong title={item.productName}>{item.productName}</strong><small>{item.warehouse} · 可用 {formatCount(item.availableQuantity)} · 近30天售出 {formatCount(item.sales30d ?? 0)}</small></li>)}</ul>
            </details>}
            <button className="inventory-plan-link" onClick={() => onModuleViewChange("plan")}>查看备货计划 <span>→</span></button>
          </article>
        </section>

        {!detailReady && !activeRegionErrors.detail && <SectionTableSkeleton rows={6} title="正在读取库存健康明细（近30天）" note="上方健康分布与补货建议已可交互，明细表独立加载中…" />}
        <section id="inv-sec-detail" hidden={!detailReady} style={detailReady ? undefined : { display: "none" }} className="panel table-panel inventory-mapping-panel inventory-health-thirty-day-panel ui-reveal-section">
          <div className="table-toolbar"><div><h2>库存健康明细（近30天）</h2><p>与“销量近30天”保持同一货品汇总口径和列布局，库存、销量、周转、在途及补货预警可直接横向核对</p></div><span className="soft-tag">展示 {formatCount(overview.mapping.samples.length)} 个货品</span><button type="button" className="row-action" disabled={overview.mapping.samples.length === 0} onClick={() => downloadInventoryCsv(`库存健康_近30天_${overview.sync.inventoryAsOf ?? "snapshot"}.csv`, inventoryThirtyDayCsvRows(overview.mapping.samples))}>导出当前明细 CSV</button></div>
          <InventoryThirtyDayTable samples={overview.mapping.samples} loading={loading} canManageInventory={canManageInventory} planActionId={planActionId} onCreatePlan={openPlanModal} />
        </section>
      </> : activeTab === "plan" && overview ? <>
        <section hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="inventory-kpi-grid inventory-plan-kpis data-refresh-region" aria-busy={loading}>
          <InventoryKpiCard selected={filters.planStatus === "draft"} onClick={() => updateFilters({ ...filters, planStatus: toggleSingleFilter(filters.planStatus, "draft", "") })} label="待确认草稿" value={`${formatCount(overview.planSummary.draftCount)} 项`} note="确认后进入执行队列" tone="orange" icon="草" />
          <InventoryKpiCard selected={filters.planStatus === "confirmed"} onClick={() => updateFilters({ ...filters, planStatus: toggleSingleFilter(filters.planStatus, "confirmed", "") })} label="已确认计划" value={`${formatCount(overview.planSummary.confirmedCount)} 项`} note="超期未到的不算在途" tone="blue" icon="确" />
          <InventoryKpiCard label="计划待回写量" value={`${formatCount(overview.planSummary.activeQuantity)} 件`} note="含完成后等待库存快照回写的数量" tone="purple" icon="途" />
          <InventoryKpiCard selected={filters.planStatus === "completed"} onClick={() => updateFilters({ ...filters, planStatus: toggleSingleFilter(filters.planStatus, "completed", "") })} label="已完成计划" value={`${formatCount(overview.planSummary.completedCount)} 项`} note="保留历史执行记录" tone="green" icon="完" />
        </section>

        {summaryReady && <InventoryPlanWorkflowPanel summary={overview.planSummary} />}

        {!detailReady && !activeRegionErrors.detail && <SectionTableSkeleton rows={5} title="正在读取备货计划列表" note="上方计划汇总指标已可用，列表明细独立加载中…" />}
        <section hidden={!detailReady} style={detailReady ? undefined : { display: "none" }} className="panel table-panel replenishment-plan-panel ui-reveal-section">
          <div className="table-toolbar">
            <div className="title-with-hint"><h2>备货计划</h2><HintBadge content="草稿可多选后一键确认并提交钉钉；已确认计划可批量重试钉钉表或发送群消息。" label="备货计划说明" /></div>
            <span className="soft-tag">本页 {overview.plansPagination.returned} / 共 {overview.plansPagination.total} 项</span>
            {canManageInventory && <span className="soft-text plan-selection-hint">可按住鼠标拖动或 Shift 连选</span>}
            <div className="inventory-toolbar-actions">
              {canManageInventory && <>
                <HoverTip content="下载标准 Excel 备货计划导入模板">
                  <a className="row-action" href="/api/inventory/replenishment/import" download>下载导入模板</a>
                </HoverTip>
                <input ref={planImportInputRef} type="file" accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" hidden onChange={(event) => void importReplenishmentPlans(event.target.files?.[0])} />
                <HoverTip content="上传填写好的备货计划 Excel 批量导入草稿">
                  <button type="button" className="row-action" disabled={planImporting || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading} onClick={() => planImportInputRef.current?.click()}>{planImporting ? "正在导入…" : "导入备货计划"}</button>
                </HoverTip>
                <HoverTip content="勾选待确认草稿后，一键确认数量并同步提交至钉钉多维表">
                  <button type="button" className="primary-button" disabled={selectedDraftPlans.length === 0 || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading || planImporting} onClick={() => void batchConfirmDraftPlans()}>{batchDraftConfirmLoading ? "正在确认并提交…" : `一键确认并提交钉钉（${selectedDraftPlans.length}）`}</button>
                </HoverTip>
                <HoverTip content="对勾选的已确认计划批量重试同步至钉钉多维表">
                  <button type="button" className="primary-button" disabled={selectedConfirmedPlans.length === 0 || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || groupMessageLoading || planImporting} onClick={() => void batchSyncPlansToDingTalk()}>{batchDingTalkLoading ? "正在批量提交…" : `批量提交钉钉表（${selectedConfirmedPlans.length}）`}</button>
                </HoverTip>
                <HoverTip content={groupSelectionReady ? "按采购与工厂汇总后发送钉钉群消息并 @ 对应采购" : "发送群消息要求全部所选计划均为已确认，且已填写对应采购和供应商"}>
                  <button type="button" className="primary-button plan-group-send-button" disabled={!groupSelectionReady || groupMessageLoading || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading || planImporting} onClick={() => void previewDingTalkGroupMessage()}>{groupMessageLoading && !groupPreview ? "正在核验钉钉…" : `发送钉钉群（${selectedConfirmedPlans.length}）`}</button>
                </HoverTip>
                <HoverTip content="批量删除（取消）勾选的草稿或已确认备货计划，移出列表并释放计划在途；不会删除钉钉记录">
                  <button type="button" className="row-action plan-batch-delete-button" disabled={selectedPlans.length === 0 || batchDeleteLoading || batchDraftConfirmLoading || batchDingTalkLoading || groupMessageLoading || planImporting} onClick={() => void batchDeletePlans()}>{batchDeleteLoading ? "正在删除…" : `批量删除（${selectedPlans.length}）`}</button>
                </HoverTip>
              </>}
              <button type="button" className="row-action" disabled={overview.plans.length === 0} onClick={() => {
                // 还在读就等一下；读失败时照常导出原有列，到货列写“没有读到”。
                if (!planArrivals.rowsFailed && (!planArrivals.ready || overview.plans.some((plan) => !getPlanArrival(plan)))) { window.alert("到货数还没读到，请稍后再导出"); return; }
                downloadInventoryCsv(`备货计划_${overview.sync.inventoryAsOf ?? "snapshot"}_第${overview.plansPagination.page}页.csv`, [["计划ID", "货品编号", "货品名称", "品牌", "分类", "供应商", "入库库房", "对应采购", "对应运营", "部门", "备货类型", "现有库存", "近30天销量", "预计消耗周期(天)", "系统建议", "备货数量", "下单日期", "预计到货日", "状态", "是否验货", "备注", "创建时间", "更新时间", ...PLAN_ARRIVAL_CSV_HEADERS], ...overview.plans.map((plan) => [plan.id, plan.productCode, plan.productName, plan.brand, plan.category, plan.supplier, plan.warehouse, plan.buyer, plan.operatorName, plan.department, plan.planType, plan.currentStockQuantity, plan.sales30dQuantity, plan.coverageDays, plan.suggestedQuantity, plan.plannedQuantity, plan.orderDate, plan.expectedArrivalDate, planStatusLabel[plan.status], plan.requiresInspection ? "是" : "否", plan.notes, plan.createdAt, plan.updatedAt, ...planArrivalCsvCells(plan, planArrivals.rowsFailed ? undefined : getPlanArrival(plan))])]);
              }}>导出当前页 CSV</button>
              <button className="secondary-button" onClick={() => onModuleViewChange("overview")}>返回库存明细</button>
            </div>
          </div>
          {canManageInventory && <datalist id="plan-inline-operator-options">{(planFieldOptions?.operators ?? []).map((name) => <option key={name} value={name} />)}</datalist>}
          <div className="data-table-wrap data-refresh-region" aria-busy={loading}><table className="data-table replenishment-plan-table with-arrivals"><thead><tr><th className="plan-selection-cell"><input type="checkbox" aria-label="全选本页草稿和已确认备货计划" checked={allSelectablePlansSelected} disabled={selectablePlans.length === 0 || batchDraftConfirmLoading || batchDingTalkLoading || batchDeleteLoading} onChange={toggleAllPlanSelections} /></th><th>货品</th><th>品牌 / 供应商</th><th>入库库房</th><th>采购 / 运营</th><th>类型 / 部门</th><th>库存 / 近30天销量</th><th>预计消耗周期</th><th>备货数量</th><th className="arrival-col"><PlanArrivalHead arrivals={planArrivals} canManage={canManageInventory} /></th><th>下单 / 到货</th><th>状态 / 验货</th><th>操作</th></tr></thead><tbody>
            {planRows}
            {overview.plans.length === 0 && <tr><td colSpan={13}><div className="table-state">{filters.planStatus !== "overdue" ? "暂无备货计划。请在“库存总览”中创建备货计划。" : planArrivals.summary && !planArrivals.summary.started ? "还没有核算过到货" : "没有超期未到的计划"}</div></td></tr>}
          </tbody></table></div>
          <footer className="jd-sku-pagination"><span>第 {overview.plansPagination.page} / {Math.max(1, overview.plansPagination.totalPages)} 页</span><div><button type="button" className="row-action" disabled={loading || overview.plansPagination.page <= 1} onClick={() => setPlanPage((value) => Math.max(1, value - 1))}>上一页</button><button type="button" className="row-action" disabled={loading || overview.plansPagination.page >= Math.max(1, overview.plansPagination.totalPages)} onClick={() => setPlanPage((value) => value + 1)}>下一页</button></div></footer>
        </section>

      </> : usesInboundMonitor && inboundMonitor ? <>
        <section hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="inventory-kpi-grid inbound-kpi-grid data-refresh-region" aria-busy={inboundLoading}>
          <InventoryKpiCard label="京东入仓库存" value={`${formatCount(inboundMonitor.metrics.availableQuantity)} 件`} note={`${formatCount(inboundMonitor.metrics.itemCount)} 个 SKU × 仓库 · ${formatCount(inboundMonitor.metrics.warehouseCount)} 个仓`} tone="blue" icon="仓" />
          <InventoryKpiCard label="固定成本货值" value={formatCurrencyFromCents(inboundMonitor.metrics.knownStockValueCents)} note={`成本覆盖 ${formatRate(inboundMonitor.metrics.costCoverageRate)} · 暂无供应价口径`} tone="purple" icon="值" />
          <InventoryKpiCard label="30日计算周转" value={inboundMonitor.metrics.turnoverDays === null ? "待匹配" : `${inboundMonitor.metrics.turnoverDays.toFixed(1)} 天`} note={`出库 ${formatCount(inboundMonitor.metrics.outbound30dQuantity)} 件 · 销量匹配 ${formatRate(inboundMonitor.metrics.salesMatchRate)}`} tone="green" icon="转" />
          <InventoryKpiCard selected={inboundCard === "stale"} onClick={() => setInboundCard(current => toggleSingleFilter(current, "stale", ""))} label="滞销 / 长库龄" value={`${formatCount(inboundMonitor.metrics.staleItemCount)} 项`} note={`${formatCurrencyFromCents(inboundMonitor.metrics.staleValueCents)} · 供应商缺口 ${formatCount(inboundMonitor.metrics.missingSupplierCount)}`} tone="orange" icon="险" />
        </section>
        <section className="inventory-feedback inventory-feedback-warning inbound-disclosure" role="status"><span>!</span><div><strong>口径边界</strong><p>{inboundMonitor.disclosures.join("；")}</p></div></section>
        <section hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="panel inbound-region-panel data-refresh-region" aria-busy={inboundLoading}><div className="table-toolbar"><div><h2>RDC / DC 区域概览</h2><p>库存、在途、固定成本货值和 30 日计算周转按入仓仓库拆分</p></div><span className="soft-tag">计算口径，非京东原生指标</span></div><div className="inbound-region-grid">{inboundMonitor.regions.map((region) => <article key={region.warehouse}><span>{region.warehouse}</span><strong>{formatCount(region.availableQuantity)} 件</strong><small>{formatCurrencyFromCents(region.knownStockValueCents)} · 在途 {formatCount(region.inTransitQuantity)}</small><div><em>30日出库 {formatCount(region.outbound30dQuantity)}</em><em>周转 {region.turnoverDays === null ? "—" : `${region.turnoverDays.toFixed(1)}天`}</em></div><small>销量匹配 {formatRate(region.salesMatchRate)}</small></article>)}</div></section>
        {summaryReady && <InventoryInboundActionPanel
          metrics={inboundMonitor.metrics}
          nativeComparisonAvailable={inboundMonitor.scope.nativeComparisonAvailable}
          onShowMissingSuppliers={() => updateFilters({ ...filters, suppliers: ["未映射供应商"] })}
          onOpenStale={() => {
            updateFilters({ ...filters, ageStatuses: ["stagnant", "slow", "aged"], staleAgeBuckets: [] });
            onModuleViewChange("stale");
          }}
        />}
        <section hidden={!detailReady} style={detailReady ? undefined : { display: "none" }} className="panel table-panel inbound-detail-panel data-refresh-region" aria-busy={inboundLoading}><div className="table-toolbar"><div><h2>京东入仓 SKU 明细</h2><p>7/30/90 日出库只统计正向销量；退款不计为出库</p></div><span className="soft-tag">显示 {formatCount(inboundMonitor.pagination.returned)} / {formatCount(inboundMonitor.pagination.total)}</span><button type="button" className="row-action" disabled={inboundMonitor.items.length === 0} onClick={() => downloadInventoryCsv(`京东入仓监控_${inboundMonitor.sync.inventoryAsOf ?? "snapshot"}_第${inboundMonitor.pagination.page}页.csv`, [["货品编码", "货品名称", "品类", "供应商", "RDC/DC", "可用库存", "在途", "7日出库", "30日出库", "90日出库", "计算周转天数", "库龄天数", "固定成本分", "库存货值分", "风险"], ...inboundMonitor.items.map((item) => [item.productCode, item.productName, item.category, item.supplier, item.warehouse, item.availableQuantity, item.inTransitQuantity, item.outbound7dQuantity, item.outbound30dQuantity, item.outbound90dQuantity, item.turnoverDays, item.inventoryAgeDays, item.unitCostCents, item.knownStockValueCents, inboundRiskMeta[item.risk].label])])}>导出当前页 CSV</button></div><div className="data-table-wrap"><table className="data-table inbound-detail-table"><thead><tr><th>货品</th><th>供应商</th><th>RDC / DC</th><th>库存 / 在途</th><th>7日出库</th><th>30日出库</th><th>90日出库</th><th>计算周转</th><th>库龄</th><th>固定成本 / 货值</th><th>风险</th></tr></thead><tbody>{inboundMonitor.items.map((item) => { const risk = inboundRiskMeta[item.risk]; return <tr key={item.key}><td><div className="product-cell inventory-product-cell"><span className="product-thumb">{item.productName.slice(0, 1) || "货"}</span><span><strong title={item.productName}>{item.productName}</strong><small>{item.productCode} · {item.category}</small></span></div></td><td>{item.supplier}<small className="cell-note">{item.supplier === "未映射供应商" ? "待补映射" : "ERP 货品档案"}</small></td><td>{item.warehouse}</td><td><strong>{formatCount(item.availableQuantity)}</strong><small className="cell-note">在途 {formatCount(item.inTransitQuantity)}</small></td><td>{item.outbound7dQuantity === null ? "—" : formatCount(item.outbound7dQuantity)}</td><td>{item.outbound30dQuantity === null ? "—" : formatCount(item.outbound30dQuantity)}</td><td>{item.outbound90dQuantity === null ? "—" : formatCount(item.outbound90dQuantity)}</td><td>{item.turnoverDays === null ? "—" : `${item.turnoverDays.toFixed(1)} 天`}</td><td>{item.inventoryAgeDays === null ? "—" : `${formatCount(item.inventoryAgeDays)} 天`}</td><td>{item.unitCostCents === null ? "—" : formatCurrencyFromCents(item.unitCostCents)}<small className="cell-note">货值 {formatCurrencyFromCents(item.knownStockValueCents)}</small></td><td><span className={`status status-${risk.tone}`}><Dot tone={risk.dot} />{risk.label}</span></td></tr>; })}{inboundMonitor.items.length === 0 && <tr><td colSpan={11}><div className="table-state">没有符合当前筛选条件的京东入仓库存。</div></td></tr>}</tbody></table></div><footer className="jd-sku-pagination"><span>第 {inboundMonitor.pagination.page} / {Math.max(1, inboundMonitor.pagination.totalPages)} 页</span><div><button type="button" className="row-action" disabled={inboundLoading || inboundMonitor.pagination.page <= 1} onClick={() => setInboundPage((value) => Math.max(1, value - 1))}>上一页</button><button type="button" className="row-action" disabled={inboundLoading || inboundMonitor.pagination.page >= Math.max(1, inboundMonitor.pagination.totalPages)} onClick={() => setInboundPage((value) => value + 1)}>下一页</button></div></footer></section>
      </> : <>
        {ageLoading && !ageAnalysis && <section className="panel data-state inventory-data-state" role="status"><span className="state-spinner" /><strong>正在汇总库龄与动销数据</strong><p>正在读取最新库存快照中的库龄、前 7 天与前 30 天销量…</p></section>}
        {!ageLoading && !ageError && ageAnalysis && !ageAnalysis.hasInventory && <section className="panel data-state inventory-data-state inventory-empty-state"><span className="state-symbol">龄</span><strong>还没有可分析的库存快照</strong><p>请同步包含库龄字段的库存报表后再查看库龄分析和滞销清理。</p></section>}
        {ageAnalysis?.hasInventory && activeTab === "age" && <>
          <section hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="inventory-kpi-grid age-kpi-grid data-refresh-region" aria-busy={ageLoading}><InventoryKpiCard label="库龄明细" value={`${formatCount(ageAnalysis.metrics.skuWarehouseCount)} 条`} note={`快照日期 ${ageAnalysis.sync.inventoryAsOf ?? "—"}`} tone="blue" icon="龄" /><InventoryKpiCard label={ageAnalysis.metrics.stockValueComplete ? "90天以上货值" : "已覆盖90天以上货值"} value={formatCurrencyFromCents(ageAnalysis.metrics.aged90ValueCents)} note={ageAnalysis.metrics.stockValueComplete ? `${formatCount(ageAnalysis.metrics.aged90Count)} 个 SKU × 仓库` : "缺少成本的库存未计入货值"} tone="orange" icon="90" /><InventoryKpiCard selected={ageCard === "stagnant"} onClick={() => setAgeCard(current => toggleSingleFilter(current, "stagnant", ""))} label="滞销清理" value={`${formatCount(ageAnalysis.metrics.stagnantCount)} 项`} note={ageAnalysis.sync.hasAgeSales ? "库龄≥90天且前30天销量为0" : "报表未提供前30天销量"} tone="purple" icon="清" /><InventoryKpiCard selected={ageCard === "zero_sales"} onClick={() => setAgeCard(current => toggleSingleFilter(current, "zero_sales", ""))} label="30天零销量" value={ageAnalysis.sync.hasAgeSales ? `${formatCount(ageAnalysis.metrics.zeroSalesCount)} 项` : "—"} note="仅统计有可用库存的商品" tone="green" icon="零" /></section>
          {ageAnalysis.coverage.unagedStockCount > 0 && <section className="inventory-feedback inventory-feedback-warning" role="status"><span>!</span><div><strong>部分库存缺少库龄</strong><p>{formatCount(ageAnalysis.coverage.unagedStockCount)} 个 SKU × 仓库、{formatCount(ageAnalysis.coverage.unagedQuantity)} 件库存未进入库龄区间占比。</p></div></section>}
          <section hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="panel inventory-age-distribution-panel data-refresh-region" aria-labelledby="inventory-age-distribution-title" aria-busy={ageLoading}>
            <div className="table-toolbar inventory-age-distribution-heading"><div className="title-with-hint"><h2 id="inventory-age-distribution-title">库龄分布图</h2><HintBadge content="库存数量按可用库存件数统计；库存金额按固定成本价 × 可用库存计算。" label="库龄分布图说明" /></div><div className="age-distribution-legend" aria-label="库龄分布图图例"><span><i className="quantity" />库存数量</span><span><i className="value" />库存金额</span></div></div>
            {!hasKnownAgeDistribution && <div className="inventory-age-distribution-empty" role="status"><strong>当前筛选范围没有已识别的库龄数量</strong><p>10 个库龄区间和成本金额口径已启用；请确认当前库龄快照已正确导入“库龄(天)”列。</p></div>}
            {hasKnownAgeDistribution && <InventoryAgeDistributionChart buckets={ageDistribution} stockValueComplete={ageAnalysis.metrics.stockValueComplete} />}
          </section>
          {summaryReady && <InventoryAgeSummaryPanel buckets={ageDistribution} stockValueComplete={ageAnalysis.metrics.stockValueComplete} selectedBuckets={filters.ageBuckets} onToggleBucket={toggleAgeBucket} />}
          <section hidden={!detailReady} style={detailReady ? undefined : { display: "none" }} className="panel table-panel inventory-age-table-panel data-refresh-region" aria-busy={ageLoading}>
            <div className="table-toolbar">
              <div className="title-with-hint"><h2>库龄分析明细</h2><HintBadge content={ageAnalysis.sync.hasAgeSales ? "库龄、前 7 天销量与前 30 天销量来自本次库龄报表。" : "当前报表未提供销量列，系统仅展示库龄风险。"} label="库龄分析明细说明" /></div>
              <span className="soft-tag">显示 {formatCount(ageAnalysis.items.length)} / {formatCount(ageAnalysis.pagination.total)}</span>
              <button type="button" className="row-action" disabled={ageAnalysis.items.length === 0} onClick={() => downloadInventoryCsv(`库龄分析_${ageAnalysis.sync.inventoryAsOf ?? "snapshot"}_第${ageAnalysis.pagination.page}页.csv`, [["货品编码", "货品名称", "品牌", "品类", "仓库类型", "仓库", "计入库存", "库龄分布", "库龄天数", "库存数", "库存金额（元）", "前7天销量", "前30天销量", "状态"], ...ageAnalysis.items.map((item) => [item.productCode, item.productName, item.brand, item.category, item.warehouseLabel, item.warehouse, item.includedInInventory ? "是" : "否", item.ageBucketLabel, item.inventoryAgeDays, item.availableQuantity, item.stockValueCents === null ? null : (item.stockValueCents / 100).toFixed(2), item.sales7dQuantity, item.sales30dQuantity, item.statusLabel])])}>导出当前页 CSV</button>
            </div>
            <div className="data-table-wrap"><table className="data-table inventory-age-table"><thead><tr><th>货品</th><th>品牌 / 品类</th><th>库存类型 / 仓库</th><th>库龄分布</th><th>库龄天数</th><th>库存数</th><th>库存金额</th><th>前7天销量</th><th>前30天销量</th><th>状态</th></tr></thead><tbody>{ageAnalysis.items.map((item) => {
              const meta = inventoryAgeStatusMeta[item.status];
              const tone = meta.tone === "danger" ? "red" : meta.tone === "warning" ? "orange" : meta.tone === "success" ? "green" : meta.tone;
              return <tr key={item.key}>
                <td><div className="product-cell inventory-product-cell"><span className="product-thumb">{item.productName.slice(0, 1) || "货"}</span><span><strong title={item.productName}>{item.productName}</strong><small>{item.productCode}{item.specification ? ` · ${item.specification}` : ""}</small></span></div></td>
                <td><div className="inventory-dimension-cell"><strong>{item.brand || "未设置品牌"}</strong><small>{item.category || "未分类"}</small></div></td>
                <td><div className="inventory-warehouse-cell"><span className={`warehouse-type warehouse-type-${item.warehouseType}`}>{item.warehouseLabel || inventoryWarehouseCategoryLabel(item.warehouseCategory)}</span><small>{item.warehouse} · {item.includedInInventory ? "计入库存" : "排除库存"}</small></div></td>
                <td><span className={`age-bucket-tag ${item.ageBucketKey ? "" : "unknown"}`}>{item.ageBucketLabel}</span></td>
                <td><strong>{item.inventoryAgeDays === null ? "—" : `${formatCount(item.inventoryAgeDays)} 天`}</strong></td>
                <td><strong>{formatCount(item.availableQuantity)}</strong></td>
                <td>{item.stockValueCents === null ? "—" : formatCurrencyFromCents(item.stockValueCents)}</td>
                <td>{item.sales7dQuantity === null ? "—" : formatCount(item.sales7dQuantity)}</td>
                <td>{item.sales30dQuantity === null ? "—" : formatCount(item.sales30dQuantity)}</td>
                <td><span className={`status status-${meta.tone}`} title={item.recommendation}><Dot tone={tone} />{item.statusLabel}</span></td>
              </tr>;
            })}{ageAnalysis.items.length === 0 && <tr><td colSpan={10}><div className="table-state">当前快照没有可展示的库龄记录。</div></td></tr>}</tbody></table></div>
          </section>
          <footer className="jd-sku-pagination"><span>第 {ageAnalysis.pagination.page} / {Math.max(1, ageAnalysis.pagination.totalPages)} 页</span><div><button type="button" className="row-action" disabled={ageLoading || ageAnalysis.pagination.page <= 1} onClick={() => setAgePage((value) => Math.max(1, value - 1))}>上一页</button><button type="button" className="row-action" disabled={ageLoading || ageAnalysis.pagination.page >= Math.max(1, ageAnalysis.pagination.totalPages)} onClick={() => setAgePage((value) => value + 1)}>下一页</button></div></footer>
        </>}
        {ageAnalysis?.hasInventory && activeTab === "stale" && <>
          <section hidden={!summaryReady} style={summaryReady ? undefined : { display: "none" }} className="inventory-kpi-grid age-kpi-grid data-refresh-region" aria-busy={ageLoading}><InventoryKpiCard selected={ageCard === "stagnant"} onClick={() => setAgeCard(current => toggleSingleFilter(current, "stagnant", ""))} label="优先清理项" value={`${formatCount(ageAnalysis.metrics.stagnantCount)} 项`} note="库龄≥90天且近30日无销量；按当前库龄区间统计" tone="orange" icon="清" /><InventoryKpiCard label={ageAnalysis.metrics.stockValueComplete ? "待处理货值" : "已覆盖待处理货值"} value={formatCurrencyFromCents(ageAnalysis.metrics.stagnantValueCents)} note={ageAnalysis.metrics.stockValueComplete ? "按固定成本价与可用库存计算；按当前库龄区间统计" : "缺少成本的库存未计入货值；按当前库龄区间统计"} tone="purple" icon="值" /><InventoryKpiCard selected={ageCard === "aged90"} onClick={() => setAgeCard(current => toggleSingleFilter(current, "aged90", ""))} label="高库龄商品" value={`${formatCount(ageAnalysis.metrics.aged90Count)} 项`} note="库龄超过90天且仍有可用库存；按当前库龄区间统计" tone="blue" icon="龄" /><InventoryKpiCard selected={ageCard === "zero_sales"} onClick={() => setAgeCard(current => toggleSingleFilter(current, "zero_sales", ""))} label="零销量库存" value={ageAnalysis.sync.hasAgeSales ? `${formatCount(ageAnalysis.metrics.zeroSalesCount)} 项` : "—"} note="前30天销量为0；按当前库龄区间统计" tone="green" icon="零" /></section>
          {summaryReady && <InventoryStalePlaybookPanel metrics={ageAnalysis.metrics} hasAgeSales={ageAnalysis.sync.hasAgeSales} />}
          <section hidden={!detailReady} style={detailReady ? undefined : { display: "none" }} className="panel table-panel stale-cleanup-panel data-refresh-region" aria-busy={ageLoading}>
            <div className="table-toolbar">
              <div className="title-with-hint"><h2>滞销清理清单</h2><HintBadge content={`创建清理事项后进入“运营事务”跟进；系统不会自动改库存或删除数据。${filters.staleAgeBuckets.length === 0 ? "默认仅列库龄 181 天以上（含 1 年以上）。" : ""}`} label="滞销清理清单说明" /></div>
              <span className="soft-tag">优先处理 {formatCount(ageAnalysis.metrics.cleanupCount)} 项</span>
              <button type="button" className="row-action" disabled={cleanupItems.length === 0} onClick={() => downloadInventoryCsv(`滞销清理_${ageAnalysis.sync.inventoryAsOf ?? "snapshot"}_第${ageAnalysis.pagination.page}页.csv`, [["货品编码", "货品名称", "品牌", "品类", "仓库类型", "仓库", "计入库存", "库龄天数", "前30天销量", "可用库存", "库存货值（元）", "清理策略", "清理建议", "风险状态"], ...cleanupItems.map((item) => {
                const strategy = getInventoryCleanupStrategy(item.status);
                return [item.productCode, item.productName, item.brand, item.category, item.warehouseLabel, item.warehouse, item.includedInInventory ? "是" : "否", item.inventoryAgeDays, item.sales30dQuantity, item.availableQuantity, item.stockValueCents === null ? null : (item.stockValueCents / 100).toFixed(2), strategy.label, item.recommendation, item.statusLabel];
              })])}>导出当前页 CSV</button>
            </div>
            <div className="data-table-wrap"><table className="data-table stale-cleanup-table"><thead><tr><th>货品</th><th>品牌 / 品类</th><th>库存类型 / 仓库</th><th>库龄</th><th>前30天销量</th><th>可用库存</th><th>库存货值</th><th>清理策略</th><th>清理建议</th><th>风险状态</th><th>执行</th></tr></thead><tbody>{cleanupItems.map((item) => {
              const meta = inventoryAgeStatusMeta[item.status];
              const tone = meta.tone === "danger" ? "red" : meta.tone === "warning" ? "orange" : meta.tone;
              const strategy = getInventoryCleanupStrategy(item.status);
              return <tr key={item.key}>
                <td><div className="product-cell inventory-product-cell"><span className="product-thumb">{item.productName.slice(0, 1) || "货"}</span><span><strong title={item.productName}>{item.productName}</strong><small>{item.productCode}</small></span></div></td>
                <td><div className="inventory-dimension-cell"><strong>{item.brand || "未设置品牌"}</strong><small>{item.category || "未分类"}</small></div></td>
                <td><div className="inventory-warehouse-cell"><span className={`warehouse-type warehouse-type-${item.warehouseType}`}>{item.warehouseLabel || inventoryWarehouseCategoryLabel(item.warehouseCategory)}</span><small>{item.warehouse} · {item.includedInInventory ? "计入库存" : "排除库存"}</small></div></td>
                <td>{item.inventoryAgeDays === null ? "—" : `${formatCount(item.inventoryAgeDays)} 天`}</td>
                <td>{item.sales30dQuantity === null ? "—" : formatCount(item.sales30dQuantity)}</td>
                <td>{formatCount(item.availableQuantity)}</td>
                <td>{item.stockValueCents === null ? "—" : formatCurrencyFromCents(item.stockValueCents)}</td>
                <td><div className="inventory-strategy-cell"><strong>{strategy.label}</strong><small>{strategy.note}</small></div></td>
                <td><span className="cleanup-recommendation">{item.recommendation}</span></td>
                <td><span className={`status status-${meta.tone}`}><Dot tone={tone} />{item.statusLabel}</span></td>
                <td>{canManageInventory ? <button className="row-action primary-row-action" onClick={() => openCleanupWorkItem(item)}>创建清理事项</button> : <span className="soft-text">只读</span>}</td>
              </tr>;
            })}{cleanupItems.length === 0 && <tr><td colSpan={11}><div className="table-state">当前没有需要优先清理的滞销或高库龄商品。</div></td></tr>}</tbody></table></div>
          </section>
          <footer className="jd-sku-pagination"><span>第 {ageAnalysis.pagination.page} / {Math.max(1, ageAnalysis.pagination.totalPages)} 页</span><div><button type="button" className="row-action" disabled={ageLoading || ageAnalysis.pagination.page <= 1} onClick={() => setAgePage((value) => Math.max(1, value - 1))}>上一页</button><button type="button" className="row-action" disabled={ageLoading || ageAnalysis.pagination.page >= Math.max(1, ageAnalysis.pagination.totalPages)} onClick={() => setAgePage((value) => value + 1)}>下一页</button></div></footer>
        </>}
      </>}
    </>, <>
      <Dialog open={Boolean(linkedPlan && activeTab === "plan")} onClose={() => { if (!linkedPlanBusy) closeLinkedPlan(); }}
        dialogId="inventory-linked-plan" ariaLabel="指定备货计划" className="inventory-work-item-modal">
        {linkedPlan && <form onSubmit={event => { event.preventDefault(); void saveLinkedPlan(); }}>
          <header><div><small>{planStatusLabel[linkedPlan.status]}</small><h2>{linkedPlan.productName}</h2>
            <p>{linkedPlan.productCode} · {linkedPlan.warehouse}</p></div>
            <button type="button" aria-label="关闭备货计划" disabled={linkedPlanBusy} onClick={closeLinkedPlan}>×</button></header>
          <div className="inventory-work-item-fields">
            <label><span>计划ID</span><input readOnly value={linkedPlan.id} /></label>
            <label><span>库存来源批次</span><input readOnly value={linkedPlan.sourceBatchId} /></label>
            <label><span>可用库存</span><input readOnly value={formatCount(linkedPlan.currentStockQuantity)} /></label>
            <label><span>近30日正向销量</span><input readOnly value={linkedPlan.sales30dQuantity === null ? "暂无依据" : formatCount(linkedPlan.sales30dQuantity)} /></label>
            <label><span>系统建议</span><input readOnly value={formatCount(linkedPlan.suggestedQuantity)} /></label>
            <label><span>备货数量</span><input autoFocus type="number" min={1} max={10000000} step={1}
              readOnly={!canManageInventory || linkedPlan.status !== "draft"} disabled={linkedPlanBusy}
              value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).plannedQuantity}
              onChange={event => updatePlanEdit(linkedPlan.id, { plannedQuantity: Math.max(1, Math.min(10000000, Math.trunc(Number(event.target.value) || 1))) })} /></label>
            <label><span>预计消耗周期(天)</span><input type="number" min={0} max={3650} step={0.1}
              readOnly={!canManageInventory || linkedPlan.status !== "draft"} disabled={linkedPlanBusy}
              value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).expectedConsumptionDays ?? ""}
              onChange={event => {
                const raw = event.target.value.trim();
                if (!raw) { updatePlanEdit(linkedPlan.id, { expectedConsumptionDays: null }); return; }
                const value = event.target.valueAsNumber;
                if (Number.isFinite(value)) updatePlanEdit(linkedPlan.id, { expectedConsumptionDays: Math.max(0, Math.min(3650, Math.round(value * 10) / 10)) });
              }} /></label>
            <label><span>备货类型</span><input maxLength={100}
              readOnly={!canManageInventory || linkedPlan.status !== "draft"} disabled={linkedPlanBusy}
              value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).planType}
              onChange={event => updatePlanEdit(linkedPlan.id, { planType: event.target.value })} /></label>
            <label><span>部门</span><select
              disabled={!canManageInventory || linkedPlan.status !== "draft" || linkedPlanBusy}
              value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).department}
              onChange={event => updatePlanEdit(linkedPlan.id, { department: event.target.value })}>
              {!resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).department && <option value="">请选择部门</option>}
              {resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).department && !(REPLENISHMENT_DEPARTMENTS as readonly string[]).includes(resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).department) && <option value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).department}>{resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).department}</option>}
              {REPLENISHMENT_DEPARTMENTS.map((department) => <option key={department} value={department}>{department}</option>)}
            </select></label>
            <label><span>对应采购</span><input maxLength={200}
              readOnly={!canManageInventory || linkedPlan.status !== "draft"} disabled={linkedPlanBusy}
              value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).buyer}
              onChange={event => updatePlanEdit(linkedPlan.id, { buyer: event.target.value })} /></label>
            <label><span>对应运营</span><input maxLength={200}
              readOnly={!canManageInventory || linkedPlan.status !== "draft"} disabled={linkedPlanBusy}
              value={resolveDraftPlanFields(linkedPlan, planEdits[linkedPlan.id]).operatorName}
              onChange={event => updatePlanEdit(linkedPlan.id, { operatorName: event.target.value })} /></label>
            <label className="inventory-work-item-notes"><span>备注</span><textarea readOnly rows={3} value={linkedPlan.notes || ""} /></label>
          </div>
          {linkedPlanError && <p className="error-message" role="alert">{linkedPlanError}</p>}
          <footer><button type="button" className="secondary-button" disabled={linkedPlanBusy} onClick={closeLinkedPlan}>关闭</button>
            {canManageInventory && linkedPlan.status === "draft" && <button type="submit" className="primary-button" disabled={linkedPlanBusy}>
              {linkedPlanBusy ? "保存中…" : "保存草稿"}</button>}</footer>
        </form>}
      </Dialog>
      {activeTab === "plan" && arrivalPlan && <PlanArrivalDialog
        key={arrivalPlan.id}
        plan={overview?.plans.find((plan) => plan.id === arrivalPlan.id) ?? arrivalPlan}
        canManage={canManageInventory}
        onClose={() => setArrivalPlan(null)}
        onSaved={() => { planArrivals.reload(); refreshOverduePlans(); }}
      />}
      {groupPreview && <div className="modal-backdrop inventory-work-item-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !groupMessageLoading) setGroupPreview(null); }}>
        <section className="inventory-work-item-modal inventory-dingtalk-group-modal" role="dialog" aria-modal="true" aria-labelledby="inventory-dingtalk-group-title">
          <header><div><small>发送前确认</small><h2 id="inventory-dingtalk-group-title">钉钉备货群消息</h2><p>备货计划群与机器人已完成动态精确匹配</p></div><button type="button" aria-label="关闭" disabled={groupMessageLoading} onClick={() => setGroupPreview(null)}>×</button></header>
          <div className="inventory-dingtalk-group-summary"><span><small>目标群</small><strong>{groupPreview.targetGroupName}</strong></span><span><small>机器人</small><strong>{groupPreview.robotName}</strong></span><span><small>备货计划</small><strong>{groupPreview.planCount} 条</strong></span></div>
          <div className="inventory-dingtalk-message-preview"><span>将发送以下内容</span><pre>{groupPreview.message}</pre></div>
          <footer><span>确认后会先校验并更新所选钉钉多维表记录，再向群内发送一次消息并 @ 对应采购。</span><div><button type="button" className="secondary-button" disabled={groupMessageLoading} onClick={() => setGroupPreview(null)}>取消</button><button type="button" className="primary-button" disabled={groupMessageLoading} onClick={() => void sendDingTalkGroupMessage()}>{groupMessageLoading ? "正在发送…" : "确认发送"}</button></div></footer>
        </section>
      </div>}

      {planModal}
      {workItemDraft && <div className="modal-backdrop inventory-work-item-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget && !workItemSaving) setWorkItemDraft(null); }}>
        <form className="inventory-work-item-modal" role="dialog" aria-modal="true" aria-labelledby="inventory-work-item-title" onSubmit={(event) => { event.preventDefault(); void submitInventoryWorkItem(); }}>
          <header><div><small>{workItemDraft.kind === "procurement" ? "补货 → 采购执行" : "滞销 → 清理执行"}</small><h2 id="inventory-work-item-title">{workItemDraft.kind === "procurement" ? "创建采购备货任务" : "创建滞销清理事项"}</h2><p>{workItemDraft.label}</p></div><button type="button" aria-label="关闭" disabled={workItemSaving} onClick={() => setWorkItemDraft(null)}>×</button></header>
          <div className="inventory-work-item-fields">
            <label><span>负责人</span><input required maxLength={120} value={workItemDraft.owner} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, owner: event.target.value } : current)} /></label>
            <label><span>截止日期</span><input required type="date" value={workItemDraft.dueDate} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, dueDate: event.target.value } : current)} /></label>
            {workItemDraft.kind === "procurement" ? <>
              <label><span>计划类型</span><select value={workItemDraft.planType} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, planType: event.target.value as InventoryWorkItemDraft["planType"] } : current)}><option value="daily">日常补货</option><option value="new_product">新品首单</option></select></label>
              <label><span>预计到货日期</span><input required type="date" value={workItemDraft.expectedArrivalDate} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, expectedArrivalDate: event.target.value } : current)} /></label>
            </> : <>
              <label><span>清理方案</span><select value={workItemDraft.cleanupStrategy} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, cleanupStrategy: event.target.value as InventoryWorkItemDraft["cleanupStrategy"] } : current)}><option value="promotion">促销清理</option><option value="transfer">渠道 / 仓间调拨</option><option value="return">退供或清退评估</option><option value="review">人工复核后定方案</option></select></label>
              <label><span>期望消耗天数</span><input required type="number" min={1} max={365} value={workItemDraft.expectedConsumptionDays} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, expectedConsumptionDays: Math.max(1, Math.min(365, Math.trunc(Number(event.target.value) || 1))) } : current)} /></label>
            </>}
            <label className="inventory-work-item-notes"><span>备注</span><textarea rows={4} maxLength={800} value={workItemDraft.notes} onChange={(event) => setWorkItemDraft((current) => current ? { ...current, notes: event.target.value } : current)} placeholder="补充供应商沟通、价格、调拨渠道或清理要求" /></label>
          </div>
          <footer><span>保存后自动进入“运营事务”，并关联本次库存对象。</span><div><button type="button" className="secondary-button" disabled={workItemSaving} onClick={() => setWorkItemDraft(null)}>取消</button><button type="submit" className="primary-button" disabled={workItemSaving || !workItemDraft.owner.trim()}>{workItemSaving ? "正在创建…" : "创建执行事项"}</button></div></footer>
        </form>
      </div>}
    </>
  );
}
