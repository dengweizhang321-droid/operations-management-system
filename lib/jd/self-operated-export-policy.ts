import type { JdSelfOperatedWorkbook } from "../inventory/jd-self-operated-workbook";
import type { JdSelfOperatedAccount, JdSelfOperatedGranularity, JdSelfOperatedTimeMode } from "./self-operated-registry";

export const JD_SELF_OPERATED_RECOMMEND_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-temp.html?brand=%2Fbrand%2FreportCenter%2FrecommendReport.html";
export const JD_SELF_OPERATED_DETAIL_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/recommend-report-scpro-detail-temp.html?brand=%2Fscbrandweb%2Fbrand%2Fview%2FsupplyReport%2FsupplyChainPro.html";
export const JD_SELF_OPERATED_MY_REPORT_URL =
  "https://jdsz.jd.com/szweb/view/reports-center/my-report-temp.html?brand=%2Fbrand%2FreportCenter%2FmyReport.html";

export type JdSelfOperatedHeaderIdentity = {
  accountName: string;
  roleText: string;
};

export type JdMyReportRow = {
  reportName: string;
  reportType: string;
  createdAt: string;
  status: string;
  hasDownloadAction: boolean;
};

export type JdSelfOperatedTaskManifest = {
  protocolVersion: "jd-self-operated-v1";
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
  baselineFingerprints: string[];
  matchedRowFingerprint?: string;
  downloadedFileName?: string;
  rawFileSha256?: string;
  batchId?: string;
};

export function normalizeText(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

export function assertSelfOperatedHeaderIdentity(
  candidates: readonly JdSelfOperatedHeaderIdentity[],
  expected: Pick<JdSelfOperatedAccount, "accountName">,
): JdSelfOperatedHeaderIdentity {
  const unique = new Map<string, JdSelfOperatedHeaderIdentity>();
  for (const item of candidates) {
    const accountName = normalizeText(item.accountName);
    const roleText = normalizeText(item.roleText);
    if (!accountName) continue;
    unique.set(`${accountName}::${roleText}`, { accountName, roleText });
  }
  const values = [...unique.values()];
  if (values.length !== 1) {
    throw new Error("JD_SELF_OPERATED_IDENTITY_MISMATCH: 页头供应商账号身份不唯一或未显示");
  }
  const current = values[0]!;
  if (current.accountName !== normalizeText(expected.accountName) || !current.roleText.includes("供应商")) {
    throw new Error(`JD_SELF_OPERATED_IDENTITY_MISMATCH: 当前账号“${current.accountName}（${current.roleText}）”与受控自营账号不一致`);
  }
  return current;
}

export function extractGeneratedReportName(modalText: string): string | null {
  const match = modalText.match(/报表【(全部纵版-[^】\s]+)】已生成/);
  return match ? match[1]!.trim() : null;
}

export function buildMyReportRowFingerprint(row: Pick<JdMyReportRow, "reportName" | "reportType" | "createdAt">): string {
  return `${normalizeText(row.reportName)}|${normalizeText(row.reportType)}|${normalizeText(row.createdAt)}`;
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

export type MyReportRowSelection =
  | { kind: "ready"; row: JdMyReportRow; fingerprint: string }
  | { kind: "pending"; row: JdMyReportRow; fingerprint: string }
  | { kind: "failed"; row: JdMyReportRow; fingerprint: string }
  | { kind: "missing" }
  | { kind: "ambiguous"; count: number };

export function selectMyReportTaskRow(
  rows: readonly JdMyReportRow[],
  options: {
    expectedReportName?: string;
    granularity: JdSelfOperatedGranularity;
    timeMode: JdSelfOperatedTimeMode;
    baselineFingerprints: readonly string[];
    submittedAtIso: string;
    matchedRowFingerprint?: string;
  },
): MyReportRowSelection {
  if (options.matchedRowFingerprint) {
    const exact = rows.filter((row) => buildMyReportRowFingerprint(row) === options.matchedRowFingerprint);
    if (exact.length > 1) return { kind: "ambiguous", count: exact.length };
    if (exact.length === 1) {
      const row = exact[0]!;
      const fingerprint = buildMyReportRowFingerprint(row);
      if (/失败/.test(row.status)) return { kind: "failed", row, fingerprint };
      if (/已生成/.test(row.status) && row.hasDownloadAction) return { kind: "ready", row, fingerprint };
      return { kind: "pending", row, fingerprint };
    }
    return { kind: "missing" };
  }

  const baseline = new Set(options.baselineFingerprints);
  const submittedMs = Date.parse(options.submittedAtIso);
  const candidates = rows.filter((row) => {
    if (!/供应链库存/.test(row.reportType)) return false;
    if (!expectedReportNameMatches(row.reportName, options)) return false;
    const fp = buildMyReportRowFingerprint(row);
    if (baseline.has(fp)) return false;
    const createdMs = parseShanghaiTimestampMs(row.createdAt);
    if (Number.isFinite(submittedMs) && createdMs !== null && createdMs < submittedMs - 120_000) {
      return false;
    }
    return true;
  });

  if (candidates.length === 0) return { kind: "missing" };
  if (candidates.length > 1) return { kind: "ambiguous", count: candidates.length };
  const row = candidates[0]!;
  const fingerprint = buildMyReportRowFingerprint(row);
  if (/失败/.test(row.status)) return { kind: "failed", row, fingerprint };
  if (/已生成/.test(row.status) && row.hasDownloadAction) return { kind: "ready", row, fingerprint };
  return { kind: "pending", row, fingerprint };
}

export function assertSelfOperatedTaskManifest(
  manifest: JdSelfOperatedTaskManifest,
  expected: Pick<JdSelfOperatedAccount, "accountKey" | "accountName" | "supplierCode" | "granularity" | "timeMode"> & { planDate: string },
): void {
  if (
    manifest.protocolVersion !== "jd-self-operated-v1"
    || manifest.accountKey !== expected.accountKey
    || manifest.accountName !== expected.accountName
    || manifest.supplierCode !== expected.supplierCode
    || manifest.granularity !== expected.granularity
    || manifest.timeMode !== expected.timeMode
    || manifest.planDate !== expected.planDate
    || !Array.isArray(manifest.baselineFingerprints)
  ) {
    throw new Error("JD_SELF_OPERATED_MANIFEST_MISMATCH: 恢复清单与受控自营账号或计划日期不一致");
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
    throw new Error(`JD_SELF_OPERATED_SUPPLIER_MISMATCH: 报表供应商简码 ${parsed.supplierCode} 与配置 ${account.supplierCode} 不一致`);
  }
  if (parsed.granularity !== account.granularity) {
    throw new Error(`JD_SELF_OPERATED_GRANULARITY_MISMATCH: 报表粒度为 ${parsed.granularity}，期望 ${account.granularity}`);
  }
  const expectedRealtime = account.timeMode === "realtime";
  if (parsed.realtime !== expectedRealtime) {
    throw new Error(`JD_SELF_OPERATED_TIME_MODE_MISMATCH: 报表时间维度不匹配（期望 ${account.timeMode}）`);
  }
  if (!parsed.rows.length) {
    throw new Error("JD_SELF_OPERATED_WORKBOOK_EMPTY: 报表没有有效库存或出库明细");
  }
  const yesterday = addIsoDays(planDate, -1);
  if (expectedRealtime) {
    if (parsed.businessDate !== planDate && parsed.businessDate !== yesterday) {
      throw new Error(`JD_SELF_OPERATED_SOURCE_DATE_MISMATCH: 实时报表数据日 ${parsed.businessDate} 不在 ${yesterday}..${planDate} 范围内`);
    }
  } else if (parsed.businessDate !== yesterday) {
    throw new Error(`JD_SELF_OPERATED_SOURCE_DATE_MISMATCH: 离线日维度报表数据日 ${parsed.businessDate} 不等于昨日 ${yesterday}`);
  }
}

export function granularityOptionLabel(granularity: JdSelfOperatedGranularity): string {
  return granularity === "配送中心" ? "配送中心" : "RDC汇总";
}
