import { createHash } from "node:crypto";
import { mkdir, readFile, stat } from "node:fs/promises";
import path from "node:path";
import type { Page } from "playwright-core";
import { jdCustomerServiceWorkflow as contract, assertCustomerServicePeriod, JdCustomerServiceWorkflowError, type CustomerServicePeriod } from "../lib/jd/customer-service-workflow";
import { customerServiceStore } from "../lib/jd/customer-service-stores";
import { inspectJdLoginPageState, inspectJdSessionSurfaceCounts } from "./jd-saved-login";

export type CustomerServiceExportCheckpoint = {
  view: "list" | "messages";
  phase: "querying" | "confirming" | "submitting" | "submitted" | "downloaded";
  sourceCount?: number;
  /** List view only: the total the page shows under its own table. */
  listTotal?: number;
  observedAt?: string;
  savedPath?: string; sha256?: string; sizeBytes?: number;
};
function reject(code: string): never { throw new JdCustomerServiceWorkflowError(code); }
const identityApi = "dsm.shop.center.pageframe.navigation.NavigationFacade.findShopInfo";
type PageGate = { blocked: boolean; blockedSignal: Promise<void>; pending: Set<Promise<void>> };
const pageGates = new WeakMap<Page, PageGate>();

// Observe only the identity request made by the native page. Do not issue an
// alternate identity request or substitute another API after JD refuses it.
export function observeCustomerServicePageGate(page: Page) {
  if (pageGates.has(page) || typeof page.on !== "function") return;
  let block!: () => void;
  const gate: PageGate = { blocked: false, blockedSignal: new Promise<void>(resolve => { block = resolve; }), pending: new Set() };
  pageGates.set(page, gate);
  page.on("response", response => {
    const url = new URL(response.url());
    if (url.origin !== "https://sff.jd.com" || url.pathname !== "/api" || url.searchParams.get("api") !== identityApi) return;
    if (gate.pending.size >= 8) return;
    const inspect = (async () => {
      if (response.request().frame() !== page.mainFrame() || response.status() !== 200) return;
      if (Number(response.headers()["content-length"] ?? 0) > 128 * 1024) return;
      const text = await response.text();
      if (Buffer.byteLength(text, "utf8") > 128 * 1024) return;
      const value: unknown = JSON.parse(text);
      if (value && typeof value === "object" && !Array.isArray(value)
        && [601, "601"].includes((value as { code: number | string }).code)) { gate.blocked = true; block(); }
    })().catch(() => undefined);
    gate.pending.add(inspect);
    void inspect.finally(() => gate.pending.delete(inspect));
  });
}
async function assertCustomerServicePageGate(page: Page) {
  const gate = pageGates.get(page);
  if (gate?.pending.size) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try { await Promise.race([Promise.all([...gate.pending]), new Promise<void>(resolve => { timer = setTimeout(resolve, 3000); })]); }
    finally { clearTimeout(timer); }
  }
  if (gate?.blocked) reject("JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION");
}
async function waitForCustomerServiceHeader(page: Page, header: ReturnType<Page["locator"]>, timeout: number) {
  await assertCustomerServicePageGate(page);
  const gate = pageGates.get(page);
  await Promise.race([header.waitFor({ state: "visible", timeout }), ...(gate ? [gate.blockedSignal] : [])]);
  await assertCustomerServicePageGate(page);
}
export async function openCustomerServicePage(page: Page, authenticate: () => Promise<unknown>, storeKey = contract.storeKey as string) {
  observeCustomerServicePageGate(page);
  await page.goto("https://shop.jd.com/", { waitUntil: "domcontentloaded" });
  await assertCustomerServicePageGate(page);
  try { await authenticate(); }
  catch (error) {
    await assertCustomerServicePageGate(page);
    // Some JD dashboards show only short "商品/客服" navigation labels. The
    // generic product-page detector remains pending despite a fully loaded,
    // authenticated vendor dashboard. Require stronger store-bound evidence
    // here; never rescue explicit login, credentials, challenge or rejection.
    if (!(error instanceof Error) || !/登录状态在有界等待后仍无法确认/.test(error.message)
      || !await customerServiceHomeSessionEvidence(page, storeKey)) throw error;
  }
  await assertCustomerServicePageGate(page);
  await page.goto(contract.entryUrl, { waitUntil: "domcontentloaded" });
  return assertCustomerServiceShop(page, true, storeKey);
}
export async function customerServiceHomeSessionEvidence(page: Page, storeKey: string) {
  await assertCustomerServicePageGate(page);
  const store = customerServiceStore(storeKey);
  if (page.url() !== "https://shop.jd.com/jdm/home") return false;
  const state = await inspectJdLoginPageState(page);
  if (state.challengePresent || state.credentialRejected || state.temporarilyLocked) return false;
  const surfaces = await inspectJdSessionSurfaceCounts(page);
  if (surfaces.mainSurface === "login" || surfaces.loginSubframeCount) return false;
  for (const frame of page.frames()) {
    if (await frame.locator('input[type="password"],#nloginpwd').filter({ visible: true }).count()) return false;
  }
  const header = page.locator(".shop-menu-accountV1__right-account-top-name").filter({ visible: true });
  try { await waitForCustomerServiceHeader(page, header, 30_000); } catch (error) { if (error instanceof JdCustomerServiceWorkflowError) throw error; return false; }
  if (page.url() !== "https://shop.jd.com/jdm/home" || await header.count() !== 1
    || await header.getAttribute("title") !== store.shopName || (await header.innerText()).trim() !== store.shopName) return false;
  // These must be visible dashboard controls, not hidden menu text, a generic
  // URL, body mentions of a shop, or remembered profile identity.
  for (const label of ["商品", "待办", "客服", "首页"]) {
    if (!await page.getByText(label, { exact: false }).filter({ visible: true }).count()) return false;
  }
  const finalState = await inspectJdLoginPageState(page);
  const finalSurfaces = await inspectJdSessionSurfaceCounts(page);
  return page.url() === "https://shop.jd.com/jdm/home" && !finalState.challengePresent && !finalState.credentialRejected && !finalState.temporarilyLocked
    && finalSurfaces.mainSurface !== "login" && finalSurfaces.loginSubframeCount === 0;
}
export async function assertCustomerServiceShop(page: Page, allowInitialReload = false, storeKey = contract.storeKey as string) {
  await assertCustomerServicePageGate(page);
  const store = customerServiceStore(storeKey);
  if (page.url() !== contract.entryUrl) reject("CHAT_PAGE_MISMATCH");
  const header = page.locator(".shop-menu-accountV1__right-account-top-name").filter({ visible: true });
  let reloaded = false;
  try { await waitForCustomerServiceHeader(page, header, allowInitialReload ? 45_000 : 15_000); }
  catch {
    await assertCustomerServicePageGate(page);
    // A missing account widget was observed on an otherwise loaded ChatLog.
    // Only the initial, pre-export navigation may reload once. A wrong visible
    // account, login challenge or any later export stage must fail closed.
    if (!allowInitialReload || await header.count() !== 0 || page.url() !== contract.entryUrl)
      reject("PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION");
    const state = await inspectJdLoginPageState(page);
    if (state.challengePresent || state.credentialRejected || state.temporarilyLocked)
      reject("LOGIN_GATE_MANUAL_ACTION");
    for (const name of ["列表视图", "消息视图"]) {
      if (await page.getByRole("tab", { name, exact: true }).count() !== 1)
        reject("CHAT_PAGE_NOT_READY_MANUAL_ACTION");
    }
    await page.reload({ waitUntil: "domcontentloaded" });
    reloaded = true;
    try { await waitForCustomerServiceHeader(page, header, 30_000); }
    catch { await assertCustomerServicePageGate(page); reject("PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION"); }
  }
  if (page.url() !== contract.entryUrl || await header.count() !== 1
    || await header.getAttribute("title") !== store.shopName
    || (await header.innerText()).trim() !== store.shopName)
    reject("PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION");
  return { reloaded };
}
export function customerServiceExportCount(text: string) {
  const match = /^导出数据共计([1-9]\d*)条，是否确认导出？$/.exec(text.trim());
  if (!match || !Number.isSafeInteger(Number(match[1])) || Number(match[1]) > 100_000) reject("EXPORT_COUNT_INVALID");
  return Number(match[1]);
}
// The table total comes from the list query itself, a different JD counter than
// the one behind the export prompt. Unreadable or ambiguous means no evidence.
export function customerServiceListTotal(text: string) {
  const totals = [...new Set([...text.matchAll(/共\s*([\d,]+)\s*条/g)].map(match => Number(match[1].replaceAll(",", ""))))];
  return totals.length === 1 && Number.isSafeInteger(totals[0]) && totals[0] >= 1 && totals[0] <= 100_000 ? totals[0] : undefined;
}
export function customerServiceDownloadKind(href: string, view: "list" | "messages") {
  let url: URL;
  try { url = new URL(href, contract.entryUrl); } catch { return reject("DOWNLOAD_LINK_INVALID"); }
  const extension = view === "list" ? ".xlsx" : ".log";
  const prefix = view === "list" ? "/im-data-web.common/" : "/im-data-web.chatlog/";
  if (url.protocol !== "https:" || url.hostname !== "storage.jd.com" || url.port
    || url.username || url.password || !url.pathname.startsWith(prefix)
    || !url.pathname.toLowerCase().endsWith(extension)) reject("DOWNLOAD_LINK_INVALID");
  return extension;
}

// This adapter only operates on a Page already owned by the original JD
// lifecycle and global Chromium lock. The caller must persist checkpoints and
// must NOT invoke it again after a submitting/submitted checkpoint on failure.
export async function exportCustomerServiceView(input: {
  page: Page; period: CustomerServicePeriod; view: "list" | "messages";
  downloadDirectory: string;
  assertStore: () => Promise<void>;
  checkpoint: (value: CustomerServiceExportCheckpoint) => Promise<void>;
}) {
  const { page, period, view, assertStore, checkpoint } = input;
  assertCustomerServicePeriod(period);
  await assertStore();
  if (page.url() !== contract.entryUrl) reject("CHAT_PAGE_MISMATCH");
  await page.getByRole("tab", { name: view === "list" ? "列表视图" : "消息视图", exact: true }).click();
  await checkpoint({ view, phase: "querying" });
  await page.getByRole("button", { name: "重置", exact: true }).click();
  const start = page.getByPlaceholder("开始日期", { exact: true });
  const end = page.getByPlaceholder("结束日期", { exact: true });
  await start.click();
  await start.fill(`${period.startDate} 00:00:00`);
  await start.press("Enter");
  await end.fill(`${period.endDate} 23:59:59`);
  await end.press("Enter");
  await page.getByRole("button", { name: "查询", exact: true }).click();
  if (await page.getByRole("tab", { name: view === "list" ? "列表视图" : "消息视图", exact: true, selected: true }).count() !== 1)
    reject("EXPORT_VIEW_MISMATCH");
  if (await start.inputValue() !== `${period.startDate} 00:00:00`
    || await end.inputValue() !== `${period.endDate} 23:59:59`) reject("DATE_READBACK_MISMATCH");
  for (const id of ["customerPin", "keyWord", "orderId", "productId"]) {
    if (await page.locator(`#${id}`).inputValue() !== "") reject("FILTER_NOT_EMPTY");
  }
  if (await page.getByRole("checkbox", { checked: true }).count()) reject("FILTER_NOT_EMPTY");
  await assertStore();
  await mkdir(input.downloadDirectory, { recursive: true });
  const downloadLink = page.locator("button.export-excel").getByRole("link", { name: "下载", exact: true });
  // The UI retains an older completed export after changing dates. Clicking
  // its link resets the button to Export. Keep that file as unbound evidence,
  // never use it as this run's paired input.
  if (await downloadLink.count()) {
    if (await downloadLink.count() !== 1) reject("DOWNLOAD_LINK_AMBIGUOUS");
    customerServiceDownloadKind(await downloadLink.getAttribute("href") ?? "", view);
    const pending = page.waitForEvent("download", { timeout: 60_000 });
    await downloadLink.click();
    const old = await pending;
    await old.saveAs(path.join(input.downloadDirectory, `unbound-${view}${view === "list" ? ".xlsx" : ".log"}`));
  }
  const exportButton = page.getByRole("button", { name: "download 导出", exact: true });
  await exportButton.waitFor({ state: "visible", timeout: 30_000 });
  await checkpoint({ view, phase: "confirming" });
  await exportButton.click();
  const prompt = page.getByText(/^导出数据共计\d+条，是否确认导出？$/);
  await prompt.waitFor({ state: "visible", timeout: 30_000 });
  if (await prompt.count() !== 1) reject("EXPORT_CONFIRMATION_AMBIGUOUS");
  const sourceCount = customerServiceExportCount(await prompt.innerText());
  await assertStore();
  // Persist before the only operation which creates an export job.
  await checkpoint({ view, phase: "submitting", sourceCount });
  await page.getByRole("button", { name: "确认", exact: true }).click();
  await checkpoint({ view, phase: "submitted", sourceCount });
  await downloadLink.waitFor({ state: "visible", timeout: 10 * 60_000 });
  await assertStore();
  if (await downloadLink.count() !== 1) reject("DOWNLOAD_LINK_AMBIGUOUS");
  const extension = customerServiceDownloadKind(await downloadLink.getAttribute("href") ?? "", view);
  const pending = page.waitForEvent("download", { timeout: 60_000 });
  await downloadLink.click();
  const download = await pending;
  const savedPath = path.join(input.downloadDirectory, `${view}${extension}`);
  await download.saveAs(savedPath);
  const sizeBytes = (await stat(savedPath)).size;
  if (!sizeBytes || sizeBytes > 25 * 1024 * 1024) reject("INVALID_FILE_SIZE");
  const sha256 = createHash("sha256").update(await readFile(savedPath)).digest("hex");
  // Read after the download, when the queried table has long settled.
  const listTotal = view === "list" ? customerServiceListTotal(await page.locator("body").innerText().catch(() => "")) : undefined;
  const result: CustomerServiceExportCheckpoint = { view, phase: "downloaded", sourceCount, savedPath, sha256, sizeBytes,
    ...(listTotal === undefined ? {} : { listTotal }) };
  await checkpoint(result);
  return result;
}
