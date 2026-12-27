"use client";

import { type FormEvent, useCallback, useEffect, useRef, useState } from "react";

import DOUBT_NOTE_TEXT from "@/config/arrival-doubt-notes.json";
import { ApiError } from "@/lib/http/api-error";
import { requestJson } from "@/lib/http/api-client";
import type {
  PlanArrival,
  PlanArrivalDetail,
  PlanArrivalDoubt,
  PlanArrivalSegment,
  PlanArrivalSummary,
  PlanTimelineEntry,
} from "@/lib/inventory/plan-arrivals";

import { shanghaiIsoToday, type ReplenishmentPlanItem } from "./module-view-shared";
import Dialog from "./ui/dialog";

// 备货计划的到货数：单独读取，慢或出错时原来的列表和操作照常。

const ENDPOINT = "/api/inventory/replenishment/arrivals";
const READ_TIME_LIMIT_MS = 30_000;
const NONE = "没有记录";
const NOT_COUNTED = "不核算";

const statusLabel: Record<string, string> = { draft: "草稿", confirmed: "已确认", completed: "已完成", cancelled: "已取消" };
const basisLabel: Record<string, string> = { only: "只有这条在等", matched: "件数对得上", order: "按下单先后", overdue: "按下单先后", manual: "人工" };
const actionLabel: Record<string, string> = {
  created: "新建计划", edited: "改草稿", confirmed: "确认", dingtalk_synced: "提交钉钉表", group_notified: "群通知",
  submitted: "已提交审批", received_set: "改到货数", received_cleared: "恢复自动计算", completed: "完成", cancelled: "取消",
};
const fieldLabel: Record<string, string> = {
  productName: "货品名称", brand: "品牌", category: "分类", supplier: "供应商", buyer: "采购", operatorName: "运营",
  department: "部门", planType: "类型", orderDate: "下单日", expectedArrivalDate: "预计到货日",
  requiresInspection: "是否验货", currentStockQuantity: "现有库存", sales30dQuantity: "近30天销量",
  suggestedQuantity: "建议数量", coverageDaysTenths: "预计消耗周期(0.1天)", reason: "备货原因", notes: "备注",
};

// 和钉钉晚到消息用同一份说法。
const DOUBT_NOTE: Record<PlanArrivalDoubt, string> = DOUBT_NOTE_TEXT;

const monthDay = (value: string | null | undefined) => (value ? value.slice(5, 10) : "");
const dayBefore = (value: string) => new Date(Date.parse(`${value}T00:00:00Z`) - 86_400_000).toISOString().slice(0, 10);
const daysBetween = (from: string, to: string) => Math.round((Date.parse(to) - Date.parse(from)) / 86_400_000);
const timeFormat = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});
const localTime = (value: string | null | undefined) => (value ? timeFormat.format(new Date(value)) : "");
const messageOf = (error: unknown) => (error instanceof Error ? error.message : "请稍后重试");

/** 计划变了（状态、数量、内容）之后，旧的到货数不能再显示在它上面。 */
const signature = (plan: ReplenishmentPlanItem) => `${plan.status}|${plan.plannedQuantity}|${plan.updatedAt}`;
const orderDayOf = (plan: ReplenishmentPlanItem) => plan.orderDate || localTime(plan.createdAt).slice(0, 10);

type Loaded = {
  source: ReplenishmentPlanItem[] | undefined;
  values: Map<string, { signature: string; arrival: PlanArrival }>;
  failed: boolean;
};

export type PlanArrivals = {
  get: (plan: ReplenishmentPlanItem) => PlanArrival | undefined;
  ready: boolean;
  failed: boolean;
  rowsFailed: boolean;
  summary: PlanArrivalSummary | null;
  progress: { done: number; total: number } | null;
  reload: () => void;
  /** quiet：页面自己发起的，失败不弹窗。 */
  calculate: (scope: "all" | "changed", quiet?: boolean) => Promise<void>;
};

export function usePlanArrivals(
  plans: ReplenishmentPlanItem[] | undefined,
  { canManage, onChanged, onError }: { canManage: boolean; onChanged: () => void; onError: (message: string) => void },
): PlanArrivals {
  const [loaded, setLoaded] = useState<Loaded>({ source: undefined, values: new Map(), failed: false });
  const [summary, setSummary] = useState<PlanArrivalSummary | null>(null);
  const [summaryFailed, setSummaryFailed] = useState(false);
  const [progress, setProgress] = useState<{ done: number; total: number } | null>(null);
  const [reloadKey, setReloadKey] = useState(0);
  const running = useRef(false);
  const autoTried = useRef("");
  const mounted = useRef(true);
  const callbacks = useRef({ onChanged, onError });

  useEffect(() => { callbacks.current = { onChanged, onError }; }, [onChanged, onError]);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (!plans) return;
    const controller = new AbortController();
    let current = true;
    const timer = window.setTimeout(() => {
      controller.abort();
      if (!current) return;
      setSummaryFailed(true);
      setLoaded(previous => ({ source: plans, values: previous.values, failed: true }));
    }, READ_TIME_LIMIT_MS);
    const ids = plans.map(plan => plan.id);
    const rows = ids.length
      ? requestJson<{ items: PlanArrival[] }>(`${ENDPOINT}?${new URLSearchParams({ view: "plans", planIds: ids.join(",") })}`, { signal: controller.signal })
      : Promise.resolve({ items: [] as PlanArrival[] });
    const head = requestJson<PlanArrivalSummary>(`${ENDPOINT}?view=summary`, { signal: controller.signal });
    const rowsDone = rows.then(payload => {
      if (!current || controller.signal.aborted) return;
      const signatures = new Map(plans.map(plan => [plan.id, signature(plan)]));
      setLoaded({
        source: plans,
        values: new Map(payload.items.map(arrival => [arrival.planId, { signature: signatures.get(arrival.planId) ?? "", arrival }])),
        failed: false,
      });
    }).catch(() => {
      if (current && !controller.signal.aborted) setLoaded(previous => ({ source: plans, values: previous.values, failed: true }));
    });
    const headDone = head.then(value => {
      if (!current || controller.signal.aborted) return;
      setSummary(value);
      setSummaryFailed(false);
    }).catch(() => {
      if (current && !controller.signal.aborted) setSummaryFailed(true);
    });
    void Promise.all([rowsDone, headDone]).then(() => window.clearTimeout(timer));
    return () => {
      current = false;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [plans, reloadKey]);

  const reload = useCallback(() => {
    setSummaryFailed(false);
    setLoaded(previous => (previous.failed ? { source: undefined, values: previous.values, failed: false } : previous));
    setReloadKey(value => value + 1);
  }, []);

  const calculate = useCallback(async (scope: "all" | "changed", quiet = false) => {
    if (running.current) return;
    running.current = true;
    try {
      let cursor = "";
      do {
        const result = await requestJson<{ nextCursor?: string | null }>(ENDPOINT, {
          method: "POST",
          body: { action: "recalculate", scope, start: true, ...(cursor ? { cursor } : {}) },
        });
        cursor = result.nextCursor ?? "";
        const value = await requestJson<PlanArrivalSummary>(`${ENDPOINT}?view=summary`);
        if (!mounted.current) return;
        setSummary(value);
        setProgress({ done: value.calculatedCount, total: value.productCount });
      } while (cursor);
    } catch (error) {
      if (mounted.current && !quiet) callbacks.current.onError(messageOf(error));
    } finally {
      running.current = false;
      if (mounted.current) {
        setProgress(null);
        setReloadKey(value => value + 1);
        callbacks.current.onChanged();
      }
    }
  }, []);

  // 打开页面发现有待重算的计划时补算一次。算完还是那几条（失败了）就不再自动试。
  useEffect(() => {
    if (!canManage || !plans || loaded.source !== plans || loaded.failed || running.current) return;
    const stale = plans
      .filter(plan => loaded.values.get(plan.id)?.arrival.calcStatus === "stale")
      .map(plan => `${plan.id}|${signature(plan)}`).sort().join(",");
    if (stale === autoTried.current) return;
    autoTried.current = stale;
    if (stale) void calculate("changed", true);
  }, [calculate, canManage, loaded, plans]);

  const get = useCallback((plan: ReplenishmentPlanItem) => {
    const entry = loaded.values.get(plan.id);
    return entry && entry.signature === signature(plan) ? entry.arrival : undefined;
  }, [loaded]);

  return {
    get,
    ready: loaded.source === plans && !loaded.failed,
    failed: loaded.failed || summaryFailed,
    rowsFailed: loaded.failed,
    summary,
    progress,
    reload,
    calculate,
  };
}

type Note = { text: string; tone?: "late" | "overdue" };

/** 缺了几天快照时只知道货在哪几天里到的，写成区间。 */
function arrivalDays(arrival: PlanArrival, format: (value: string) => string): string {
  const { lastArrivalFrom: from, lastArrivalDate: to } = arrival;
  if (!to) return "";
  return from && from !== to ? `${format(from)}~${format(to)}` : format(to);
}

/** 点完成或取消时到货数没算成，记下的是旧数。记录上的原因由后端写。 */
const closedOutdated = (arrival: PlanArrival) =>
  arrival.override?.kind === "close" && arrival.override.reason === "当时待更新";

/** 这一列显示什么。大字是“已到 / 未到”，小字最多两条，超期、晚到和推算不能省。 */
function cellOf(plan: ReplenishmentPlanItem, arrival: PlanArrival): { main: string; notes: Note[] } {
  const none = (text?: string) => ({ main: "—", notes: text ? [{ text }] : [] });
  const outdated = closedOutdated(arrival);
  if (plan.status === "cancelled") return none(outdated ? "结束时数未更新" : undefined);
  if (plan.status === "draft") return none();
  if (arrival.calcStatus === "not_supported") return none("只核算广东仓");
  if (arrival.receivedQuantity === null) {
    if (plan.status === "completed") return none("完成时没核算");
    if (arrival.calcStatus === "failed") return none("没算出来");
    if (arrival.calcStatus === "no_baseline") return none("缺下单前的库存");
    return none("未计算");
  }
  const notes: Note[] = [];
  if (plan.status === "completed") {
    if (outdated) notes.push({ text: "结束时数未更新" });
    if (arrival.cancelledQuantity > 0) notes.push({ text: `完成时 ${arrival.cancelledQuantity} 件没到` });
    else if (arrival.receivedQuantity >= arrival.plannedQuantity) notes.push({ text: "已到齐" });
  } else if (arrival.progress === "overdue") notes.push({ text: "超期未到，不再算在途", tone: "overdue" });
  else if (arrival.progress === "late" && arrival.lateDays) notes.push({ text: `晚 ${arrival.lateDays} 天`, tone: "late" });
  else if (arrival.progress === "arrived") notes.push({ text: "已到齐" });
  const lagging = plan.status === "confirmed" && arrival.calcStatus === "lagging";
  if (lagging) notes.push({ text: arrival.coveredThrough ? `库存只算到 ${monthDay(arrival.coveredThrough)}` : "库存还没算到下单之后" });
  if (arrival.uncertain) notes.push({ text: arrival.doubts[0] ? DOUBT_NOTE[arrival.doubts[0]] : "推算" });
  if (plan.status === "confirmed" && (arrival.calcStatus === "stale" || arrival.calcStatus === "waiting_sales")) notes.push({ text: "待更新" });
  if (arrival.override && (arrival.override.kind === "set" || arrival.override.throughDate)) notes.push({ text: "人工确认" });
  if (!notes.length && arrival.lastArrivalDate) notes.push({ text: `最近 ${arrivalDays(arrival, monthDay)}` });
  return { main: `${arrival.receivedQuantity} / ${arrival.outstandingQuantity ?? 0}`, notes: notes.slice(0, lagging || outdated ? 3 : 2) };
}

export function PlanArrivalCell({ plan, arrival, failed, onOpen }: {
  plan: ReplenishmentPlanItem;
  arrival: PlanArrival | undefined;
  failed: boolean;
  onOpen: (plan: ReplenishmentPlanItem) => void;
}) {
  if (plan.status === "draft") return <div className="arrival-cell"><strong>—</strong></div>;
  if (!arrival) {
    return <div className="arrival-cell">{failed ? <strong>—</strong> : <span className="arrival-skeleton" role="img" aria-label="到货数读取中" />}</div>;
  }
  const cell = cellOf(plan, arrival);
  return <div className="arrival-cell">
    <button type="button" aria-label={`查看${plan.productName}的到货明细`} onClick={() => onOpen(plan)}>{cell.main}</button>
    {cell.notes.map(note => <small key={note.text} className={note.tone}>{note.text}</small>)}
  </div>;
}

/** 列名下面的小按钮：没开始、计算中、有失败、读取失败时才出现。 */
export function PlanArrivalHead({ arrivals, canManage }: { arrivals: PlanArrivals; canManage: boolean }) {
  const { summary, progress } = arrivals;
  let action = null;
  if (progress) {
    action = <button type="button" className="arrival-head-action" disabled>{progress.done} / {progress.total}</button>;
  } else if (arrivals.failed) {
    action = <button type="button" className="arrival-head-action" onClick={arrivals.reload}>读取失败，重试</button>;
  } else if (canManage && summary && !summary.started) {
    action = <button type="button" className="arrival-head-action" onClick={() => {
      if (!window.confirm("第一次计算会读历史库存，并按现在的供应商周期定下旧计划的应到日，之后不再变。不会改动计划和补货建议。开始吗？")) return;
      void arrivals.calculate("all");
    }}>开始计算</button>;
  } else if (canManage && summary?.failedProducts.length) {
    action = <button type="button" className="arrival-head-action" title={summary.failedProducts.join("、")} onClick={() => void arrivals.calculate("changed")}>{summary.failedProducts.length} 个没算出来，重试</button>;
  } else if (canManage && summary?.started && summary.calculatedCount < summary.productCount) {
    action = <button type="button" className="arrival-head-action" title="点一下接着算" onClick={() => void arrivals.calculate("changed")}>{summary.calculatedCount} / {summary.productCount}</button>;
  } else if (canManage && summary?.outdatedCount) {
    action = <button type="button" className="arrival-head-action" title="库存或销售已经更新，点一下重算" onClick={() => void arrivals.calculate("changed")}>{summary.outdatedCount} 个是旧数，重算</button>;
  }
  const lagging = summary?.laggingCount
    ? <span className="arrival-head-note">{summary.laggingCount} 个只算到 {monthDay(summary.coveredThrough) || "下单前"}</span> : null;
  return <><span className="arrival-head-title">已到 / 未到</span>{action}{lagging}</>;
}

export const PLAN_ARRIVAL_CSV_HEADERS = [
  "建单人", "应到日", "应到日来源", "到货情况", "晚几天", "已到", "未到", "是否推算", "最近到货日",
  "最近提交钉钉表时间", "群通知时间", "取消人", "取消时间", "库存算到哪天",
];

/** 到货数读失败时 arrival 为空：到货各列写“没有读到”，原有列照常导出。 */
export function planArrivalCsvCells(plan: ReplenishmentPlanItem, arrival: PlanArrival | undefined): Array<string | number> {
  if (!arrival) return PLAN_ARRIVAL_CSV_HEADERS.map(() => "没有读到");
  const cell = cellOf(plan, arrival);
  const known = cell.main !== "—";
  const counted = !(arrival.calcStatus === "not_supported" && (plan.status === "confirmed" || plan.status === "completed"));
  const only = (value: string | number) => (counted ? value : NOT_COUNTED);
  const { evidence } = arrival;
  // 晚几天算不出时不能写成 0。
  const lateUnknown = arrival.progress === "arrived"
    ? arrival.unbackedQuantity > 0 || !arrival.lastArrivalDate
    : !arrival.coveredThrough && !arrival.override?.throughDate;
  return [
    evidence.createdBy ?? NONE,
    only(arrival.dueDate ?? NONE),
    only(arrival.dueSource === "plan" ? "计划填写" : arrival.dueSource === "cycle" ? "按周期推算" : NONE),
    only(cell.notes.map(note => note.text).join("；") || (known ? "在途" : NONE)),
    only(arrival.lateDays ?? (known && arrival.dueDate && !lateUnknown ? 0 : NONE)),
    only(known ? arrival.receivedQuantity ?? NONE : NONE),
    only(known ? arrival.outstandingQuantity ?? NONE : NONE),
    only(known ? (arrival.uncertain ? "是" : "否") : NONE),
    only(arrivalDays(arrival, value => value) || NONE),
    localTime(evidence.dingtalkSyncedAt) || NONE,
    localTime(evidence.groupNotifiedAt) || NONE,
    evidence.cancelledBy ?? NONE,
    localTime(evidence.cancelledAt) || NONE,
    only(known ? arrival.coveredThrough ?? NONE : NONE),
  ];
}

/* ───── 明细 ───── */

function recountText(arrival: PlanArrival): string {
  return arrival.recognizedNow === null ? "" : `现在库存只对得上 ${arrival.recognizedNow} 件，和结束时记的不一样。`;
}

function conclusion(plan: ReplenishmentPlanItem, detail: PlanArrivalDetail): string {
  const { arrival, segments } = detail;
  const outdated = closedOutdated(arrival) ? "结束时到货数还没更新。" : "";
  const ordered = orderDayOf(plan);
  const head = `${monthDay(ordered)} 下单 ${plan.plannedQuantity} 件`;
  if (arrival.calcStatus === "not_supported" && (plan.status === "confirmed" || plan.status === "completed")) return `${head}。只核算广东仓。`;
  if (plan.status === "cancelled") {
    const got = arrival.evidence.receivedAtCancel;
    return `${head}，已取消。${got ? `取消时已到 ${got} 件，这些货不会改分给别的计划。` : ""}${outdated}${recountText(arrival)}`;
  }
  let text = head + (arrival.dueDate ? `，应到 ${monthDay(arrival.dueDate)}` : "");
  const cell = cellOf(plan, arrival);
  if (cell.main === "—") return `${text}。${cell.notes.map(note => note.text).join("，")}。`;
  if (plan.status === "completed") {
    return `${text}，已完成，已到 ${arrival.receivedQuantity} 件${arrival.cancelledQuantity ? `，完成时 ${arrival.cancelledQuantity} 件没到` : ""}。${outdated}${recountText(arrival)}`;
  }
  const outstanding = arrival.outstandingQuantity ?? 0;
  const known = [arrival.coveredThrough, arrival.override?.throughDate].filter(Boolean).sort().pop();
  if (outstanding > 0 && arrival.lateDays) text += `，到 ${monthDay(known)} 晚 ${arrival.lateDays} 天`;
  text += `，已到 ${arrival.receivedQuantity} 件，还差 ${outstanding} 件。`;
  if (!arrival.dueDate) text += `已下单 ${daysBetween(ordered, shanghaiIsoToday())} 天。没有生产周期，算不出应到日。`;
  if (arrival.progress === "overdue") text += "超期未到。";
  if (arrival.calcStatus === "lagging") text += arrival.coveredThrough
    ? `库存只算到 ${monthDay(arrival.coveredThrough)}，之后到的货还没算进来。` : "库存还没算到下单之后。";
  if (arrival.uncertain) text += `到货是按库存推算的${doubtText(arrival, segments)}。`;
  return text;
}

function doubtText(arrival: PlanArrival, segments: PlanArrivalSegment[]): string {
  const confirmedUntil = arrival.override?.throughDate;
  const recent = segments.filter(segment => !confirmedUntil || segment.segmentStart > confirmedUntil);
  const day = (segment: PlanArrivalSegment) => monthDay(dayBefore(segment.segmentEnd));
  // 跨过人工日期的段起点在那天之前，不能按“之后到的”筛掉。
  const daysWith = (doubt: PlanArrivalDoubt) => segments.filter(segment => segment.doubts.includes(doubt)).map(day).join("、");
  const reasons = arrival.doubts.map(doubt => {
    if (doubt === "rebound") return `${daysWith(doubt)} 那次增加之前，库存有过对不上的减少、数量接近，增加的部分可能是盘点调整或借出归还`;
    if (doubt === "uncounted") return `${daysWith(doubt)} 到的货可能属于之前没核算过就完成的那条`;
    if (doubt === "crosses") return `${daysWith(doubt)} 那段缺快照、跨过了人工确认的日期，分不清是哪天到的`;
    if (arrival.maybeMoreQuantity > 0) {
      const lines = recent.flatMap(segment => segment.others.filter(other => other.maybe).map(other =>
        `${day(segment)} 到的 ${segment.receivedQuantity} 件里有 ${other.quantity} 件算给了 ${monthDay(other.orderDate)} 下单的那条`));
      return `${lines.length ? `${lines.join("，")}，其中` : ""}最多 ${arrival.maybeMoreQuantity} 件可能是这条的`;
    }
    const lines = recent.filter(segment => segment.doubts.includes("waiting") && segment.planQuantity > 0)
      .map(segment => `${day(segment)} 到的 ${segment.receivedQuantity} 件里有 ${segment.planQuantity} 件算给了这条`);
    return lines.length ? `${lines.join("，")}，同时还有别的计划在等` : "还有别的计划在等";
  });
  return reasons.length ? `：${reasons.join("；")}` : "";
}

function Facts({ plan, arrival }: { plan: ReplenishmentPlanItem; arrival: PlanArrival }) {
  const { evidence } = arrival;
  const counted = !(arrival.calcStatus === "not_supported" && (plan.status === "confirmed" || plan.status === "completed"));
  const due = !arrival.dueDate ? NONE
    : arrival.dueSource === "plan" ? `${arrival.dueDate}（计划上填的预计到货日）`
      : `${arrival.dueDate}（按 ${arrival.leadDays} 天周期推算，周期设定日期${arrival.leadSetAt ? ` ${monthDay(localTime(arrival.leadSetAt))}` : "没有记录"}；下单时没有约定日期）`;
  const synced = evidence.dingtalkSyncedAt
    ? `${localTime(evidence.dingtalkSyncedAt)} ${evidence.dingtalkSyncedBy ?? ""}` : NONE;
  const group = evidence.groupNotifiedAt
    ? `${localTime(evidence.groupNotifiedAt)} · ${evidence.groupName ?? ""} · ${evidence.groupNotifiedBy ?? ""}` : NONE;
  const short: Array<[string, string]> = [
    ["谁建的", evidence.createdBy ?? NONE], ["建单时间", localTime(evidence.createdAt) || NONE],
    ["下单日", evidence.orderDate ?? NONE], ["采购", evidence.buyer ?? NONE], ["供应商", evidence.supplier ?? NONE],
  ];
  const wide: Array<[string, string]> = [["应到日", counted ? due : NOT_COUNTED], ["提交钉钉表", synced], ["群通知", group]];
  return <dl className="arrival-facts">
    {short.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
    {wide.map(([label, value]) => <div key={label} className="wide"><dt>{label}</dt><dd>{value}</dd></div>)}
  </dl>;
}

function checkText(segment: PlanArrivalSegment): string {
  if (segment.status === "waiting_sales") return "这几天的销售数据还没到齐，先不算。";
  const { openingQuantity: start, closingQuantity: end, outboundQuantity: shipped, rawQuantity: raw, receivedQuantity: arrived } = segment;
  return raw < 0
    ? `期初 ${start} + 到货 0 − 发货 ${shipped} = ${start - shipped}，期末只有 ${end}。库存减少比发货多 ${-raw} 件，可能是调拨或盘点，没有算到货。`
    : `期初 ${start} + 到货 ${arrived} − 发货 ${shipped} = 期末 ${end}`;
}

function basisText(segment: PlanArrivalSegment, arrival: PlanArrival): string {
  if (!segment.basis) return "—";
  if (segment.basis === "manual_offset") {
    const through = arrival.override?.throughDate;
    return through ? `抵 ${monthDay(through)} 填的数` : "抵填的数";
  }
  return basisLabel[segment.basis] ?? segment.basis;
}

/** 默认只列认到货的、库存减少对不上的和在等销售数据的；其余收成一行。 */
const worthShowing = (segment: PlanArrivalSegment) =>
  segment.status === "waiting_sales" || segment.receivedQuantity > 0 || segment.rawQuantity < 0;

function Segments({ plan, detail }: { plan: ReplenishmentPlanItem; detail: PlanArrivalDetail }) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const [showAll, setShowAll] = useState(false);
  const { arrival, segments, latestStockIn } = detail;
  if (arrival.calcStatus === "not_supported" && (plan.status === "confirmed" || plan.status === "completed")) {
    return <p className="arrival-muted">只核算广东仓。</p>;
  }
  const toggle = (key: string) => setExpanded(previous => {
    const next = new Set(previous);
    if (!next.delete(key)) next.add(key);
    return next;
  });
  const quietDays = segments.filter(segment => !worthShowing(segment))
    .reduce((sum, segment) => sum + daysBetween(segment.segmentStart, segment.segmentEnd), 0);
  const rows = showAll ? segments : segments.filter(worthShowing);
  return <>
    {!segments.some(segment => segment.receivedQuantity > 0) && <p className="arrival-muted">下单后库存里还没有认到这个货品的到货。</p>}
    {segments.length > 0 && <div className="data-table-wrap"><table className="data-table">
      <thead><tr><th>到货日期</th><th>库存认到</th><th>算给这条</th><th>算给别的计划</th><th>未分配</th><th>依据</th></tr></thead>
      <tbody>{[...rows].reverse().flatMap(segment => {
        const key = segment.segmentEnd;
        const last = dayBefore(segment.segmentEnd);
        const label = segment.segmentStart === last ? monthDay(last) : `${monthDay(segment.segmentStart)} 至 ${monthDay(last)}（缺快照，合并计算）`;
        const open = expanded.has(key);
        const waiting = segment.status === "waiting_sales";
        const row = <tr key={key}>
          <td><button type="button" className="row-action" aria-expanded={open} onClick={() => toggle(key)}>{open ? "▾" : "▸"} {label}</button></td>
          <td>{waiting ? "待销售数据" : segment.receivedQuantity}</td>
          <td>{segment.planQuantity}</td>
          <td>{segment.others.map(other => `${monthDay(other.orderDate)} 下单 ${other.quantity} 件`).join("、") || "—"}</td>
          <td>{segment.unallocatedQuantity}</td>
          <td>{basisText(segment, arrival)}</td>
        </tr>;
        return open ? [row, <tr key={`${key}-check`} className="arrival-check"><td colSpan={6}>{checkText(segment)}</td></tr>] : [row];
      })}
      {quietDays > 0 && <tr><td colSpan={6}><button type="button" className="row-action" aria-expanded={showAll} onClick={() => setShowAll(value => !value)}>
        {showAll ? "▾ 收起没有到货的日子" : `▸ 其他 ${quietDays} 天没有到货`}
      </button></td></tr>}</tbody>
    </table></div>}
    <p className="arrival-muted">
      {latestStockIn ? `吉客云入库申请 ${latestStockIn} 件，仅供参考。` : ""}
      库存算到 {monthDay(arrival.coveredThrough) || "—"}，销售算到 {monthDay(arrival.salesAsOf) || "—"}。
    </p>
  </>;
}

export function resolveArrivalEditDate(params: {
  orderDate: string;
  coveredThrough: string | null;
  lastManualThrough: string | null;
  receivedQuantity: number | null;
  quantityInput: string;
  typed: boolean;
  picked: string | null;
}): { through: string; needsDate: boolean; missingReason: "raised" | "no_default" | null } {
  const { orderDate, coveredThrough, lastManualThrough, receivedQuantity, quantityInput, typed, picked } = params;
  const covered = [coveredThrough, lastManualThrough].filter(Boolean).sort().pop() ?? null;
  const defaultDate = covered && covered >= orderDate ? covered : "";
  const parsed = Number(quantityInput);
  const raised = picked === null && typed && quantityInput.trim() !== "" && Number.isFinite(parsed) && parsed > (receivedQuantity ?? 0);
  if (picked !== null) return { through: picked, needsDate: false, missingReason: null };
  if (raised) return { through: "", needsDate: true, missingReason: "raised" };
  return { through: defaultDate, needsDate: !defaultDate, missingReason: defaultDate ? null : "no_default" };
}

function EditForm({ plan, arrival, onSaved }: {
  plan: ReplenishmentPlanItem;
  arrival: PlanArrival;
  onSaved: () => void;
}) {
  const [quantity, setQuantity] = useState(arrival.receivedQuantity === null ? "" : String(arrival.receivedQuantity));
  const [typed, setTyped] = useState(false);
  const [picked, setPicked] = useState<string | null>(null);
  // T6：不比系统认到的多时，默认系统算到的那天（上次人工日期更晚时用上次的）。
  // 填的数更多且没自己选过日期时，清空必须自己选；已经选过的，再改件数不动日期，保存后才清掉。
  const last = arrival.override?.kind === "set" ? arrival.override.throughDate : null;
  const { through, needsDate, missingReason } = resolveArrivalEditDate({
    orderDate: orderDayOf(plan),
    coveredThrough: arrival.coveredThrough,
    lastManualThrough: last,
    receivedQuantity: arrival.receivedQuantity,
    quantityInput: quantity,
    typed,
    picked,
  });
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState("");

  const send = async (body: Record<string, unknown>, done: string) => {
    setBusy(true);
    setError("");
    setSaved("");
    try {
      const result = await requestJson<{ item: PlanArrival; recalculated: boolean }>(ENDPOINT, {
        method: "POST",
        body: { ...body, planId: plan.id, reason: reason.trim(), expectedReceived: arrival.receivedQuantity },
      });
      setReason("");
      setTyped(false);
      setPicked(null);
      setQuantity(result.item.receivedQuantity === null ? "" : String(result.item.receivedQuantity));
      setSaved(result.recalculated ? done : `${done}。数字待更新`);
      onSaved();
    } catch (failure) {
      setError(messageOf(failure));
      // 别人刚改过或正在导入：刷新数字让人重新确认，填的内容保留。
      if (failure instanceof ApiError && failure.status === 409) onSaved();
    } finally {
      setBusy(false);
    }
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const value = Number(quantity);
    if (quantity === "" || !Number.isInteger(value) || value < 0 || value > plan.plannedQuantity) {
      setError(`已到要填 0 到 ${plan.plannedQuantity} 之间的整数`);
      return;
    }
    if (!through) { setError("请选择算到哪天"); return; }
    if (!reason.trim()) { setError("请填写原因"); return; }
    void send({ action: "set_received", receivedQuantity: value, throughDate: through }, "到货数已保存，改之前的数记在操作记录里");
  };

  return <section>
    <h3>改到货数</h3>
    <form className="arrival-edit" noValidate onSubmit={submit}>
      <label>已到（件）<input type="number" min={0} max={plan.plannedQuantity} step={1} value={quantity} disabled={busy} onChange={event => { setQuantity(event.target.value); setTyped(true); }} /></label>
      <label>算到哪天<input type="date" className={needsDate ? "arrival-date-required" : undefined} min={orderDayOf(plan)} max={shanghaiIsoToday()} value={through} disabled={busy} onChange={event => setPicked(event.target.value || null)} /></label>
      <label className="reason">原因（必填）<input maxLength={200} value={reason} disabled={busy} onChange={event => setReason(event.target.value)} /></label>
      <button type="submit" className="primary-button" disabled={busy}>{busy ? "保存中…" : "保存"}</button>
      {arrival.override && <button type="button" className="secondary-button" disabled={busy} onClick={() => {
        if (!reason.trim()) { setError("请填写原因"); return; }
        void send({ action: "clear_override" }, "已恢复自动计算");
      }}>恢复自动计算</button>}
    </form>
    <p className="arrival-muted">今天到的选今天，以前到的选到货那天；分几次到的，选最后一次。</p>
    {missingReason === "raised" && <p className="arrival-muted" role="status">填的数比系统认到的多，请选这批货是哪天到的。{last ? `如果是刚才填错了，选原来那天（${monthDay(last)}）。` : ""}</p>}
    {missingReason === "no_default" && <p className="arrival-muted" role="status">请选这批货的到货日期。</p>}
    <p className="arrival-error" role="alert">{error}</p>
    <p className="arrival-muted" role="status">{saved}</p>
    {arrival.unbackedQuantity > 0 && <p className="arrival-muted">比库存里认到的多 {arrival.unbackedQuantity} 件，已按你填的记。</p>}
    <p className="arrival-muted">货到了不用急着填，仓库入库后系统会自己记。系统记错了，或当天就要点完成，才需要填。</p>
    <p className="arrival-muted">原来的数会留在记录里。保存后系统不会改掉你填的数；这天之后再到的货，系统继续往上加。</p>
    <p className="arrival-muted">完成或取消时，已认到的货仍算这条的。认错了、想还给别的计划，要先在这里改到货数，再取消。</p>
  </section>;
}

function entryText(entry: PlanTimelineEntry): string {
  const parts: string[] = [];
  if (entry.fromStatus && entry.toStatus && entry.fromStatus !== entry.toStatus) {
    parts.push(`${statusLabel[entry.fromStatus] ?? entry.fromStatus} → ${statusLabel[entry.toStatus] ?? entry.toStatus}`);
  }
  if (entry.action === "received_set" || entry.action === "received_cleared") {
    const through = typeof entry.detail?.throughDate === "string" ? `，算到 ${monthDay(entry.detail.throughDate)}` : "";
    parts.push(entry.action === "received_set"
      ? `已到 ${entry.receivedBefore ?? "—"} → ${entry.receivedQuantity ?? "—"}${through}`
      : `改之前已到 ${entry.receivedBefore ?? "—"}`);
  } else {
    const before = entry.plannedBefore ?? null;
    const after = entry.plannedAfter ?? null;
    if (before !== null && after !== null && before !== after) parts.push(`订货数 ${before} → ${after}`);
    else if (entry.action === "confirmed" && after !== null) parts.push(`订货 ${after} 件`);
    if (entry.receivedQuantity !== null && entry.receivedQuantity !== undefined) parts.push(`当时已到 ${entry.receivedQuantity} 件`);
  }
  if (entry.action === "edited") {
    for (const [field, change] of Object.entries(entry.detail ?? {})) {
      if (field === "plannedQuantity" || !Array.isArray(change)) continue;
      parts.push(`${fieldLabel[field] ?? field} ${change[0] ?? "空"} → ${change[1] ?? "空"}`);
    }
  }
  if (entry.action === "group_notified" && typeof entry.detail?.groupName === "string") parts.push(entry.detail.groupName);
  if (entry.detail?.arrivalOutdated === true) parts.push("记的时候到货数还待更新");
  if (entry.reason) parts.push(`原因：${entry.reason}`);
  return parts.join("。");
}

function Timeline({ plan, detail }: { plan: ReplenishmentPlanItem; detail: PlanArrivalDetail }) {
  const { timeline, arrival } = detail;
  return <>
    {timeline.length > 0 && <ul className="arrival-log">{timeline.map((entry, index) => {
      const text = entryText(entry);
      return <li key={`${entry.at}-${entry.action}-${index}`}>
        <time>{localTime(entry.at).slice(5)}</time>
        <span>{entry.actor}</span>
        <span><strong>{actionLabel[entry.action] ?? entry.action}</strong>{text ? ` · ${text}` : ""}</span>
      </li>;
    })}</ul>}
    {!timeline.some(entry => entry.action === "created") && <p className="arrival-muted">这条计划建于留痕功能上线前，之前的改动没有记录。</p>}
    {plan.status === "cancelled" && !timeline.some(entry => entry.action === "cancelled") && <p className="arrival-muted">取消人没有记录。最后改动时间 {localTime(arrival.evidence.updatedAt).slice(5)}。</p>}
  </>;
}

export function PlanArrivalDialog({ plan, canManage, onClose, onSaved }: {
  plan: ReplenishmentPlanItem;
  canManage: boolean;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [state, setState] = useState<{ detail: PlanArrivalDetail | null; error: string }>({ detail: null, error: "" });
  const [reloadKey, setReloadKey] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    requestJson<PlanArrivalDetail>(`${ENDPOINT}?${new URLSearchParams({ view: "detail", planId: plan.id })}`, { signal: controller.signal })
      .then(detail => { if (!controller.signal.aborted) setState({ detail, error: "" }); })
      .catch(error => {
        if (!controller.signal.aborted) setState(previous => ({ detail: previous.detail, error: messageOf(error) }));
      });
    return () => controller.abort();
  }, [plan.id, plan.updatedAt, reloadKey]);

  const { detail, error } = state;
  const arrival = detail?.arrival;
  const editable = canManage && plan.status === "confirmed" && arrival
    && arrival.calcStatus !== "not_supported" && arrival.calcStatus !== "not_started";

  return <Dialog open onClose={onClose} dialogId="plan-arrival-dialog" ariaLabel="到货明细" className="inventory-work-item-modal arrival-detail">
    <header>
      <div><small>{statusLabel[plan.status]}</small><h2>{plan.productName}</h2><p>{plan.productCode} · {plan.warehouse}</p></div>
      <button type="button" aria-label="关闭" onClick={onClose}>×</button>
    </header>
    <div className="arrival-body">
      {error && <p className="arrival-error" role="alert">{error} <button type="button" className="row-action" onClick={() => setReloadKey(value => value + 1)}>重试</button></p>}
      {!detail && !error && <p className="arrival-muted" role="status">正在读取到货明细…</p>}
      {detail && <>
        <p className="arrival-conclusion">{conclusion(plan, detail)}</p>
        <section><h3>下单信息</h3><Facts plan={plan} arrival={detail.arrival} /></section>
        <section><h3>到货记录</h3><Segments plan={plan} detail={detail} /></section>
        {editable && <EditForm plan={plan} arrival={detail.arrival} onSaved={() => { setReloadKey(value => value + 1); onSaved(); }} />}
        <section><h3>操作记录</h3><Timeline plan={plan} detail={detail} /></section>
        <p className="arrival-muted">广东仓监控的‘下单剩余库存’只看最新一条计划，也没加回当天发货，两边数字可能不同。核对到货以这里为准。<br />系统按库存变化推算到货，调拨、盘点造成的增加也可能算进来。</p>
      </>}
    </div>
  </Dialog>;
}
