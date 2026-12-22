import { mkdir, readFile, rm } from "node:fs/promises";
import path from "node:path";

import type { Page, Response } from "playwright-core";

import { withJdPageRequestTimeout } from "../lib/jd/page-limits";
import {
  parseJdCsPromotedExport,
  parseJdCsRecommendedExport,
  verifyJdCsOrders,
  type JdCsDateRange,
  type JdCsOrdersKind,
} from "./jd-cs-orders-file";

/** The two order lists come from the page's own 导出数据 button; we only read what the page itself
 * requests. Every wait here is bounded. */

const PICKER_INPUTS = "[class*=picker-range]:visible input";
const EXPORT_BUTTON = "button.export-excel:visible";
const NO_PERMISSION_TEXT = "没有该功能的操作权限";
const DEFAULT_TAB = "商品促成";
const PAGE_READY_SECONDS = 30;
const EXPORT_READY_SECONDS = 120;
const REQUEST_WAIT_MS = 30_000;

const TABS = [
  { kind: "promoted", name: "客服促成", exportType: "2", listFunctionId: "kf_orderDetail_queryList", step: "PROMOTED", extension: "xlsx", parse: parseJdCsPromotedExport },
  { kind: "recommended", name: "客服推荐", exportType: "11", listFunctionId: "kf_sug_managementData_detail", step: "RECOMMENDED", extension: "zip", parse: parseJdCsRecommendedExport },
] as const;
type Tab = (typeof TABS)[number];

const timeout = () => new Error("JD_CS_MANAGER_EXPORT_TIMEOUT: 等待客服管家订单导出超时");
const rangeMismatch = () => new Error("JD_CS_MANAGER_EXPORT_RANGE_MISMATCH");
const loginRequired = () => new Error("JD_CS_MANAGER_LOGIN_REQUIRED: 客服管家页面跳转到登录页，需要人工完成登录验证");

export function assertJdCsLoggedIn(page: Page): void {
  if (/passport\.jd\.com|login/i.test(page.url())) throw loginRequired();
}

/** The raw downloads contain customer accounts: they live in this one folder only while the round runs. */
export async function withJdCsRawDir<T>(directory: string, work: () => Promise<T>): Promise<T> {
  const remove = () => rm(directory, { recursive: true, force: true });
  await remove();
  try {
    await mkdir(directory, { recursive: true, mode: 0o700 });
    return await work();
  } finally {
    await remove();
  }
}

async function ordersPageState(page: Page): Promise<"ready" | "denied" | "unknown"> {
  for (let second = 0; second <= PAGE_READY_SECONDS; second += 1) {
    if (await page.getByText(NO_PERMISSION_TEXT).first().isVisible()) return "denied";
    if (await page.locator(PICKER_INPUTS).first().isVisible()) return "ready";
    await page.waitForTimeout(1_000);
  }
  return "unknown";
}

/** A sub-account without the “营销明细” permission is JD's decision; report it, never work around it. */
export async function ensureJdCsOrdersPermission(page: Page): Promise<void> {
  let state = await ordersPageState(page);
  if (state === "denied") {
    // A failed menu request shows the same text, so look once more before concluding.
    await page.reload({ waitUntil: "domcontentloaded", timeout: 45_000 });
    await page.waitForTimeout(7_000);
    assertJdCsLoggedIn(page);
    state = await ordersPageState(page);
  }
  if (state === "denied") {
    throw new Error("JD_CS_MANAGER_ORDERS_NO_PERMISSION: 子账号没有客服管家订单明细权限，需要主账号给子账号开通客服管家“营销明细”权限");
  }
  if (state !== "ready") throw new Error("JD_CS_MANAGER_ORDERS_PAGE_TIMEOUT: 客服管家订单页没有加载出日期选择器");
}

async function dismissRating(page: Page): Promise<void> {
  const dismiss = page.getByText("不愿作答").first();
  if (await dismiss.isVisible()) await dismiss.click({ timeout: 5_000 }).catch(() => undefined);
}

async function openTab(page: Page, name: string): Promise<void> {
  await dismissRating(page);
  await page.getByRole("tab", { name, exact: true }).click({ timeout: 15_000 });
}

async function setRange(page: Page, range: JdCsDateRange): Promise<void> {
  await dismissRating(page);
  const inputs = page.locator(PICKER_INPUTS);
  for (const [index, day] of [range.startDate, range.endDate].entries()) {
    const input = inputs.nth(index);
    if (index === 0) await input.click({ timeout: 10_000 });
    await input.fill(day, { timeout: 10_000 });
    await input.press("Enter", { timeout: 10_000 });
    await page.waitForTimeout(index === 0 ? 400 : 2_500);
  }
  if (await inputs.nth(0).inputValue() !== range.startDate || await inputs.nth(1).inputValue() !== range.endDate) throw rangeMismatch();
}

function offlineResponse(page: Page, action: "getTaskStatus" | "addTask", exportType?: string): Promise<Response> {
  const pending = page.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.pathname.endsWith(`/offlineDownload/${action}`) && (!exportType || url.searchParams.get("type") === exportType);
  }, { timeout: REQUEST_WAIT_MS });
  // Awaited later; a click that fails first must not leave an unhandled rejection behind.
  pending.catch(() => undefined);
  return pending;
}

function assertHttpOk(tab: Tab, response: Response): void {
  const status = response.status();
  if (status >= 300 && status < 400) throw loginRequired();
  if (status !== 200) throw new Error(`JD_CS_MANAGER_${tab.step}_HTTP_${status}`);
}

async function buttonText(page: Page): Promise<string> {
  const text = await page.locator(EXPORT_BUTTON).first().innerText({ timeout: 5_000 }).catch(() => "");
  return text.replace(/\s+/g, "");
}

async function waitForButton(page: Page, accepted: readonly string[]): Promise<string> {
  for (let second = 0; second <= EXPORT_READY_SECONDS; second += 1) {
    const text = await buttonText(page);
    if (accepted.includes(text)) return text;
    await page.waitForTimeout(1_000);
  }
  throw timeout();
}

async function startDownload(page: Page) {
  const pending = page.waitForEvent("download", { timeout: 60_000 });
  pending.catch(() => undefined);
  await page.locator(EXPORT_BUTTON).first().locator("a", { hasText: "下载" }).click({ timeout: 10_000 });
  return pending;
}

/** The total of the page's own list request for exactly this range, when JD answers it. Its rows
 * are never kept. */
async function listTotal(response: Response, tab: Tab, range: JdCsDateRange): Promise<number | null> {
  const url = new URL(response.url());
  const form = new URLSearchParams(response.request().postData() ?? "");
  if ((url.searchParams.get("functionId") ?? form.get("functionId")) !== tab.listFunctionId) return null;
  const body = JSON.parse(form.get("body") ?? url.searchParams.get("body") ?? "null") as { startTime?: unknown; endTime?: unknown } | null;
  if (body?.startTime !== range.startDate || body.endTime !== range.endDate || response.status() !== 200) return null;
  const json = await response.json() as { code?: unknown; totalRecordNum?: unknown; total?: unknown };
  const total = json.code === "success" ? json.totalRecordNum ?? json.total : null;
  return total !== null && total !== undefined && Number.isInteger(Number(total)) ? Number(total) : null;
}

/** Asks the page to export this tab and range, and checks that the task it created is that one. */
async function requestExport(page: Page, tab: Tab, range: JdCsDateRange): Promise<void> {
  const added = offlineResponse(page, "addTask");
  await dismissRating(page);
  await page.locator(EXPORT_BUTTON).first().click({ timeout: 10_000 });
  const response = await added;
  assertHttpOk(tab, response);
  const query = new URL(response.url()).searchParams;
  const parms = JSON.parse(query.get("parms") ?? "{}") as { startTime?: unknown; endTime?: unknown };
  if (query.get("type") !== tab.exportType || parms.startTime !== range.startDate || parms.endTime !== range.endDate) throw rangeMismatch();
  const answer = await withJdPageRequestTimeout("JD_CS_MANAGER", response.json() as Promise<{ success?: unknown }>)
    .catch(() => null);
  if (String(answer?.success) !== "1") throw new Error("JD_CS_MANAGER_EXPORT_TASK_FAILED");
}

async function exportTab(page: Page, tab: Tab, range: JdCsDateRange, rawDir: string): Promise<string[][]> {
  let total: number | null = null;
  const reading: Array<Promise<void>> = [];
  const onResponse = (response: Response) => {
    reading.push(listTotal(response, tab, range).then(
      (value) => { if (value !== null) total = value; },
      () => undefined,
    ));
  };
  page.on("response", onResponse);
  try {
    // The button only shows its real state once the new tab has asked for its task status.
    const status = offlineResponse(page, "getTaskStatus", tab.exportType);
    await openTab(page, tab.name);
    assertHttpOk(tab, await status);
    await page.waitForTimeout(1_000);

    // One task slot per type and account: an earlier export (maybe a person's, with other dates)
    // is downloaded and thrown away first.
    if (await waitForButton(page, ["导出数据", "下载", "点击重试"]) === "下载") {
      const leftover = await startDownload(page);
      await withJdPageRequestTimeout("JD_CS_MANAGER", leftover.delete());
      await waitForButton(page, ["导出数据"]);
    }

    await requestExport(page, tab, range);
    await page.waitForTimeout(1_000);
    if (await waitForButton(page, ["下载", "点击重试"]) !== "下载") throw new Error("JD_CS_MANAGER_EXPORT_TASK_FAILED");
    const download = await startDownload(page);
    const filePath = path.join(rawDir, `${tab.kind}.${tab.extension}`);
    await withJdPageRequestTimeout("JD_CS_MANAGER", download.saveAs(filePath));
    await withJdPageRequestTimeout("JD_CS_MANAGER", download.delete());
    const file = tab.parse(await readFile(filePath));
    await rm(filePath, { force: true });
    await withJdPageRequestTimeout("JD_CS_MANAGER", Promise.all(reading), 5_000).catch(() => undefined);
    return verifyJdCsOrders(tab.kind, file, range, total);
  } finally {
    page.off("response", onResponse);
  }
}

export async function exportJdCsOrders(
  page: Page,
  options: { ranges: readonly JdCsDateRange[]; rawDir: string },
): Promise<Record<JdCsOrdersKind, string[][]>> {
  const rows: Record<JdCsOrdersKind, string[][]> = { promoted: [], recommended: [] };
  for (const range of options.ranges) {
    // Set the dates on the default tab, so each order tab mounts and loads its list with them.
    await openTab(page, DEFAULT_TAB);
    await setRange(page, range);
    for (const tab of TABS) {
      rows[tab.kind] = rows[tab.kind].concat(await exportTab(page, tab, range, options.rawDir));
    }
  }
  return rows;
}
