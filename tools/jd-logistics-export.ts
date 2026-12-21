import { collectionDateContext } from "../lib/inventory/workflow-date-context";
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, stat, writeFile } from "node:fs/promises";
import path from "node:path";
import { connect } from "node:net";
import type { APIRequestContext, Browser, BrowserContext, Download, Frame, Locator, Page, Response } from "playwright-core";
import { withJdChromiumRunLock, defaultJdChromiumRunLockDirectory } from "../lib/jd/chromium-run-lock";
import { allowJdAutomaticVerificationWindow, jdBrowserLaunchMode, revealJdBrowserForInteractiveFailure } from "../lib/jd/browser-mode";
import { jdManualVerifyWindowMarkerPath } from "../lib/jd/manual-verify-window";
import { jdCustomerServiceWorkflow } from "../lib/jd/customer-service-workflow";
import { JD_LOGISTICS_MAX_FILE_BYTES } from "../lib/inventory/jd-logistics-workbook";
import { parseJdLogisticsSourceFile } from "./jd-logistics-source-file";
import { launchDedicatedChrome, closeChromeBrowser, waitForChrome } from "../lib/jackyun/cdp-client";
import { connectPlaywrightBrowser } from "../lib/jackyun/playwright-client";
import { terminateChromeProcess } from "../lib/jd/orphan-chrome";
import { openOwnedJdPage } from "../lib/jd/owned-page";
import { startJdLogisticsDirectRoute, type JdLogisticsDirectRoute } from "../lib/jd/logistics-direct-route";
import { writeJsonDurable } from "../lib/jackyun/json-file";
import { jdLogisticsSourceUrls, logisticsHash, logisticsDayAfter, jdLogisticsContractVersion,
  type JdLogisticsExportOptions, type JdLogisticsExportResult } from "../lib/jd/logistics-policy";
import { jhLogisticsDownloadUrl, jhLogisticsTaskIdentity, parseJhLogisticsTaskPage, selectJhLogisticsTask,
  parseProductLogisticsTaskPage, productLogisticsExportTaskId, productLogisticsQueryTotal, selectProductLogisticsTask, productLogisticsTaskCompleted, exactNumericId,
  assertFlowLogisticsRequest, flowLogisticsAttachment, flowLogisticsQueryTotal,
  jhLogisticsExportRequest, jhLogisticsQueryRequest, jhLogisticsQueryTotal,
  productLogisticsDownloadAck, productLogisticsDownloadAttachment,
  type JhLogisticsTask, type JhLogisticsTaskPage } from "../lib/jd/logistics-source-tasks";
import { assertLogisticsEnabledProducts } from "../lib/jd/logistics-manifest";
import { createJdLogisticsSessionGuard } from "./jd-logistics-session";
export { exactTaskCandidates } from "../lib/jd/logistics-source-tasks";

type Surface = Page | Frame;
export type LogisticsExportManifest = {
  version: 2; identity: string; stage: "baseline" | "submitting" | "submitted" | "downloaded";
  runId: string; executionId: string; operationId: string; baseline: string[];
  observedBusinessUnitCode: string; submittedAt?: string; taskIdentity?: string;
  filePath?: string; rawFileHash?: string; byteSize?: number; result?: JdLogisticsExportResult;
  expectedRowCount?: number; fullScopeHash?: string;
  requestEvidence?: { observedBusinessUnitCode: string; requestedAt: string; requestHash: string; attachmentHash?: string };
  taskEvidence?: { id: number; taskBusinessUnitCode: string | null; bindingMode: "fresh_request_and_unique_task"; immutableHash: string };
  sourceStatus?: "enabled"; productTaskEvidence?: { id: string; deptId: string; taskStatus: string; recordCount: number; successCount: number; createTime: string };
  directRequestId?: string;
  queryEvidence?: { requestHash: string; total: number; observedAt: string };
};
const digest = (bytes: Uint8Array) => createHash("sha256").update(bytes).digest("hex");
// Headless Chromium defaults to 800x600, where JH's fixed left sidebar
// overlaps the Monday column of the two-month export date picker inside the
// business iframe. Match the desktop viewport used by JD customer service.
export const jdLogisticsViewport = { width: 1920, height: 1080 } as const;
const jhDownloadCenter = "https://jh.jdl.com/#/downloadCenterVev";
const jhListEndpoint = "https://jh.jdl.com/api/downloadFileCenter/listPage";
const jhExportEndpoints = { realtime_inventory: "https://kaweb.jdl.com/storage/realtimeStock/exportDetail", inventory_snapshot: "https://kaweb.jdl.com/integration/storage/stock/exportDetail" } as const;
const jhQueryEndpoints = { realtime_inventory: "https://kaweb.jdl.com/storage/realtimeStock/listPageDetail", inventory_snapshot: "https://kaweb.jdl.com/integration/storage/stock/listPageDetail" } as const;
const productExportEndpoint = "https://api.jdl.com/goodsApi/exportShopGoodsList";
const productQueryEndpoint = "https://api.jdl.com/goodsApi/queryShopGoodsList";
const productTaskEndpoint = "https://api.jdl.com/exportTaskApi/queryExportTaskByPage";
const productDownloadEndpoint = "https://api.jdl.com/exportTaskApi/download";
const productAttachmentEndpoint = "https://api.jdl.com/exportTaskApi/getExportDownloadUrl";
const flowQueryEndpoint = "https://api.jdl.com/bsc/batchStock/queryStockFlowList";
const flowExportEndpoint = "https://api.jdl.com/bsc/batchStock/exportStockFlow";
function fail(code: string): never { throw new Error(code); }
const logisticsCode = (error: unknown) => error instanceof Error && /^JD_LOGISTICS_[A-Z_]+$/.test(error.message);
/** Login gates a person can clear in a visible window. Locked, rejected or
 * mismatched sessions stay silent failures. */
const manualVerifyLogisticsCodes = new Set([
  "JD_LOGISTICS_LOGIN_CHALLENGE_MANUAL_ACTION",
  "JD_LOGISTICS_LOGIN_NOT_COMPLETED_MANUAL_ACTION",
  "JD_LOGISTICS_LOGIN_REQUIRED",
]);
/** Settles the single export click and its observed response. A raw Playwright
 * error here (click actionability or the 30 s response wait) used to reach the
 * pipeline as the generic PIPELINE_FAILED_MANUAL_ACTION, which hid whether this
 * browser ever sent the export request. Classify it by the request observer
 * instead; nothing is retried or resubmitted, and every code stays manual. */
export async function settleLogisticsExportSubmission<T>(click: () => Promise<void>, response: Promise<T>, requestCount: () => number): Promise<T> {
  try { await click(); }
  catch (error) {
    if (logisticsCode(error)) throw error;
    fail(requestCount() ? "JD_LOGISTICS_EXPORT_CONTROL_FAILED_AFTER_REQUEST" : "JD_LOGISTICS_EXPORT_CONTROL_FAILED_NO_REQUEST");
  }
  try { return await response; }
  catch (error) {
    if (logisticsCode(error)) throw error;
    return fail(requestCount() ? "JD_LOGISTICS_EXPORT_RESPONSE_NOT_RECEIVED" : "JD_LOGISTICS_EXPORT_REQUEST_NOT_OBSERVED");
  }
}
export async function logisticsDebugPortClosed(port: number): Promise<boolean> {
  return new Promise(resolve => {
    const socket = connect({ host: "127.0.0.1", port });
    const finish = (closed: boolean) => { socket.destroy(); resolve(closed); };
    socket.setTimeout(1500, () => finish(false));
    socket.once("connect", () => finish(false));
    socket.once("error", (error: NodeJS.ErrnoException) => finish(error.code === "ECONNREFUSED"));
  });
}
export function logisticsExportIdentity(options: JdLogisticsExportOptions) {
  return logisticsHash({ ...collectionDateContext(options), runId: options.runId, executionId: options.executionId, operationId: options.operationId,
    sourceKind: options.sourceKind, departmentId: options.departmentId, businessUnitCode: options.businessUnitCode,
    rangeStart: options.rangeStart, rangeEnd: options.rangeEnd, warehouseCode: options.warehouseCode,
    contractVersion: options.contractVersion, sourceStatus: options.sourceKind === "shop_products" ? options.sourceStatus ?? "unverified" : "source_default", store: options.store });
}
async function visibleText(surface: Surface) { return surface.locator("body").innerText({ timeout: 15_000 }); }
async function uniqueButton(surface: Surface, name: RegExp | string) {
  const button = surface.getByRole("button", { name, exact: typeof name === "string" }).filter({ visible: true });
  if (await button.count() !== 1 || !await button.isEnabled()) fail("JD_LOGISTICS_CONTROL_AMBIGUOUS");
  return button;
}
/** 30 s at the default 250 ms pace. */
const identityReadAttempts = 120;
export async function waitForJdLogisticsIdentity(readVisibleCodes: () => Promise<string[]>, codes: Set<string>, expected: string,
  waitForNext: () => Promise<void> = () => new Promise(resolve => setTimeout(resolve, 250))) {
  // A visible iframe body can precede its hydrated department field. Missing
  // evidence may wait; a different or ambiguous identity never does.
  for (let attempt = 0; attempt < identityReadAttempts; attempt++) {
    const shown = [...new Set(await readVisibleCodes())];
    const observed = shown.length ? shown : [...codes];
    if (observed.length > 1 || observed.length === 1 && observed[0] !== expected) fail("JD_LOGISTICS_BUSINESS_UNIT_MISMATCH");
    if (observed.length === 1) return observed[0];
    if (attempt < identityReadAttempts - 1) await waitForNext();
  }
  return fail("JD_LOGISTICS_BUSINESS_UNIT_NOT_READY");
}
async function identity(surface: Surface, codes: Set<string>, expected: string) {
  return waitForJdLogisticsIdentity(async () => {
    const text = await visibleText(surface);
    const values = await surface.locator("input:visible:not([type=password])").evaluateAll(elements => elements.map(e => (e as HTMLInputElement).value));
    return (`${text}\n${values.join("\n")}`).match(/\bEBU[A-Za-z0-9]+\b/g) ?? [];
  }, codes, expected);
}
async function setInputDate(surface: Surface, placeholder: string, value: string) {
  const input = surface.getByPlaceholder(placeholder, { exact: true });
  if (await input.count() !== 1) fail("JD_LOGISTICS_DATE_CONTROL_AMBIGUOUS");
  await input.fill(value); await input.press("Tab");
  if (await input.inputValue() !== value) fail("JD_LOGISTICS_DATE_READBACK_FAILED");
}
export async function visibleRangeDates(surface: Surface, start: string, end: string, openPlaceholder: string) {
  const trigger = surface.getByPlaceholder(openPlaceholder, { exact: true });
  if (await trigger.count() !== 1) fail("JD_LOGISTICS_DATE_CONTROL_AMBIGUOUS");
  await trigger.click();
  const picker = surface.locator(".el-date-range-picker:visible");
  if (await picker.count() > 1) fail("JD_LOGISTICS_DATE_CONTROL_AMBIGUOUS");
  // Element's popper may still be mounting/animating after the trigger click.
  // Wait for that same panel once; never retry the click or select a duplicate.
  try { await picker.first().waitFor({ state: "visible", timeout: 10000 }); }
  catch { fail("JD_LOGISTICS_DATE_CONTROL_NOT_READY"); }
  if (await picker.count() !== 1) fail("JD_LOGISTICS_DATE_CONTROL_AMBIGUOUS");
  const left = picker.locator(".el-date-range-picker__content.is-left");
  const month = async () => {
    const text = (await left.locator(".el-date-range-picker__header").innerText()).replace(/\s+/g, " ");
    const found = /(\d{4})\s*年\s*(\d{1,2})\s*月/.exec(text);
    if (!found || Number(found[2]) < 1 || Number(found[2]) > 12) fail("JD_LOGISTICS_CALENDAR_MONTH_NOT_VERIFIED");
    return Number(found[1]) * 12 + Number(found[2]) - 1;
  };
  for (const date of [start, end]) {
    const target = Number(date.slice(0, 4)) * 12 + Number(date.slice(5, 7)) - 1;
    for (let step = 0; await month() !== target; step++) {
      const current = await month();
      if (step >= 24 || Math.abs(current - target) > 24) fail("JD_LOGISTICS_CALENDAR_RANGE_EXCEEDS_LIMIT");
      const button = picker.locator(current < target ? "button.el-icon-arrow-right" : "button.el-icon-arrow-left").filter({ visible: true });
      if (await button.count() !== 1 || !await button.isEnabled()) fail("JD_LOGISTICS_CALENDAR_MONTH_CONTROL_AMBIGUOUS");
      await button.click();
      const expected = current + (current < target ? 1 : -1);
      for (let attempt = 0; await month() !== expected; attempt++) {
        if (attempt >= 10) fail("JD_LOGISTICS_CALENDAR_MONTH_READBACK_FAILED");
        await new Promise(resolve => setTimeout(resolve, 100));
      }
    }
    const cell = left.locator("td.available:not(.prev-month):not(.next-month)").filter({ hasText: new RegExp(`^\\s*${Number(date.slice(8, 10))}\\s*$`) });
    if (await cell.count() !== 1) fail("JD_LOGISTICS_CALENDAR_DAY_AMBIGUOUS");
    await cell.click();
  }
}
async function uniqueVisibleScopeControl(control: Locator, error: string) {
  if (await control.count() > 1) fail(error);
  try { await control.first().waitFor({ state: "visible", timeout: 5000 }); } catch { fail(error); }
  if (await control.count() !== 1 || !await control.isEnabled() || /(?:^|\s)is-disabled(?:\s|$)/.test(await control.getAttribute("class") ?? "")) fail(error);
  return control;
}
async function waitForScopeReadback(check: () => Promise<boolean>, error: string) {
  for (let attempt = 0; attempt < 40; attempt++) {
    if (await check()) return;
    if (attempt < 39) await new Promise(resolve => setTimeout(resolve, 100));
  }
  fail(error);
}
async function ensureScopeTab(surface: Surface, name: string, error: string) {
  const tab = await uniqueVisibleScopeControl(surface.getByRole("tab", { name, exact: true }).filter({ visible: true }), error);
  if (await tab.getAttribute("aria-selected") !== "true") {
    await tab.click();
    await waitForScopeReadback(async () => {
      if (await tab.count() !== 1 || !await tab.isEnabled()) fail(error);
      return await tab.getAttribute("aria-selected") === "true";
    }, error);
  }
}
async function setScope(surface: Surface, options: JdLogisticsExportOptions) {
  if (options.warehouseCode) fail("JD_LOGISTICS_WAREHOUSE_FILTER_NOT_VERIFIED");
  if (options.sourceKind === "flow") {
    await visibleRangeDates(surface, options.rangeStart, logisticsDayAfter(options.rangeEnd, -1), "起始时间");
    if (await surface.getByPlaceholder("起始时间", { exact: true }).inputValue() !== options.rangeStart
      || await surface.getByPlaceholder("结束时间", { exact: true }).inputValue() !== logisticsDayAfter(options.rangeEnd, -1)) fail("JD_LOGISTICS_DATE_READBACK_FAILED");
    await options.assertOwner(); await (await uniqueButton(surface, "查询")).click();
  } else if (options.sourceKind === "inventory_snapshot") {
    const mismatch = "JD_LOGISTICS_SNAPSHOT_GRANULARITY_MISMATCH";
    await ensureScopeTab(surface, "C仓", mismatch); await ensureScopeTab(surface, "明细表", mismatch); await ensureScopeTab(surface, "分仓", mismatch);
    if (logisticsDayAfter(options.rangeStart) !== options.rangeEnd) fail("JD_LOGISTICS_SNAPSHOT_SINGLE_DAY_REQUIRED");
    const date = surface.getByPlaceholder("选择日期", { exact: true });
    if (await date.inputValue() !== options.rangeStart) await setInputDate(surface, "选择日期", options.rangeStart);
    if (await surface.getByRole("tab", { name: "C仓", exact: true }).getAttribute("aria-selected") !== "true"
      || await surface.getByRole("tab", { name: "明细表", exact: true }).getAttribute("aria-selected") !== "true"
      || await surface.getByRole("tab", { name: "分仓", exact: true }).getAttribute("aria-selected") !== "true") fail("JD_LOGISTICS_SNAPSHOT_GRANULARITY_MISMATCH");
  } else if (options.sourceKind === "realtime_inventory") {
    const mismatch = "JD_LOGISTICS_REALTIME_GRANULARITY_MISMATCH";
    await ensureScopeTab(surface, "C仓", mismatch); await ensureScopeTab(surface, "明细表", mismatch);
    if (await surface.getByRole("tab", { name: "C仓", exact: true }).getAttribute("aria-selected") !== "true"
      || await surface.getByRole("tab", { name: "明细表", exact: true }).getAttribute("aria-selected") !== "true") fail("JD_LOGISTICS_REALTIME_GRANULARITY_MISMATCH");
  }
}
export type LogisticsScopeReadback = { label: string; values: string[]; checked: boolean };
export function assertLogisticsFullScope(controls: LogisticsScopeReadback[], options: Pick<JdLogisticsExportOptions, "sourceKind" | "businessUnitCode" | "rangeStart" | "rangeEnd">) {
  if (!controls.length || controls.length > 100) fail("JD_LOGISTICS_SCOPE_READBACK_UNAVAILABLE");
  for (const control of controls) {
    if (control.checked) fail("JD_LOGISTICS_PARTIAL_SCOPE_FILTER");
    const values = control.values.filter(value => value.trim());
    if (/事业部/.test(control.label)) continue; // Separately bound by unique visible identity and the actual export request.
    for (const value of values) {
      if (value === "全部") continue;
      if (options.sourceKind === "shop_products" && /商品状态/.test(control.label) && value === "启用") continue;
      if (/日期|时间/.test(control.label) && [options.rangeStart, logisticsDayAfter(options.rangeEnd, -1)].includes(value)) continue;
      fail("JD_LOGISTICS_PARTIAL_SCOPE_FILTER");
    }
  }
  if (options.sourceKind === "shop_products" && !controls.some(control => /商品状态/.test(control.label) && control.values.length === 1 && control.values[0] === "启用")) fail("JD_LOGISTICS_ENABLED_PRODUCT_SCOPE_MISMATCH");
  if (options.sourceKind === "inventory_snapshot" && !controls.some(control => /仓库状态/.test(control.label) && control.values.length === 1 && control.values[0] === "全部")) fail("JD_LOGISTICS_WAREHOUSE_STATUS_NOT_ALL");
  return logisticsHash(controls);
}
type ScopeReadback = { hash: string; controls: LogisticsScopeReadback[] };
async function readFullScope(surface: Surface, options: JdLogisticsExportOptions): Promise<ScopeReadback> {
  const controls = await surface.locator(".el-form-item:visible").evaluateAll(items => items.map(item => {
    const inputs = [...item.querySelectorAll("input:not([type=password]):not([type=hidden]),textarea")]
      .filter(element => (element as HTMLElement).offsetWidth > 0 || (element as HTMLElement).offsetHeight > 0) as HTMLInputElement[];
    return { label: item.querySelector(".el-form-item__label")?.textContent?.replace(/\s+/g, "").trim() ?? "",
      values: inputs.filter(input => !["checkbox", "radio"].includes(input.type)).map(input => input.value.trim())
        .concat(inputs.filter(input => input.type === "radio" && input.checked).map(input => input.closest("label")?.innerText.trim() ?? "unverified_radio")),
      checked: inputs.some(input => input.type === "checkbox" && input.checked) };
  }));
  return { hash: assertLogisticsFullScope(controls, options), controls };
}
async function fullScopeReadback(surface: Surface, options: JdLogisticsExportOptions) { return (await readFullScope(surface, options)).hash; }
/** JH fills its form a little after showing it. Every state accepted here is a
 * complete scope already; only one read twice in a row can be compared with later. */
export async function settleLogisticsScope(surface: Surface, options: JdLogisticsExportOptions, wait: () => Promise<void> = () => new Promise(resolve => setTimeout(resolve, 250))) {
  let last = await readFullScope(surface, options);
  for (let attempt = 0; attempt < 40; attempt++) {
    await wait();
    const next = await readFullScope(surface, options);
    if (next.hash === last.hash) return next;
    last = next;
  }
  return fail("JD_LOGISTICS_SOURCE_SCOPE_CHANGED");
}
/** Which filters differ, by their labels on the page. Values are reduced to their
 * kind, so the business unit and anything typed there are never written down. */
export function describeScopeChange(before: readonly LogisticsScopeReadback[], after: readonly LogisticsScopeReadback[]) {
  const kinds = (control: LogisticsScopeReadback) => control.values.map(value => !value ? "空" : value === "全部" ? "全部" : "有值").join("/") || "无输入框";
  const changes: Array<{ label: string; before: string; after: string }> = [];
  const labels = [...new Set([...before, ...after].map(control => control.label))];
  for (const label of labels) {
    const [old, now] = [before, after].map(controls => controls.filter(control => control.label === label));
    if (logisticsHash(old) !== logisticsHash(now)) changes.push({ label: label.slice(0, 40), before: old.map(kinds).join(";") || "没有这一项", after: now.map(kinds).join(";") || "没有这一项" });
  }
  return changes.length ? changes.slice(0, 20) : [{ label: "", before: "顺序不同", after: "顺序不同" }];
}
async function selectAllWarehouseStatus(surface: Surface, options: JdLogisticsExportOptions) {
  if (options.sourceKind !== "inventory_snapshot") return;
  const field = surface.locator(".el-form-item:visible").filter({ has: surface.locator(".el-form-item__label", { hasText: /^\s*仓库状态\s*[:：]?\s*$/ }) });
  await selectScopeStatus(surface, field, "全部", "JD_LOGISTICS_WAREHOUSE_STATUS_CONTROL_AMBIGUOUS", "JD_LOGISTICS_WAREHOUSE_STATUS_NOT_ALL");
}
async function selectEnabledProductStatus(surface: Surface) {
  const field = surface.locator(".el-form-item:visible").filter({ has: surface.locator(".el-form-item__label", { hasText: /^\s*商品状态\s*[:：]?\s*$/ }) });
  if (await field.count() === 0) {
    const expand = await uniqueVisibleScopeControl(surface.getByText("展开", { exact: true }).filter({ visible: true }), "JD_LOGISTICS_PRODUCT_STATUS_CONTROL_AMBIGUOUS");
    await expand.click(); // Only open the collapsed advanced area; never toggle an already-visible field.
  }
  await selectScopeStatus(surface, field, "启用", "JD_LOGISTICS_PRODUCT_STATUS_CONTROL_AMBIGUOUS", "JD_LOGISTICS_ENABLED_PRODUCT_SCOPE_MISMATCH");
}
async function selectScopeStatus(surface: Surface, field: Locator, value: "全部" | "启用", ambiguous: string, mismatch: string) {
  await uniqueVisibleScopeControl(field, ambiguous);
  const input = await uniqueVisibleScopeControl(field.locator("input:visible"), ambiguous);
  if (await input.inputValue() !== value) {
    await input.click();
    const panel = await uniqueVisibleScopeControl(surface.locator(".el-select-dropdown:visible"), ambiguous);
    const option = await uniqueVisibleScopeControl(panel.locator(".el-select-dropdown__item:visible").filter({ hasText: value === "全部" ? /^\s*全部\s*$/ : /^\s*启用\s*$/ }), ambiguous);
    await option.click();
    await waitForScopeReadback(async () => {
      if (await input.count() !== 1 || !await input.isEnabled()) fail(ambiguous);
      return await input.inputValue() === value;
    }, mismatch);
  }
  if (await input.inputValue() !== value) fail(mismatch);
}
/** Set only the observed product/JH scope controls, then validate the complete
 * visible scope. Shared by the real exporter and read-only source probes. */
export async function prepareJdLogisticsSourceScope(surface: Surface, options: JdLogisticsExportOptions) {
  return (await prepareSourceScope(surface, options)).hash;
}
async function prepareSourceScope(surface: Surface, options: JdLogisticsExportOptions): Promise<ScopeReadback> {
  if (options.warehouseCode) fail("JD_LOGISTICS_WAREHOUSE_FILTER_NOT_VERIFIED");
  if (options.sourceKind === "shop_products") {
    if (options.sourceStatus !== "enabled") fail("JD_LOGISTICS_ENABLED_PRODUCT_SCOPE_MISMATCH");
    await selectEnabledProductStatus(surface);
  } else if (options.sourceKind === "realtime_inventory" || options.sourceKind === "inventory_snapshot") {
    await setScope(surface, options); await selectAllWarehouseStatus(surface, options);
    return settleLogisticsScope(surface, options);
  } else fail("JD_LOGISTICS_SCOPE_SOURCE_NOT_SUPPORTED");
  return readFullScope(surface, options);
}
async function displayedRowCounts(surface: Surface) {
  return [...new Set([...(await visibleText(surface)).matchAll(/共\s*([\d,]+)\s*条/g)].map(match => Number(match[1].replaceAll(",", ""))))];
}
async function sourceRowCount(surface: Surface) {
  const counts = await displayedRowCounts(surface);
  if (counts.length !== 1 || !Number.isSafeInteger(counts[0]) || counts[0] < 1 || counts[0] > 20000) fail("JD_LOGISTICS_SOURCE_ROW_COUNT_UNPROVEN");
  return counts[0];
}
export async function confirmLogisticsSourceReadiness(page: Page, surface: Surface, options: JdLogisticsExportOptions, expected: number, scopeHash: string) {
  if (options.sourceKind === "inventory_snapshot") {
    // Snapshot export uses the current full filters, independently of the
    // rendered list. A late default query can overwrite that list's count.
    // Keep the exact fresh API total for the downloaded workbook check.
    if (await fullScopeReadback(surface, options) !== scopeHash) fail("JD_LOGISTICS_SOURCE_SCOPE_CHANGED");
    return;
  }
  let stable = 0;
  for (let attempt = 0; attempt < 60; attempt++) {
    let count: number | undefined;
    try { count = await sourceRowCount(surface); } catch { /* Initial Vue render may still show the preceding count. */ }
    if (count === expected && await fullScopeReadback(surface, options) === scopeHash) stable++; else stable = 0;
    if (stable >= 2) return;
    await page.waitForTimeout(250);
  }
  fail("JD_LOGISTICS_SOURCE_COUNT_UNSTABLE");
}
export type RealtimeQueryEvidence = NonNullable<LogisticsExportManifest["queryEvidence"]>;
/** `displayed` lists what the page showed after the wait; empty means no readable total. */
export type RealtimeCountRecord = {
  version: 1; outcome: "requerying" | "matched_after_requery" | "download_row_count_gate" | "scope_changed_again";
  checks: Array<{ apiTotal: number; displayed: number[]; observedAt: string; scopeChanges?: ReturnType<typeof describeScopeChange> }>;
};
/**
 * Realtime inventory only. The rendered total can lag behind or be overwritten
 * by the page's own default query, so a mismatch is queried once more. If it
 * still differs, the export may proceed: the downloaded workbook must hold
 * exactly the returned API total or nothing is imported. A form that filled in
 * late differs from the one compared with although both are complete: the scope
 * is then set and read again before that same second query, once. The scope
 * filters are never relaxed: every read must be complete, both queries and the
 * export must carry the exact full-scope request, and a second change or a
 * failed second query still stops before any export.
 */
export async function confirmRealtimeInventoryCount(input: {
  page: Page; surface: Surface; options: JdLogisticsExportOptions; scope: ScopeReadback; first: RealtimeQueryEvidence;
  rescope: () => Promise<ScopeReadback>; requery: () => Promise<RealtimeQueryEvidence>; record: (value: RealtimeCountRecord) => Promise<void>;
}): Promise<{ evidence: RealtimeQueryEvidence; scopeHash: string }> {
  const { page, surface, options } = input;
  if (options.sourceKind !== "realtime_inventory") fail("JD_LOGISTICS_JH_SOURCE_INVALID");
  let scope = input.scope;
  const checks: RealtimeCountRecord["checks"] = [];
  const check = async (evidence: RealtimeQueryEvidence): Promise<"matched" | "count" | "scope"> => {
    try { await confirmLogisticsSourceReadiness(page, surface, options, evidence.total, scope.hash); return "matched"; }
    catch (error) { if (!(error instanceof Error) || error.message !== "JD_LOGISTICS_SOURCE_COUNT_UNSTABLE") throw error; }
    const current = await readFullScope(surface, options), changed = current.hash !== scope.hash;
    const displayed = (await displayedRowCounts(surface).catch(() => [] as number[])).slice(0, 10);
    checks.push({ apiTotal: evidence.total, displayed, observedAt: new Date().toISOString(), ...(changed ? { scopeChanges: describeScopeChange(scope.controls, current.controls) } : {}) });
    return changed ? "scope" : "count";
  };
  const first = await check(input.first);
  if (first === "matched") return { evidence: input.first, scopeHash: scope.hash };
  await input.record({ version: 1, outcome: "requerying", checks });
  if (first === "scope") scope = await input.rescope();
  const evidence = await input.requery(), second = await check(evidence);
  await input.record({ version: 1, outcome: second === "matched" ? "matched_after_requery" : second === "scope" ? "scope_changed_again" : "download_row_count_gate", checks });
  if (second === "scope") fail("JD_LOGISTICS_SOURCE_SCOPE_CHANGED");
  return { evidence, scopeHash: scope.hash };
}
export function assertJhExportRequest(body: unknown, options: JdLogisticsExportOptions) {
  const expected = jhLogisticsExportRequest(options);
  if (!body || typeof body !== "object" || Array.isArray(body) || logisticsHash(body) !== logisticsHash(expected)) fail("JD_LOGISTICS_EXPORT_REQUEST_SCOPE_MISMATCH");
  return logisticsHash(expected);
}
function watchJhFreshQuery(page: Page, options: JdLogisticsExportOptions) {
  const kind = options.sourceKind;
  if (kind !== "realtime_inventory" && kind !== "inventory_snapshot") fail("JD_LOGISTICS_JH_SOURCE_INVALID");
  const requestHash = logisticsHash(jhLogisticsQueryRequest(options));
  let ready = false, closed = false;
  let resolve!: (value: { requestHash: string; total: number; observedAt: string }) => void, reject!: (error: Error) => void;
  const promise = new Promise<{ requestHash: string; total: number; observedAt: string }>((yes, no) => { resolve = yes; reject = no; }); void promise.catch(() => undefined);
  const timer = setTimeout(() => reject(new Error("JD_LOGISTICS_JH_FRESH_QUERY_UNPROVEN")), 45000);
  const observe = (response: Response) => {
    if (closed || response.url() !== jhQueryEndpoints[kind] || response.request().method() !== "POST") return;
    void (async () => {
      const request = response.request().postDataJSON();
      if (logisticsHash(request) !== requestHash) return; // The default enabled-warehouse query is not the declared all-warehouse snapshot.
      if (response.status() !== 200) fail("JD_LOGISTICS_JH_FRESH_QUERY_UNPROVEN");
      const raw = await response.text(); if (Buffer.byteLength(raw) > 2 * 1024 * 1024) fail("JD_LOGISTICS_JH_FRESH_QUERY_UNPROVEN");
      const total = jhLogisticsQueryTotal(JSON.parse(raw), request, options);
      if (!closed) { ready = true; clearTimeout(timer); resolve({ requestHash, total, observedAt: new Date().toISOString() }); }
    })().catch(() => reject(new Error("JD_LOGISTICS_JH_FRESH_QUERY_UNPROVEN")));
  };
  page.on("response", observe);
  return { promise, ready: () => ready, close: () => { closed = true; clearTimeout(timer); page.off("response", observe); } };
}
/** Only reads the list, so an incomplete answer (seen on and off since 2026-12-20,
 * cause unknown) is read again. What each incomplete one looked like, numbers and
 * flags only, stays in `task-list-readiness.json`; nothing else is retried. */
export async function settleJhTaskPage<Result>(read: () => Promise<Result>, options: {
  describe: () => Record<string, unknown>; record: (attempts: Record<string, unknown>[]) => Promise<void>; wait?: () => Promise<void>; attempts?: number;
}): Promise<Result> {
  const incomplete: Record<string, unknown>[] = [];
  for (let attempt = 1; ; attempt++) {
    try { return await read(); } catch (error) {
      if (!(error instanceof Error) || error.message !== "JD_LOGISTICS_JH_TASK_PAGE_INCOMPLETE") throw error;
      incomplete.push({ attempt, at: new Date().toISOString(), ...options.describe() });
      await options.record(incomplete).catch(() => undefined);
      if (attempt >= (options.attempts ?? 4)) throw error;
      await (options.wait ?? (() => new Promise(resolve => setTimeout(resolve, 2000))))();
    }
  }
}
/** Page-shape facts of a task list answer. Never file names, links or identities. */
export function describeJhTaskPage(payload: unknown, body: unknown) {
  const shape = (value: unknown) => typeof value === "number" || typeof value === "boolean" || value === null ? value : typeof value;
  const answer = (payload && typeof payload === "object" ? payload : {}) as Record<string, unknown>;
  const request = (body && typeof body === "object" ? body : {}) as Record<string, unknown>;
  return { success: shape(answer.success), total: shape(answer.total), pages: shape(answer.pages), pageNum: shape(answer.pageNum), pageSize: shape(answer.pageSize),
    rows: Array.isArray(answer.data) ? answer.data.length : shape(answer.data),
    requestPageNum: shape(request.pageNum), requestPageSize: shape(request.pageSize), requestFieldCount: Object.keys(request).length };
}
async function readJhTaskPage(page: Page, options: JdLogisticsExportOptions) {
  let last: Record<string, unknown> = {};
  return settleJhTaskPage(() => readJhTaskPageOnce(page, options, (payload, body) => { last = describeJhTaskPage(payload, body); }), {
    describe: () => last, record: value => writeJsonDurable(path.join(options.downloadDirectory, "task-list-readiness.json"), value) });
}
async function readJhTaskPageOnce(page: Page, options: JdLogisticsExportOptions, observe: (payload: unknown, body: unknown) => void) {
  await options.assertOwner();
  const pending = page.waitForResponse(response => response.url() === jhListEndpoint && response.request().method() === "POST", { timeout: 20000 });
  void pending.catch(() => undefined);
  if (page.url() === jhDownloadCenter) await page.reload({ waitUntil: "domcontentloaded", timeout: 30000 });
  else await page.goto(jhDownloadCenter, { waitUntil: "domcontentloaded", timeout: 30000 });
  const response = await pending;
  if (response.status() !== 200) fail("JD_LOGISTICS_JH_TASK_LIST_UNAVAILABLE");
  const raw = await response.text();
  if (Buffer.byteLength(raw) > 256 * 1024) fail("JD_LOGISTICS_JH_TASK_LIST_TOO_LARGE");
  let payload: unknown, body: unknown;
  try { payload = JSON.parse(raw); body = response.request().postDataJSON(); } catch { return fail("JD_LOGISTICS_JH_TASK_LIST_INVALID"); }
  observe(payload, body);
  return parseJhLogisticsTaskPage(payload, body);
}
export async function downloadJhLogisticsFile(page: Page, rawUrl: string | null, target: string) {
  const url = jhLogisticsDownloadUrl(rawUrl);
  const session = await page.context().newCDPSession(page);
  let blocked = false;
  const gate = (event: { requestId: string; request: { url: string } }) => {
    void (async () => {
      if (new URL(event.request.url).origin !== "https://s3.cn-north-1.jdcloud-oss.com") {
        blocked = true; await session.send("Fetch.failRequest", { requestId: event.requestId, errorReason: "BlockedByClient" });
      } else await session.send("Fetch.continueRequest", { requestId: event.requestId });
    })().catch(() => { blocked = true; });
  };
  session.on("Fetch.requestPaused", gate);
  try {
    // CDP Request-stage interception also sees redirect requests before the
    // browser connects. A final-URL check alone would be too late.
    await session.send("Fetch.enable", { patterns: [{ urlPattern: "*", resourceType: "Document", requestStage: "Request" }] });
    const pending = page.waitForEvent("download", { timeout: 45000 }); void pending.catch(() => undefined);
    const navigation = page.goto(url, { waitUntil: "commit", timeout: 45000 }).catch(error => {
      if (!/net::ERR_ABORTED|Download is starting/i.test(error instanceof Error ? error.message : "")) fail("JD_LOGISTICS_BROWSER_DOWNLOAD_NAVIGATION_FAILED");
      return null;
    });
    const [file] = await Promise.all([pending, navigation]);
    if (blocked || new URL(file.url()).origin !== "https://s3.cn-north-1.jdcloud-oss.com" || await file.failure()) fail("JD_LOGISTICS_BROWSER_DOWNLOAD_FAILED");
    await file.saveAs(target);
  } catch { fail("JD_LOGISTICS_BROWSER_DOWNLOAD_FAILED"); }
  finally { session.off("Fetch.requestPaused", gate); await session.send("Fetch.disable").catch(() => undefined); await session.detach().catch(() => undefined); }
}
async function clickExport(surface: Surface, options: JdLogisticsExportOptions) {
  await options.assertOwner();
  const buttonName = options.sourceKind === "flow" ? "导出" : options.sourceKind === "shop_products" ? "批量导出商品" : "下载报表";
  await (await uniqueButton(surface, buttonName)).click();
  if (options.sourceKind === "inventory_snapshot") {
    const dialog = surface.getByRole("dialog", { name: "按周期导出" });
    await dialog.waitFor({ state: "visible", timeout: 10000 });
    const start = dialog.getByPlaceholder("开始日期", { exact: true });
    await visibleRangeDates(surface, options.rangeStart, options.rangeStart, "开始日期");
    if (await start.inputValue() !== options.rangeStart || await dialog.getByPlaceholder("结束日期", { exact: true }).inputValue() !== options.rangeStart) fail("JD_LOGISTICS_DATE_READBACK_FAILED");
    await options.assertOwner(); await (await uniqueButton(surface, /^导\s*出$/)).click();
  }
}
export async function awaitJhLogisticsTask(options: {
  baseline: JhLogisticsTaskPage; scope: JdLogisticsExportOptions; submittedAt: string;
  readPage: () => Promise<JhLogisticsTaskPage>; persistBound: (task: JhLogisticsTask) => Promise<void>;
  assertOwner: () => Promise<void>; now?: () => Date; wait?: () => Promise<void>; attempts?: number;
}) {
  const now = options.now ?? (() => new Date());
  let bound: JhLogisticsTask | undefined;
  for (let attempt = 0; attempt < (options.attempts ?? 90); attempt++) {
    await options.assertOwner();
    const page = await options.readPage();
    const candidate = selectJhLogisticsTask(page, options.baseline, options.scope, { submittedAt: options.submittedAt, observedAt: now().toISOString() }, bound?.id);
    if (candidate) {
      if (bound && jhLogisticsTaskIdentity(candidate) !== jhLogisticsTaskIdentity(bound)) fail("JD_LOGISTICS_DOWNLOAD_TASK_CHANGED");
      if (!bound) { bound = candidate; await options.persistBound(bound); }
      if (candidate.filesStatus === 100) {
        const fresh = selectJhLogisticsTask(await options.readPage(), options.baseline, options.scope,
          { submittedAt: options.submittedAt, observedAt: now().toISOString() }, bound.id);
        if (!fresh || fresh.filesStatus !== 100 || jhLogisticsTaskIdentity(fresh) !== jhLogisticsTaskIdentity(bound)) fail("JD_LOGISTICS_DOWNLOAD_TASK_CHANGED");
        jhLogisticsDownloadUrl(fresh.filesUrl); return fresh;
      }
    }
    await (options.wait ?? (() => new Promise(resolve => setTimeout(resolve, 1000))))();
  }
  return fail("JD_LOGISTICS_DOWNLOAD_TASK_NOT_CONFIRMED");
}
async function observedJhExport(page: Page, surface: Surface, options: JdLogisticsExportOptions) {
  const kind = options.sourceKind;
  if (kind !== "realtime_inventory" && kind !== "inventory_snapshot") return fail("JD_LOGISTICS_JH_SOURCE_INVALID");
  const endpoint = jhExportEndpoints[kind];
  const requests: Array<{ request: ReturnType<Response["request"]>; at: string }> = [];
  const record = (request: ReturnType<Response["request"]>) => {
    if (request.url() === endpoint && request.method() === "POST") requests.push({ request, at: new Date().toISOString() });
  };
  page.on("request", record);
  const pending = page.waitForResponse(response => response.url() === endpoint && response.request().method() === "POST", { timeout: 30000 });
  void pending.catch(() => undefined);
  try {
    const response = await settleLogisticsExportSubmission(() => clickExport(surface, options), pending, () => requests.length);
    if (requests.length !== 1 || requests[0].request !== response.request() || response.status() !== 200) fail("JD_LOGISTICS_EXPORT_SUBMISSION_UNPROVEN");
    const requestHash = assertJhExportRequest(response.request().postDataJSON(), options);
    const raw = await response.text(); if (Buffer.byteLength(raw) > 64 * 1024) fail("JD_LOGISTICS_EXPORT_SUBMISSION_UNPROVEN");
    let payload: { data?: unknown }; try { payload = JSON.parse(raw); } catch { return fail("JD_LOGISTICS_EXPORT_SUBMISSION_UNPROVEN"); }
    if (payload.data !== true) fail("JD_LOGISTICS_EXPORT_SUBMISSION_UNPROVEN");
    return { observedBusinessUnitCode: options.businessUnitCode, requestedAt: requests[0].at, requestHash };
  } finally { page.off("request", record); }
}
export async function resetJhSourceDocument(page: Page) {
  // A JH hash-route return may expose a source iframe that is about to detach.
  // Finish discarding that document before observing any fresh source query.
  await page.goto("about:blank", { waitUntil: "domcontentloaded", timeout: 30000 });
  if (page.url() !== "about:blank" || page.frames().length !== 1) fail("JD_LOGISTICS_JH_DOCUMENT_NOT_RESET");
}
async function exportJhSource(page: Page, options: JdLogisticsExportOptions, manifestPath: string, identityHash: string, navigate: () => Promise<Surface>, observedCodes: Set<string>) {
  const first = await readJhTaskPage(page, options), baseline = await readJhTaskPage(page, options);
  if (logisticsHash(first.records.map(jhLogisticsTaskIdentity)) !== logisticsHash(baseline.records.map(jhLogisticsTaskIdentity))
    || first.total !== baseline.total) fail("JD_LOGISTICS_TASK_BASELINE_UNSTABLE");
  await options.assertOwner();
  await resetJhSourceDocument(page);
  const fresh = watchJhFreshQuery(page, options);
  let surface: Surface, fullScopeHash: string, count: number, observedBusinessUnitCode: string;
  let queryEvidence: { requestHash: string; total: number; observedAt: string };
  try {
    observedCodes.clear(); surface = await navigate();
    observedBusinessUnitCode = await identity(surface, observedCodes, options.businessUnitCode);
    const scope = await prepareSourceScope(surface, options);
    fullScopeHash = scope.hash;
    // The response observer was installed before navigation. Realtime may
    // legitimately satisfy it through its one fresh initial query.
    if (!fresh.ready()) { await options.assertOwner(); await (await uniqueButton(surface, "查询")).click(); }
    queryEvidence = await fresh.promise;
    if (options.sourceKind === "realtime_inventory") {
      const confirmed = await confirmRealtimeInventoryCount({ page, surface, options, scope, first: queryEvidence,
        rescope: async () => { await options.assertOwner(); return prepareSourceScope(surface, options); },
        requery: async () => {
          fresh.close();
          const again = watchJhFreshQuery(page, options);
          try { await options.assertOwner(); await (await uniqueButton(surface, "查询")).click(); return await again.promise; }
          finally { again.close(); }
        },
        record: value => writeJsonDurable(path.join(options.downloadDirectory, "count-readiness.json"), value) });
      queryEvidence = confirmed.evidence; fullScopeHash = confirmed.scopeHash;
    } else await confirmLogisticsSourceReadiness(page, surface, options, queryEvidence.total, fullScopeHash);
    count = queryEvidence.total;
  } finally { fresh.close(); }
  const manifest: LogisticsExportManifest = { version: 2, identity: identityHash, stage: "baseline", runId: options.runId, executionId: options.executionId,
    operationId: options.operationId, baseline: baseline.records.map(task => String(task.id)), observedBusinessUnitCode, expectedRowCount: count, fullScopeHash, queryEvidence };
  await writeJsonDurable(manifestPath, manifest); await options.assertOwner();
  manifest.stage = "submitting"; manifest.submittedAt = new Date().toISOString(); await writeJsonDurable(manifestPath, manifest);
  // Only this browser's one actual source export response can advance the intent.
  manifest.requestEvidence = await observedJhExport(page, surface, options);
  manifest.stage = "submitted"; await writeJsonDurable(manifestPath, manifest);
  const selected = await awaitJhLogisticsTask({ baseline, scope: options, submittedAt: manifest.requestEvidence.requestedAt,
    readPage: () => readJhTaskPage(page, options), assertOwner: options.assertOwner, persistBound: async task => {
      manifest.taskIdentity = `jh:${task.id}`;
      manifest.taskEvidence = { id: task.id, taskBusinessUnitCode: task.deptNo, bindingMode: "fresh_request_and_unique_task", immutableHash: jhLogisticsTaskIdentity(task) };
      await writeJsonDurable(manifestPath, manifest);
    } });
  await options.assertOwner();
  const filePath = path.join(options.downloadDirectory, "source.xlsx");
  await downloadJhLogisticsFile(page, selected.filesUrl, filePath);
  const bytes = new Uint8Array(await readFile(filePath));
  if (!bytes.length || bytes.length > JD_LOGISTICS_MAX_FILE_BYTES || bytes[0] !== 0x50 || bytes[1] !== 0x4b) fail("JD_LOGISTICS_DOWNLOAD_NOT_XLSX");
  const collectedAt = manifest.requestEvidence.requestedAt;
  const rows = parseJdLogisticsSourceFile(bytes, options.sourceKind, options.businessUnitCode, { ...collectionDateContext(options), collectedAt, allowDeclaredBusinessUnit: true });
  if (rows.length !== count) fail("JD_LOGISTICS_EXPORT_ROW_COUNT_NOT_CONFIRMED");
  const result: JdLogisticsExportResult = { filePath, taskIdentity: manifest.taskIdentity!, complete: true, browserClosed: true, collectedAt,
    sourceAsOf: options.rangeStart, identityEvidence: { observedBusinessUnitCode, observedAt: collectedAt,
      sourceUrl: jdLogisticsSourceUrls[options.sourceKind], storeKey: options.store.storeKey },
    scope: { sourceKind: options.sourceKind, departmentId: options.departmentId, businessUnitCode: options.businessUnitCode,
      rangeStart: options.rangeStart, rangeEnd: options.rangeEnd, warehouseCode: options.warehouseCode }, contractVersion: options.contractVersion };
  manifest.filePath = filePath; manifest.rawFileHash = digest(bytes); manifest.byteSize = bytes.length;
  return { manifest, result };
}
function productTaskQueue(page: Page) {
  let closed = false;
  const queued: Array<Array<Record<string, unknown>> | Error> = [];
  let waiting: ((value: Array<Record<string, unknown>> | Error) => void) | undefined;
  const publish = (value: Array<Record<string, unknown>> | Error) => {
    if (closed) return;
    if (waiting) { const resolve = waiting; waiting = undefined; resolve(value); }
    else if (queued.length < 32) queued.push(value);
    else { queued.length = 0; queued.push(new Error("JD_LOGISTICS_PRODUCTS_TASK_QUEUE_OVERFLOW")); }
  };
  const observe = (response: Response) => {
    if (response.url() !== productTaskEndpoint) return;
    if (response.request().method() !== "POST") { publish(new Error("JD_LOGISTICS_PRODUCTS_TASK_QUERY_MISMATCH")); return; }
    void (async () => {
      if (response.status() !== 200) fail("JD_LOGISTICS_PRODUCTS_TASK_LIST_UNAVAILABLE");
      const raw = await response.text(); if (Buffer.byteLength(raw) > 512 * 1024) fail("JD_LOGISTICS_PRODUCTS_TASK_LIST_TOO_LARGE");
      publish(parseProductLogisticsTaskPage(JSON.parse(raw), response.request().postDataJSON(), response.request().method()));
    })().catch(() => publish(new Error("JD_LOGISTICS_PRODUCTS_TASK_LIST_UNVERIFIED")));
  };
  page.on("response", observe);
  return { close: () => { closed = true; page.off("response", observe); }, next: async () => {
    const value = queued.shift() ?? await new Promise<Array<Record<string, unknown>> | Error>(resolve => {
      const timeout = setTimeout(() => { waiting = undefined; resolve(new Error("JD_LOGISTICS_PRODUCTS_TASK_NOT_CONFIRMED")); }, 30000);
      waiting = value => { clearTimeout(timeout); resolve(value); };
    });
    if (value instanceof Error) throw value; return value;
  } };
}
export function productDownloadWatch(page: Page, context: BrowserContext) {
  const files = new Set<Download>(); const pages = new Set<Page>(); let closed = false;
  const record = (file: Download) => { if (!closed) files.add(file); };
  const attach = (candidate: Page) => { if (!closed && !pages.has(candidate)) { pages.add(candidate); candidate.on("download", record); } };
  const popup = (candidate: Page) => attach(candidate);
  const contextPage = (candidate: Page) => { void candidate.opener().then(opener => { if (opener === page) attach(candidate); }).catch(() => undefined); };
  attach(page); page.on("popup", popup); context.on("page", contextPage);
  return { close: () => { closed = true; page.off("popup", popup); context.off("page", contextPage); for (const candidate of pages) candidate.off("download", record); },
    take: async () => {
      const deadline = Date.now() + 45000;
      while (!files.size && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 100));
      if (files.size !== 1) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_AMBIGUOUS");
      return [...files][0];
    }, assertUnique: () => { if (files.size !== 1) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_AMBIGUOUS"); } };
}
/** The verified address is fixed and a GET changes nothing at JD, so a network
 * failure may be fetched once more. The export itself is never resubmitted. */
const flowDownloadAttempts = 2;
const flowDownloadTimeoutMs = 90_000;
type FlowDownloader = Pick<APIRequestContext, "get">;
function flowDownloadWatch(page: Page, context: BrowserContext, downloader: FlowDownloader) {
  const files = new Set<Download>(), pages = new Set<Page>(); let closed = false, overflow = false;
  const record = (file: Download) => {
    // The file is fetched by Node; the page's own download would keep Chrome from exiting.
    if (typeof file.cancel === "function") void file.cancel().catch(() => undefined);
    if (closed) return;
    if (files.size >= 32) overflow = true; else files.add(file);
  };
  const attach = (candidate: Page) => {
    if (!closed && !pages.has(candidate)) { pages.add(candidate); candidate.on("download", record); }
  };
  // This is the dedicated logistics context. Attach synchronously, before a
  // popup can start downloading; awaiting opener() can miss that first event.
  attach(page); page.on("popup", attach); context.on("page", attach);
  const assertAttachment = (attachment: string) => {
    if (overflow) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_AMBIGUOUS");
    if ([...files].some(file => file.url() !== attachment)) fail("JD_LOGISTICS_FLOW_ATTACHMENT_DOWNLOAD_MISMATCH");
  };
  return { assertAttachment, close: () => {
    closed = true; page.off("popup", attach); context.off("page", attach);
    for (const candidate of pages) candidate.off("download", record);
  }, save: async (attachment: string, filePath: string) => {
    for (let attempt = 1; ; attempt++) {
      assertAttachment(attachment);
      try {
        // Use this context's cookies, but never replay the export POST or follow
        // redirects (even to another path on the same origin).
        const response = await downloader.get(attachment, { timeout: flowDownloadTimeoutMs, maxRedirects: 0, maxRetries: 0 });
        try {
          if (response.status() !== 200 || response.url() !== attachment) fail("JD_LOGISTICS_FLOW_ATTACHMENT_DOWNLOAD_MISMATCH");
          const length = response.headers()["content-length"];
          if (length !== undefined && (!/^\d+$/.test(length) || Number(length) > JD_LOGISTICS_MAX_FILE_BYTES)) fail("JD_LOGISTICS_FLOW_ATTACHMENT_DOWNLOAD_MISMATCH");
          const bytes = await response.body();
          if (!bytes.length || bytes.length > JD_LOGISTICS_MAX_FILE_BYTES) fail("JD_LOGISTICS_FLOW_ATTACHMENT_DOWNLOAD_MISMATCH");
          assertAttachment(attachment);
          await writeFile(filePath, bytes);
          assertAttachment(attachment);
          return;
        } finally { await response.dispose(); }
      } catch (error) {
        // A refused or different file is final; only a transport failure repeats.
        if (logisticsCode(error)) throw error;
        if (attempt < flowDownloadAttempts) continue;
        fail(/timeout|timed out/i.test(error instanceof Error ? error.message : "")
          ? "JD_LOGISTICS_FLOW_ATTACHMENT_DOWNLOAD_TIMEOUT" : "JD_LOGISTICS_FLOW_ATTACHMENT_DOWNLOAD_FAILED");
      }
    }
  } };
}
/** Playwright's request API runs outside Chrome and ignores its PAC, so the flow
 * file needs the direct route separately, with the same cookies for that URL. */
async function directFlowDownloader(context: BrowserContext, route: JdLogisticsDirectRoute): Promise<FlowDownloader> {
  const { request } = await import("playwright-core");
  return { get: async (url, requestOptions) => {
    const api = await request.newContext({ proxy: { server: route.proxyServer }, storageState: { cookies: await context.cookies(url), origins: [] } });
    try {
      const response = await api.get(url, requestOptions);
      const dispose = response.dispose.bind(response);
      response.dispose = async () => { try { await dispose(); } finally { await api.dispose(); } };
      return response;
    } catch (error) { await api.dispose().catch(() => undefined); throw error; }
  } };
}
function allowedProductAttachment(url: string) {
  try {
    const parsed = new URL(url);
    return parsed.origin === "https://s3.cn-north-1.jdcloud-oss.com" && !parsed.username && !parsed.password && !parsed.hash
      && /^\/ka-admin-web\/report\/shop_goods_task_list_report-[^/?#\\]+\.csv$/.test(parsed.pathname);
  } catch { return false; }
}
export async function assertProductLogisticsDownloadBytes(downloadUrl: string, boundUrl: string, bytes: Uint8Array, responses: Response[]) {
  let download: URL, bound: URL;
  try { download = new URL(downloadUrl); bound = new URL(boundUrl); } catch { return fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_TASK_MISMATCH"); }
  if (!allowedProductAttachment(bound.href) || !bytes.length || bytes.length > JD_LOGISTICS_MAX_FILE_BYTES) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_TASK_MISMATCH");
  if (download.protocol !== "blob:") {
    if (download.href !== bound.href) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_TASK_MISMATCH");
    return;
  }
  if (download.origin !== "https://scsw.jdl.com") fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_TASK_MISMATCH");
  const matching = () => responses.filter(response => response.url() === bound.href && response.request().method() === "GET");
  const observed = matching();
  if (observed.length !== 1 || observed[0].status() !== 200) fail("JD_LOGISTICS_PRODUCTS_ATTACHMENT_GET_UNPROVEN");
  const declaredLength = observed[0].headers()["content-length"];
  if (declaredLength !== undefined && (!/^\d+$/.test(declaredLength) || Number(declaredLength) > JD_LOGISTICS_MAX_FILE_BYTES)) fail("JD_LOGISTICS_PRODUCTS_ATTACHMENT_GET_UNPROVEN");
  // Only the now-bound response body is read. No replay, fetch or signed URL is persisted.
  let attachment: Buffer;
  try { attachment = await observed[0].body(); } catch { return fail("JD_LOGISTICS_PRODUCTS_ATTACHMENT_GET_UNPROVEN"); }
  if (!attachment.length || attachment.length > JD_LOGISTICS_MAX_FILE_BYTES || attachment.length !== bytes.length || digest(attachment) !== digest(bytes)
    || matching().length !== 1) fail("JD_LOGISTICS_PRODUCTS_ATTACHMENT_BYTES_MISMATCH");
}
export function productDownloadProof(context: BrowserContext) {
  const records: Array<{ endpoint: "ack" | "url"; taskId: string; request: unknown; pending: boolean; response?: unknown }> = [];
  const attachments: Response[] = [];
  let closed = false, invalid = false;
  const observe = (response: Response) => {
    if (closed) return;
    if (response.request().method() === "GET" && allowedProductAttachment(response.url())) {
      if (attachments.length >= 32) invalid = true; else attachments.push(response);
      return;
    }
    const endpoint = response.url() === productDownloadEndpoint ? "ack" : response.url() === productAttachmentEndpoint ? "url" : null;
    if (!endpoint || response.request().method() !== "POST" || closed) return;
    // Headers are already an observed proof attempt. Register its raw request
    // identity synchronously so a slow duplicate body cannot disappear at close.
    let record: (typeof records)[number];
    try {
      const request = response.request().postDataJSON();
      if (records.length >= 32 || !Array.isArray(request) || request.length !== 1 || !request[0] || typeof request[0] !== "object" || Array.isArray(request[0])) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
      const allowed = endpoint === "ack" ? ["taskId"] : ["downloadUrl", "id"];
      if (Object.keys(request[0]).some(key => !allowed.includes(key))) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
      record = { endpoint, taskId: exactNumericId(endpoint === "ack" ? request[0].taskId : request[0].id), request, pending: true };
      records.push(record);
    } catch { invalid = true; return; }
    void (async () => {
      if (response.status() !== 200) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
      const raw = await response.text(); if (Buffer.byteLength(raw) > 64 * 1024) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
      if (!closed) {
        record.response = JSON.parse(raw); record.pending = false;
      }
    })().catch(() => { invalid = true; });
  };
  context.on("response", observe);
  return { close: () => { closed = true; context.off("response", observe); records.length = 0; attachments.length = 0; }, take: async (taskId: string) => {
    taskId = exactNumericId(taskId);
    const deadline = Date.now() + 45000;
    while (Date.now() < deadline) {
      if (closed || invalid) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
      const matching = records.filter(record => record.taskId === taskId);
      const ack = matching.filter(record => record.endpoint === "ack"), attachment = matching.filter(record => record.endpoint === "url");
      if (ack.length > 1 || attachment.length > 1) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_AMBIGUOUS");
      if (ack.length === 1 && attachment.length === 1 && !ack[0].pending && !attachment[0].pending) {
        const ackHash = productLogisticsDownloadAck(ack[0].response, ack[0].request, taskId);
        const url = productLogisticsDownloadAttachment(attachment[0].response, attachment[0].request, taskId);
        const assertStillUnique = () => {
          const current = records.filter(record => record.taskId === taskId);
          if (current.filter(record => record.endpoint === "ack").length !== 1 || current.filter(record => record.endpoint === "url").length !== 1) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_AMBIGUOUS");
          if (current.some(record => record.pending)) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
        };
        return { url, bindingHash: logisticsHash({ taskId, ackHash, attachmentHash: logisticsHash(url) }),
          assertDownload: async (downloadUrl: string, bytes: Uint8Array) => {
            if (closed || invalid) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
            assertStillUnique();
            await assertProductLogisticsDownloadBytes(downloadUrl, url, bytes, attachments);
            assertStillUnique();
            if (closed || invalid) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_UNAVAILABLE");
          } };
      }
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    return fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_PROOF_MISSING");
  } };
}
async function exportEnabledProducts(page: Page, context: BrowserContext, surface: Surface, options: JdLogisticsExportOptions, manifestPath: string, identityHash: string, observedCodes: Set<string>) {
  if (options.sourceStatus !== "enabled") fail("JD_LOGISTICS_ENABLED_PRODUCT_SCOPE_MISMATCH");
  const fullScopeHash = await prepareJdLogisticsSourceScope(surface, options);
  await options.assertOwner();
  const queryPending = page.waitForResponse(response => response.url() === productQueryEndpoint && response.request().method() === "POST", { timeout: 30000 }); void queryPending.catch(() => undefined);
  await (await uniqueButton(surface, "查询")).click(); const queryResponse = await queryPending;
  if (queryResponse.status() !== 200) fail("JD_LOGISTICS_PRODUCTS_QUERY_TOTAL_UNPROVEN");
  const queryRaw = await queryResponse.text(); if (Buffer.byteLength(queryRaw) > 2 * 1024 * 1024) fail("JD_LOGISTICS_PRODUCTS_QUERY_TOTAL_UNPROVEN");
  const queryTotal = productLogisticsQueryTotal(JSON.parse(queryRaw), queryResponse.request().postDataJSON(), options.businessUnitCode);
  const expectedRowCount = queryTotal; await confirmLogisticsSourceReadiness(page, surface, options, expectedRowCount, fullScopeHash);
  const observedBusinessUnitCode = await identity(surface, observedCodes, options.businessUnitCode);
  const manifest: LogisticsExportManifest = { version: 2, identity: identityHash, stage: "baseline", runId: options.runId, executionId: options.executionId,
    operationId: options.operationId, baseline: [], observedBusinessUnitCode, sourceStatus: "enabled", expectedRowCount, fullScopeHash,
    queryEvidence: { requestHash: logisticsHash(queryResponse.request().postDataJSON()), total: queryTotal, observedAt: new Date().toISOString() } };
  await writeJsonDurable(manifestPath, manifest); await options.assertOwner();
  const tasks = productTaskQueue(page), downloads = productDownloadWatch(page, context), attachmentProof = productDownloadProof(context);
  const requests: Array<{ request: ReturnType<Response["request"]>; at: string }> = [];
  const record = (request: ReturnType<Response["request"]>) => { if (request.url() === productExportEndpoint && request.method() === "POST") requests.push({ request, at: new Date().toISOString() }); };
  page.on("request", record);
  const responsePending = page.waitForResponse(response => response.url() === productExportEndpoint && response.request().method() === "POST", { timeout: 30000 }); void responsePending.catch(() => undefined);
  try {
    manifest.stage = "submitting"; manifest.submittedAt = new Date().toISOString(); await writeJsonDurable(manifestPath, manifest);
    const response = await settleLogisticsExportSubmission(() => clickExport(surface, options), responsePending, () => requests.length);
    if (requests.length !== 1 || requests[0].request !== response.request() || response.status() !== 200) fail("JD_LOGISTICS_PRODUCTS_SUBMISSION_UNPROVEN");
    const raw = await response.text(); if (Buffer.byteLength(raw) > 64 * 1024) fail("JD_LOGISTICS_PRODUCTS_SUBMISSION_UNPROVEN");
    const taskId = productLogisticsExportTaskId(JSON.parse(raw), response.request().postDataJSON(), options.businessUnitCode);
    const collectedAt = requests[0].at;
    manifest.requestEvidence = { observedBusinessUnitCode, requestedAt: collectedAt, requestHash: logisticsHash(response.request().postDataJSON()) };
    manifest.taskIdentity = `products:${taskId}`; manifest.stage = "submitted"; await writeJsonDurable(manifestPath, manifest);
    let selected: ReturnType<typeof selectProductLogisticsTask>;
    for (let attempt = 0; attempt < 20; attempt++) {
      await options.assertOwner();
      const candidate = selectProductLogisticsTask(await tasks.next(), taskId, options, { submittedAt: collectedAt, observedAt: new Date().toISOString() });
      if (candidate && productLogisticsTaskCompleted(candidate)) { selected = candidate; break; }
    }
    if (!selected || selected.recordCount !== expectedRowCount) fail("JD_LOGISTICS_PRODUCTS_TASK_COUNT_MISMATCH");
    manifest.productTaskEvidence = selected; await writeJsonDurable(manifestPath, manifest);
    const binding = await attachmentProof.take(taskId);
    manifest.requestEvidence.attachmentHash = binding.bindingHash; await writeJsonDurable(manifestPath, manifest);
    const file = await downloads.take();
    if (await file.failure()) fail("JD_LOGISTICS_PRODUCTS_DOWNLOAD_TASK_MISMATCH");
    const filePath = path.join(options.downloadDirectory, "source.csv"); await file.saveAs(filePath); downloads.assertUnique();
    const bytes = new Uint8Array(await readFile(filePath));
    await binding.assertDownload(file.url(), bytes); downloads.assertUnique();
    const rows = parseJdLogisticsSourceFile(bytes, "shop_products", options.businessUnitCode, { ...collectionDateContext(options), collectedAt, allowDeclaredBusinessUnit: true }); assertLogisticsEnabledProducts(rows);
    if (rows.length !== expectedRowCount) fail("JD_LOGISTICS_EXPORT_ROW_COUNT_NOT_CONFIRMED");
    const result: JdLogisticsExportResult = { filePath, taskIdentity: manifest.taskIdentity, complete: true, browserClosed: true, collectedAt, sourceStatus: "enabled",
      sourceAsOf: options.rangeStart, identityEvidence: { observedBusinessUnitCode, observedAt: collectedAt, sourceUrl: jdLogisticsSourceUrls.shop_products, storeKey: options.store.storeKey },
      scope: { sourceKind: options.sourceKind, departmentId: options.departmentId, businessUnitCode: options.businessUnitCode, rangeStart: options.rangeStart, rangeEnd: options.rangeEnd, warehouseCode: options.warehouseCode }, contractVersion: options.contractVersion };
    manifest.filePath = filePath; manifest.rawFileHash = digest(bytes); manifest.byteSize = bytes.length;
    return { manifest, result };
  } finally { page.off("request", record); tasks.close(); downloads.close(); attachmentProof.close(); }
}
export const flowDirectExportMaxRows = 10_000;
export async function exportFlowSource(page: Page, context: BrowserContext, surface: Surface, options: JdLogisticsExportOptions, manifestPath: string, identityHash: string, observedCodes: Set<string>,
  downloader: FlowDownloader = context.request) {
  await visibleRangeDates(surface, options.rangeStart, logisticsDayAfter(options.rangeEnd, -1), "起始时间");
  if (await surface.getByPlaceholder("起始时间", { exact: true }).inputValue() !== options.rangeStart
    || await surface.getByPlaceholder("结束时间", { exact: true }).inputValue() !== logisticsDayAfter(options.rangeEnd, -1)) fail("JD_LOGISTICS_DATE_READBACK_FAILED");
  const fullScopeHash = await fullScopeReadback(surface, options); await options.assertOwner();
  const pendingQuery = page.waitForResponse(response => response.url() === flowQueryEndpoint && response.request().method() === "POST", { timeout: 30000 }); void pendingQuery.catch(() => undefined);
  await (await uniqueButton(surface, "查询")).click(); const queryResponse = await pendingQuery;
  if (queryResponse.status() !== 200) fail("JD_LOGISTICS_FLOW_QUERY_TOTAL_UNPROVEN");
  const queryRaw = await queryResponse.text(); if (Buffer.byteLength(queryRaw) > 2 * 1024 * 1024) fail("JD_LOGISTICS_FLOW_QUERY_TOTAL_UNPROVEN");
  const expectedRowCount = flowLogisticsQueryTotal(JSON.parse(queryRaw), queryResponse.request().postDataJSON(), options);
  // Beyond this JD answers the export without a file (2026-12-20); a shorter `rollingDays` is needed, not a retry.
  if (expectedRowCount > flowDirectExportMaxRows) fail("JD_LOGISTICS_FLOW_ROW_LIMIT_EXCEEDED");
  await confirmLogisticsSourceReadiness(page, surface, options, expectedRowCount, fullScopeHash);
  const observedBusinessUnitCode = await identity(surface, observedCodes, options.businessUnitCode);
  const manifest: LogisticsExportManifest = { version: 2, identity: identityHash, stage: "baseline", runId: options.runId, executionId: options.executionId,
    operationId: options.operationId, baseline: [], observedBusinessUnitCode, expectedRowCount, fullScopeHash, directRequestId: randomUUID(),
    queryEvidence: { requestHash: logisticsHash(queryResponse.request().postDataJSON()), total: expectedRowCount, observedAt: new Date().toISOString() } };
  await writeJsonDurable(manifestPath, manifest); await options.assertOwner();
  const downloads = flowDownloadWatch(page, context, downloader), requests: Array<{ request: ReturnType<Response["request"]>; at: string }> = [];
  const record = (request: ReturnType<Response["request"]>) => { if (request.url() === flowExportEndpoint && request.method() === "POST") requests.push({ request, at: new Date().toISOString() }); };
  page.on("request", record);
  const pending = page.waitForResponse(response => response.url() === flowExportEndpoint && response.request().method() === "POST", { timeout: 30000 }); void pending.catch(() => undefined);
  try {
    manifest.stage = "submitting"; manifest.submittedAt = new Date().toISOString(); await writeJsonDurable(manifestPath, manifest);
    const response = await settleLogisticsExportSubmission(async () => { await options.assertOwner(); await (await uniqueButton(surface, "导出")).click(); },
      pending, () => requests.length);
    if (response.status() !== 200 || requests.length !== 1 || response.request() !== requests[0].request) fail("JD_LOGISTICS_FLOW_SUBMISSION_UNPROVEN");
    const raw = await response.text(); if (Buffer.byteLength(raw) > 64 * 1024) fail("JD_LOGISTICS_FLOW_SUBMISSION_UNPROVEN");
    const attachment = flowLogisticsAttachment(JSON.parse(raw), response.request().postDataJSON(), options);
    const collectedAt = requests[0].at, requestHash = assertFlowLogisticsRequest(response.request().postDataJSON(), options);
    manifest.requestEvidence = { observedBusinessUnitCode, requestedAt: collectedAt, requestHash, attachmentHash: logisticsHash(attachment) };
    manifest.taskIdentity = `direct:${logisticsHash({ requestId: manifest.directRequestId, requestHash, attachmentHash: manifest.requestEvidence.attachmentHash })}`;
    manifest.stage = "submitted"; await writeJsonDurable(manifestPath, manifest);
    const filePath = path.join(options.downloadDirectory, "source.csv"); await downloads.save(attachment, filePath);
    const bytes = new Uint8Array(await readFile(filePath));
    const rows = parseJdLogisticsSourceFile(bytes, "flow", options.businessUnitCode, { ...collectionDateContext(options), collectedAt });
    if (rows.length !== expectedRowCount) fail("JD_LOGISTICS_EXPORT_ROW_COUNT_NOT_CONFIRMED");
    downloads.assertAttachment(attachment);
    const result: JdLogisticsExportResult = { filePath, taskIdentity: manifest.taskIdentity, complete: true, browserClosed: true, collectedAt,
      identityEvidence: { observedBusinessUnitCode, observedAt: collectedAt, sourceUrl: jdLogisticsSourceUrls.flow, storeKey: options.store.storeKey },
      scope: { sourceKind: "flow", departmentId: options.departmentId, businessUnitCode: options.businessUnitCode, rangeStart: options.rangeStart, rangeEnd: options.rangeEnd, warehouseCode: options.warehouseCode }, contractVersion: options.contractVersion };
    manifest.filePath = filePath; manifest.rawFileHash = digest(bytes); manifest.byteSize = bytes.length;
    return { manifest, result };
  } finally { page.off("request", record); downloads.close(); }
}
export async function exportJdLogistics(options: JdLogisticsExportOptions): Promise<JdLogisticsExportResult> {
  if (options.contractVersion !== jdLogisticsContractVersion || !path.isAbsolute(options.root)
    || !/^[A-Za-z0-9._:-]{1,100}$/.test(options.operationId) || !options.store.enabled) fail("JD_LOGISTICS_EXPORT_OPTIONS_INVALID");
  if (options.sourceKind === "shop_products" && options.sourceStatus !== "enabled") fail("JD_LOGISTICS_ENABLED_PRODUCT_SCOPE_MISMATCH");
  const directory = path.resolve(options.downloadDirectory);
  const root = path.resolve(options.root);
  if (directory === root || directory === path.parse(directory).root) fail("JD_LOGISTICS_EXPORT_DIRECTORY_INVALID");
  await mkdir(directory, { recursive: true });
  const manifestPath = path.join(directory, "export-manifest.json");
  const identityHash = logisticsExportIdentity(options);
  let previous: LogisticsExportManifest | undefined;
  try { previous = JSON.parse(await readFile(manifestPath, "utf8")); } catch (error) { if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error; }
  if (previous) {
    if (previous.version !== 2 || previous.identity !== identityHash || previous.stage !== "downloaded" || !previous.result || !previous.rawFileHash) fail("JD_LOGISTICS_EXPORT_UNRESOLVED_NO_RESUBMIT");
    if (path.resolve(previous.result.filePath) !== path.join(directory, options.sourceKind === "shop_products" || options.sourceKind === "flow" ? "source.csv" : "source.xlsx")) fail("JD_LOGISTICS_EXPORT_REUSE_PATH_MISMATCH");
    const bytes = new Uint8Array(await readFile(previous.result.filePath));
    if (digest(bytes) !== previous.rawFileHash || bytes.length !== previous.byteSize) fail("JD_LOGISTICS_EXPORT_REUSE_HASH_MISMATCH");
    return previous.result;
  }
  return withJdChromiumRunLock(`jd-logistics:${options.runId}:${options.operationId}`, async () => {
    let browser: Browser | null = null; let owned = false; let launchedPid: number | undefined; let route: JdLogisticsDirectRoute | null = null; let result: JdLogisticsExportResult | undefined;
    let manifest: LogisticsExportManifest | undefined;
    let revealVerifyWindow = false;
    try {
      await options.assertOwner();
      if (!(await stat(options.store.browser.profileDir)).isDirectory()) fail("JD_LOGISTICS_PROFILE_MISSING");
      route = await startJdLogisticsDirectRoute();
      const child = await launchDedicatedChrome({ executablePath: options.store.browser.executablePath,
        profileDirectory: options.store.browser.userDataDir, profileName: options.store.browser.profileName,
        port: options.store.browser.debugPort, startUrl: "about:blank", proxyPacUrl: route?.pacUrl, ...jdBrowserLaunchMode(false) });
      owned = !!child; launchedPid = child?.pid;
      if (!owned) fail("JD_LOGISTICS_BROWSER_NOT_OWNED");
      await waitForChrome(options.store.browser.debugPort); browser = await connectPlaywrightBrowser(options.store.browser.debugPort);
      const context = browser.contexts()[0]; if (!context) fail("JD_LOGISTICS_BROWSER_CONTEXT_MISSING");
      const page = await openOwnedJdPage(browser);
      await page.setViewportSize(jdLogisticsViewport);
      const observedCodes = new Set<string>();
      page.on("request", request => {
        if (request.url() === productQueryEndpoint && request.method() === "POST") {
          try {
            const body = request.postDataJSON(), params = Array.isArray(body) && body.length === 1 ? body[0]?.params : undefined;
            if (typeof params?.deptNo === "string" && /^EBU[1-9]\d{0,19}$/.test(params.deptNo) && params.deptId === params.deptNo.slice(3)) observedCodes.add(params.deptNo);
          } catch { /* An unobserved RPC shape is never synthesized from options. */ }
          return;
        }
        if (!/^https:\/\/kaweb\.jdl\.com\/(?:integration\/storage|storage\/realtimeStock)\//.test(request.url())) return;
        try { const data = request.postDataJSON(); if (typeof data?.deptNo === "string") observedCodes.add(data.deptNo); } catch { /* non-business request is not identity evidence */ }
      });
      const session = createJdLogisticsSessionGuard(options.store, options.assertOwner);
      const navigate = async () => { return session(page, options.sourceKind); };
      const business = await navigate();
      await identity(business, observedCodes, options.businessUnitCode);
      if (options.sourceKind === "realtime_inventory" || options.sourceKind === "inventory_snapshot") {
        const exported = await exportJhSource(page, options, manifestPath, identityHash, navigate, observedCodes);
        manifest = exported.manifest; result = exported.result;
      } else if (options.sourceKind === "shop_products") {
        const exported = await exportEnabledProducts(page, context, business, options, manifestPath, identityHash, observedCodes);
        manifest = exported.manifest; result = exported.result;
      } else {
        const exported = await exportFlowSource(page, context, business, options, manifestPath, identityHash, observedCodes,
          route ? await directFlowDownloader(context, route) : undefined);
        manifest = exported.manifest; result = exported.result;
      }
    } catch (error) {
      revealVerifyWindow = owned && error instanceof Error && manualVerifyLogisticsCodes.has(error.message);
      throw error;
    } finally {
      await browser?.close().catch(() => undefined);
      if (owned) {
        try {
          let closed = false;
          try { closed = (await closeChromeBrowser(options.store.browser.debugPort), await logisticsDebugPortClosed(options.store.browser.debugPort)); } catch { /* force kill below */ }
          // A verified file survives a Chrome that only needed a force kill.
          if (!closed && launchedPid && Number.isInteger(launchedPid) && launchedPid > 0) closed = await terminateChromeProcess(launchedPid, options.store.browser.debugPort);
          if (!closed) fail("JD_LOGISTICS_BROWSER_CLEANUP_FAILED");
        } finally { await route?.close(); }
      } else await route?.close();
      if (allowJdAutomaticVerificationWindow && revealVerifyWindow) {
        // Only for the operator to clear verification; the run still fails and
        // nothing attaches to this window. Opening it is best effort.
        await revealJdBrowserForInteractiveFailure({
          executablePath: options.store.browser.executablePath,
          profileDirectory: options.store.browser.userDataDir,
          profileName: options.store.browser.profileName,
          port: options.store.browser.debugPort,
          startUrl: jdCustomerServiceWorkflow.entryUrl,
          storeKey: options.store.storeKey,
          shopName: options.store.shopName,
          markerPath: jdManualVerifyWindowMarkerPath(defaultJdChromiumRunLockDirectory(options.root)),
        }).catch(() => undefined);
      }
    }
    if (!result || !manifest) return fail("JD_LOGISTICS_EXPORT_RESULT_MISSING");
    manifest.stage = "downloaded"; manifest.result = result; await writeJsonDurable(manifestPath, manifest);
    return result;
  }, defaultJdChromiumRunLockDirectory(options.root));
}
