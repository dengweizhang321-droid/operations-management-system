import type { JdSelfOperatedWorkbook } from "../inventory/jd-self-operated-workbook";
import type { JdSelfOperatedAccount, JdSelfOperatedGranularity, JdSelfOperatedTimeMode } from "./self-operated-registry";

export const JD_SELF_OPERATED_RECOMMEND_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-temp.html?brand=%2Fbrand%2FreportCenter%2FrecommendReport.html";
export const JD_SELF_OPERATED_DETAIL_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-scpro-detail-temp.html?brand=%2Fscbrandweb%2Fbrand%2Fview%2FsupplyReport%2FsupplyChainPro.html";
export const JD_SELF_OPERATED_MY_REPORT_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/my-report-temp.html?brand=%2Fbrand%2FreportCenter%2FmyReport.html";

export const JD_SELF_OPERATED_GLOBAL_INFO_API =
  "https://jdsz.jd.com/brand/common/newGetGlobalInfo.ajax?curMenuCode=myReport";
export const JD_SELF_OPERATED_MY_REPORT_LIST_API =
  "https://jdsz.jd.com/brand/reportCenter/myReport/getReportList.ajax";
export const JD_SELF_OPERATED_USER_TYPE_API =
  "https://zhgateway.jd.com/inventoryajax/api/inventorySummay/userType.ajax";
export const JD_SELF_OPERATED_TEMPLATE_LIST_API =
  "https://zhgateway.jd.com/inventoryajax/template/list.ajax";
export const JD_SELF_OPERATED_STOCK_REALTIME_API =
  "https://zhgateway.jd.com/inventoryajax/reportCenter/recommendReport/getStockRealTime.ajax";
export const JD_SELF_OPERATED_DOWNLOAD_ERP_API =
  "https://zhgateway.jd.com/inventoryajax/reportCenter/recommendReport/downloadERPSupplyChainProData.ajax";
export const JD_SELF_OPERATED_DOWNLOAD_LOGIC_API =
  "https://zhgateway.jd.com/inventoryajax/reportCenter/recommendReport/downloadSupplyChainProData.ajax";

export const JD_SELF_OPERATED_PROTOCOL_VERSION = "jd-self-operated-direct-v2" as const;

export type JdSelfOperatedSessionIdentity = {
  vendor: string;
  vendorCode: string;
  vendorName: string;
  partbType: number;
};

export type JdSupplyChainTemplate = {
  id: number | string;
  name: string;
  type: string;
  direction: string;
};

export type JdStockRealTimeInfo = {
  stockRealTime: string;
  queryDate: string;
};

export type JdMyReportApiItem = {
  reportId: string;
  reportType: string;
  reportName: string;
  createTime: string;
  statusCode: number; // 1 = 生成中, 2 = 已生成, 3 = 失败
  downloadLink: string | null;
  origin: string;
};

export type JdSelfOperatedTaskManifest = {
  protocolVersion: typeof JD_SELF_OPERATED_PROTOCOL_VERSION;
  accountKey: string;
  accountName: string;
  supplierCode: string;
  granularity: JdSelfOperatedGranularity;
  timeMode: JdSelfOperatedTimeMode;
  planDate: string;
  stage: "submitting" | "submitted" | "downloaded" | "completed";
  submittedAt: string;
  updatedAt: string;
  sourceAsOf?: string;
  expectedReportName?: string;
  baselineReportIds: string[];
  matchedReportId?: string;
  downloadedFileName?: string;
  downloadedFilePath?: string;
  collectedAt?: string;
  rawFileSha256?: string;
  batchId?: string;
};

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

export function normalizeText(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

export function safeReportFilenameSegment(value: string): string {
  const cleaned = normalizeText(value)
    .replace(/\.xlsx$/i, "")
    .replace(/[<>:"/\\|?*\u0000-\u001f]/g, "_")
    .slice(0, 120);
  if (!cleaned || cleaned === "." || cleaned === "..") {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID: 报表文件名无效");
  }
  return cleaned;
}

export function isApiStatusOk(payload: Record<string, unknown> | null): boolean {
  if (!payload) return false;
  if (payload.status === undefined || payload.status === null) return false;
  return Number(payload.status) === 0;
}

export function parseAndAssertSelfOperatedGlobalInfo(
  raw: unknown,
  expected: Pick<JdSelfOperatedAccount, "accountName" | "supplierCode" | "supplierName">,
): JdSelfOperatedSessionIdentity {
  const payload = asRecord(raw);
  if (!isApiStatusOk(payload)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 商智会话用户信息接口返回异常");
  }
  const content = asRecord(payload?.content);
  const globalInfo = asRecord(content?.globalInfo);
  const user = asRecord(globalInfo?.user);
  const userInfo = asRecord(user?.userInfo);
  if (!globalInfo || !userInfo) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 商智会话用户信息缺少 globalInfo/userInfo");
  }
  const partbType = Number(globalInfo.partbType);
  const vendor = normalizeText(String(userInfo.vendor ?? ""));
  const vendorCode = normalizeText(String(userInfo.vendorCode ?? ""));
  const vendorName = normalizeText(String(userInfo.vendorName ?? ""));
  if (partbType !== 1 || !vendor || !vendorCode) {
    throw new Error(
      `JD_SELF_OPERATED_IDENTITY_MISMATCH: 当前账号并非自营供应商身份（partbType=${partbType}，vendor=${vendor || "空"}，vendorCode=${vendorCode || "空"}）`,
    );
  }
  if (
    vendor !== normalizeText(expected.accountName)
    || vendorCode !== normalizeText(expected.supplierCode)
    || (vendorName && vendorName !== normalizeText(expected.supplierName))
  ) {
    throw new Error(
      `JD_SELF_OPERATED_IDENTITY_MISMATCH: 当前自营账号（${vendor}/${vendorCode}/${vendorName}）与受控配置不一致`,
    );
  }
  return { vendor, vendorCode, vendorName, partbType };
}

export function parseUserTypePayload(raw: unknown): number {
  const payload = asRecord(raw);
  if (!isApiStatusOk(payload)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 商智 userType 接口返回异常");
  }
  const userType = Number(asRecord(payload?.content)?.userType);
  if (!Number.isInteger(userType) || (userType !== 0 && userType !== 1)) {
    throw new Error(`JD_SELF_OPERATED_EXPORT_API_FAILED: 商智 userType 值无效（${String(userType)}）`);
  }
  return userType;
}

export function selectAllVerticalTemplate(raw: unknown): JdSupplyChainTemplate {
  const payload = asRecord(raw);
  if (!isApiStatusOk(payload)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 商智下载模板列表接口返回异常");
  }
  const infos = asRecord(payload?.content)?.templateInfos;
  if (!Array.isArray(infos)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_TEMPLATE_AMBIGUOUS: 商智下载模板列表结构无效");
  }
  const matches = infos
    .map((item) => asRecord(item))
    .filter((item): item is Record<string, unknown> => Boolean(item))
    .filter((item) => normalizeText(String(item.name ?? "")) === "全部纵版");
  if (matches.length !== 1) {
    throw new Error(`JD_SELF_OPERATED_EXPORT_TEMPLATE_AMBIGUOUS: 模板“全部纵版”命中 ${matches.length} 条，预期唯一`);
  }
  const selected = matches[0]!;
  const id = selected.id;
  const direction = normalizeText(String(selected.direction ?? ""));
  const type = normalizeText(String(selected.type ?? ""));
  if ((typeof id !== "number" && typeof id !== "string") || String(id).trim() === "" || direction !== "vertical") {
    throw new Error("JD_SELF_OPERATED_EXPORT_TEMPLATE_AMBIGUOUS: 模板“全部纵版”ID 或导出方向无效");
  }
  return {
    id,
    name: "全部纵版",
    type,
    direction,
  };
}

export function parseStockRealTimePayload(raw: unknown): JdStockRealTimeInfo {
  const payload = asRecord(raw);
  if (!isApiStatusOk(payload)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 商智实时时钟接口返回异常");
  }
  const content = asRecord(payload?.content);
  const stockRealTime = normalizeText(String(content?.stockRealTime ?? ""));
  const queryDate = normalizeText(String(content?.queryDate ?? ""));
  if (!/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(stockRealTime) || !/^\d{4}-\d{2}-\d{2}$/.test(queryDate)) {
    throw new Error(`JD_SELF_OPERATED_EXPORT_API_FAILED: 商智实时时钟字段格式无效（${stockRealTime} / ${queryDate}）`);
  }
  return { stockRealTime, queryDate };
}

export function buildSupplyChainProExportBody(options: {
  granularity: JdSelfOperatedGranularity;
  timeMode: JdSelfOperatedTimeMode;
  planDate: string;
  queryDate: string;
  templateId: number | string;
}): Record<string, string | number> {
  const yesterday = addIsoDays(options.planDate, -1);
  const targetDate = options.timeMode === "realtime" ? options.queryDate : yesterday;
  if (options.timeMode === "realtime") {
    if (targetDate !== options.planDate && targetDate !== yesterday) {
      throw new Error(
        `JD_SELF_OPERATED_DOWNLOAD_SOURCE_DATE_MISMATCH: 商智实时时钟数据日 ${targetDate} 不在 ${yesterday}..${options.planDate} 范围内`,
      );
    }
  }
  return {
    isRdc: options.granularity === "配送中心" ? "1" : "0",
    brandId: "all",
    firstCategoryId: "",
    secondCategoryId: "",
    thirdCategoryId: "all",
    date: targetDate,
    startDate: targetDate,
    endDate: targetDate,
    skuId: "",
    skuStatusCd: "",
    dataType: options.timeMode === "realtime" ? "realtime" : "offline",
    id: options.templateId,
    excludeEmpty: "0",
  };
}

export function parseExportSubmissionResponse(
  raw: unknown,
  options: { granularity: JdSelfOperatedGranularity; timeMode: JdSelfOperatedTimeMode },
): { taskName: string } {
  const payload = asRecord(raw);
  if (!payload) {
    throw new Error("JD_SELF_OPERATED_EXPORT_SUBMISSION_UNCONFIRMED: 导出提交接口未返回有效 JSON");
  }
  if (payload.status !== undefined && payload.status !== null && Number(payload.status) !== 0) {
    const msg = normalizeText(String(payload.msg ?? payload.message ?? ""));
    throw new Error(`JD_SELF_OPERATED_EXPORT_SUBMISSION_UNCONFIRMED: 导出提交被商智拒绝（status=${String(payload.status)} ${msg}）`);
  }
  const content = asRecord(payload.content);
  const taskName = normalizeText(String(content?.taskName ?? payload.taskName ?? ""));
  if (!taskName || !expectedReportNameMatches(taskName, options)) {
    throw new Error(`JD_SELF_OPERATED_EXPORT_SUBMISSION_UNCONFIRMED: 导出提交未返回匹配的 taskName（${taskName || "空"}）`);
  }
  return { taskName };
}

export function parseShanghaiTimestampMs(value: string): number | null {
  const match = normalizeText(value).match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})$/);
  if (!match) return null;
  const iso = `${match[1]}-${match[2]}-${match[3]}T${match[4]}:${match[5]}:${match[6]}+08:00`;
  const parsed = Date.parse(iso);
  return Number.isFinite(parsed) ? parsed : null;
}

export function expectedReportNameMatches(
  reportName: string,
  options: {
    expectedReportName?: string;
    granularity: JdSelfOperatedGranularity;
    timeMode: JdSelfOperatedTimeMode;
  },
): boolean {
  const clean = normalizeText(reportName).replace(/\.xlsx$/i, "");
  if (options.expectedReportName) {
    return clean === normalizeText(options.expectedReportName).replace(/\.xlsx$/i, "");
  }
  const granularityToken = options.granularity === "配送中心" ? "配送中心" : "RDC";
  const timeToken = options.timeMode === "realtime" ? "实时" : "(?:天|日|离线)";
  return new RegExp(`^全部纵版-\\d{8}-全部-全部-${granularityToken}.*-纵版-${timeToken}$`).test(clean);
}

export function assertJdSelfOperatedDownloadUrl(rawUrl: unknown): string {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_URL_INVALID: 报表下载链接为空");
  }
  let parsed: URL;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_URL_INVALID: 报表下载链接不是有效 URL");
  }
  if (
    parsed.protocol !== "https:"
    || parsed.username
    || parsed.password
    || !/(^|\.)(?:jd\.com|jdcloud-oss\.com)$/i.test(parsed.hostname)
  ) {
    throw new Error(`JD_SELF_OPERATED_DOWNLOAD_URL_INVALID: 报表下载域名不在受控白名单内（${parsed.hostname}）`);
  }
  return parsed.toString();
}

export function parseMyReportApiList(raw: unknown): JdMyReportApiItem[] {
  const payload = asRecord(raw);
  if (!isApiStatusOk(payload)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 我的报表列表接口返回异常");
  }
  const list = asRecord(payload?.content)?.data;
  if (!Array.isArray(list)) {
    throw new Error("JD_SELF_OPERATED_EXPORT_API_FAILED: 我的报表列表缺少 data 数组");
  }
  const items: JdMyReportApiItem[] = [];
  for (const entry of list) {
    const row = asRecord(entry);
    if (!row) continue;
    const reportId = normalizeText(String(row.reportId ?? ""));
    const reportType = normalizeText(String(row.reportType ?? ""));
    const reportName = normalizeText(String(row.reportName ?? ""));
    const createTime = normalizeText(String(row.createTime ?? ""));
    const statusCode = Number(row.status);
    const origin = normalizeText(String(row.origin ?? ""));
    const rawLink = typeof row.downloadLink === "string" && row.downloadLink.trim() ? row.downloadLink.trim() : null;
    if (!reportId || !reportName || !Number.isInteger(statusCode)) continue;
    items.push({
      reportId,
      reportType,
      reportName,
      createTime,
      statusCode,
      downloadLink: rawLink,
      origin,
    });
  }
  return items;
}

export type MyReportApiSelection =
  | { kind: "ready"; item: JdMyReportApiItem }
  | { kind: "pending"; item: JdMyReportApiItem }
  | { kind: "failed"; item: JdMyReportApiItem }
  | { kind: "missing" }
  | { kind: "ambiguous"; count: number };

function classifyReportItem(item: JdMyReportApiItem): MyReportApiSelection {
  if (item.statusCode === 3) return { kind: "failed", item };
  if (item.statusCode === 2 && item.downloadLink) return { kind: "ready", item };
  return { kind: "pending", item };
}

export function selectMyReportApiTask(
  items: readonly JdMyReportApiItem[],
  options: {
    expectedReportName?: string;
    granularity: JdSelfOperatedGranularity;
    timeMode: JdSelfOperatedTimeMode;
    baselineReportIds: readonly string[];
    submittedAtIso: string;
    matchedReportId?: string;
  },
): MyReportApiSelection {
  if (options.matchedReportId) {
    const exact = items.filter((item) => item.reportId === options.matchedReportId);
    if (exact.length > 1) return { kind: "ambiguous", count: exact.length };
    if (exact.length === 1) return classifyReportItem(exact[0]!);
    return { kind: "missing" };
  }

  const baseline = new Set(options.baselineReportIds);
  const submittedMs = Date.parse(options.submittedAtIso);
  const candidates = items.filter((item) => {
    if (item.reportType !== "supplyChainPro") return false;
    if (baseline.has(item.reportId)) return false;
    if (!expectedReportNameMatches(item.reportName, options)) return false;
    const createdMs = parseShanghaiTimestampMs(item.createTime);
    if (Number.isFinite(submittedMs) && createdMs !== null) {
      if (createdMs < submittedMs - 120_000 || createdMs > submittedMs + 60 * 60_000) {
        return false;
      }
    }
    return true;
  });

  if (candidates.length === 0) return { kind: "missing" };
  if (candidates.length > 1) return { kind: "ambiguous", count: candidates.length };
  return classifyReportItem(candidates[0]!);
}

export function assertSelfOperatedTaskManifest(
  manifest: JdSelfOperatedTaskManifest,
  expected: Pick<JdSelfOperatedAccount, "accountKey" | "accountName" | "supplierCode" | "granularity" | "timeMode"> & { planDate: string },
): void {
  if (
    manifest.protocolVersion !== JD_SELF_OPERATED_PROTOCOL_VERSION
    || manifest.accountKey !== expected.accountKey
    || manifest.accountName !== expected.accountName
    || manifest.supplierCode !== expected.supplierCode
    || manifest.granularity !== expected.granularity
    || manifest.timeMode !== expected.timeMode
    || manifest.planDate !== expected.planDate
    || !Array.isArray(manifest.baselineReportIds)
  ) {
    throw new Error("JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH: 恢复清单协议版本、受控自营账号或计划日期不一致");
  }
}

export function shanghaiIsoDay(now = new Date()): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const get = (type: Intl.DateTimeFormatPartTypes) => parts.find((part) => part.type === type)?.value ?? "";
  return `${get("year")}-${get("month")}-${get("day")}`;
}

export function addIsoDays(isoDay: string, deltaDays: number): string {
  const value = new Date(`${isoDay}T00:00:00Z`);
  value.setUTCDate(value.getUTCDate() + deltaDays);
  return value.toISOString().slice(0, 10);
}

/**
 * 校验下载下来的真实商智自营工作簿是否与受控账号和采集口径完全一致。
 * 实时维度下，商智库存为当小时实时库存，出库销量在当日无出库时为前一日（昨日）离线数据，
 * 因此允许 businessDate 为 planDate（今日）或 planDate - 1（昨日）。
 */
export function validateSelfOperatedDownloadedWorkbook(
  parsed: JdSelfOperatedWorkbook,
  account: Pick<JdSelfOperatedAccount, "supplierCode" | "granularity" | "timeMode">,
  planDate: string,
): void {
  if (parsed.supplierCode !== account.supplierCode) {
    throw new Error(`JD_SELF_OPERATED_DOWNLOAD_SUPPLIER_MISMATCH: 报表供应商简码 ${parsed.supplierCode} 与配置 ${account.supplierCode} 不一致`);
  }
  if (parsed.granularity !== account.granularity) {
    throw new Error(`JD_SELF_OPERATED_DOWNLOAD_GRANULARITY_MISMATCH: 报表粒度为 ${parsed.granularity}，期望 ${account.granularity}`);
  }
  const expectedRealtime = account.timeMode === "realtime";
  if (parsed.realtime !== expectedRealtime) {
    throw new Error(`JD_SELF_OPERATED_DOWNLOAD_TIME_MODE_MISMATCH: 报表时间维度不匹配（期望 ${account.timeMode}）`);
  }
  if (!parsed.rows.length) {
    throw new Error("JD_SELF_OPERATED_DOWNLOAD_WORKBOOK_EMPTY: 报表没有有效库存或出库明细");
  }
  const yesterday = addIsoDays(planDate, -1);
  if (expectedRealtime) {
    if (parsed.businessDate !== planDate && parsed.businessDate !== yesterday) {
      throw new Error(`JD_SELF_OPERATED_DOWNLOAD_SOURCE_DATE_MISMATCH: 实时报表数据日 ${parsed.businessDate} 不在 ${yesterday}..${planDate} 范围内`);
    }
  } else if (parsed.businessDate !== yesterday) {
    throw new Error(`JD_SELF_OPERATED_DOWNLOAD_SOURCE_DATE_MISMATCH: 离线日维度报表数据日 ${parsed.businessDate} 不等于昨日 ${yesterday}`);
  }
}
