import { createHash } from "node:crypto";
import * as XLSX from "xlsx";
import { CustomerServiceImportError, parseChatLog, parseCustomerServiceImport, parseSessionWorkbook, type CustomerServiceParseResult } from "../lib/customer-service/import-service";
import { customerServiceStore } from "../lib/jd/customer-service-stores";
import { assertCustomerServicePeriod, JdCustomerServiceWorkflowError, type CustomerServicePeriod } from "../lib/jd/customer-service-workflow";

import { normalizeCustomerServiceDurations } from "./jd-customer-service-duration-normalization";

const separator = "/*****************以下为一通会话************************************/\n";
const BOM_PATTERN = /^\uFEFF/;
const BLOCK_SEPARATOR_PATTERN = /\/\*+\s*以下为一通会话\s*\*+\/\s*/g;
const sha256 = (value: string | Uint8Array) => createHash("sha256").update(value).digest("hex");
function reject(code: string): never { throw new JdCustomerServiceWorkflowError(code); }
const parseDetailCodes = new Set(["MESSAGE_LIMIT_EXCEEDED", "MESSAGE_CONTENT_LIMIT_EXCEEDED", "MESSAGE_TIME_INVALID", "CONVERSATION_BYTES_LIMIT_EXCEEDED"]);
export function customerServicePairParseDetailCode(error: unknown) {
  const code = error instanceof CustomerServiceImportError ? error.code
    : error instanceof JdCustomerServiceWorkflowError && error.code === "PAIR_PARSE_REJECTED" ? error.detailCode : undefined;
  return code && parseDetailCodes.has(code) ? code : "PAIR_FORMAT_INVALID";
}
function fingerprints(parsed: CustomerServiceParseResult) {
  return parsed.conversations.map(row => fingerprint(row)).sort();
}
function fingerprint(row: CustomerServiceParseResult["conversations"][number], ignoreMatch = false) {
  // The daily workbook resets row numbers. These are not business values.
  const skip = new Set(["sourceRowNumber", ...(ignoreMatch ? ["matchStatus", "matchConfidence"] : [])]);
  return sha256(JSON.stringify(Object.fromEntries(Object.entries(row).filter(([key]) => !skip.has(key)))));
}
// A chat-only row whose start lies within two minutes of a day boundary can
// see session rows from the neighbouring day in the full-range parse (marked
// ambiguous) but not in its own day file (chat_only). Only that match label
// may differ; every other business value must still be identical.
const midnightWindowSeconds = 120;
function nearMidnight(value: string) {
  const match = /^\d{4}-\d{2}-\d{2} (\d{2}):(\d{2}):(\d{2})/.exec(value);
  if (!match) return false;
  const seconds = Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
  return seconds <= midnightWindowSeconds || seconds >= 86400 - midnightWindowSeconds;
}
function boundaryRelabelOnly(row: CustomerServiceParseResult["conversations"][number]) {
  return (row.matchStatus === "ambiguous" || row.matchStatus === "chat_only") && !row.sourceRowNumber
    && typeof row.chatStartedAt === "string" && nearMidnight(row.chatStartedAt);
}
export type CustomerServiceDailyFile = {
  date: string; sessionBytes: Uint8Array; chatBytes: Uint8Array;
  sessionSha256: string; chatSha256: string; contentSha256: string;
  summary: CustomerServiceParseResult["summary"]; conversationCount: number; normalizedBytes: number;
};

// Split only existing source material. Reparse every derived pair, then prove
// that its complete business values equal the full-range parse. A midnight
// match that changes under partitioning fails closed rather than being lost.
export function buildCustomerServiceDailyFiles(sessionBytes: Uint8Array, chatBytes: Uint8Array, period: CustomerServicePeriod, storeKey?: string, options: { negativeDurationToMissing?: boolean; closureEvidenceOnly?: boolean } = {}) {
  if (storeKey !== undefined) customerServiceStore(storeKey);
  assertCustomerServicePeriod(period);
  if ([sessionBytes, chatBytes].some(bytes => !bytes.length || bytes.length > 25 * 1024 * 1024)) reject("INVALID_FILE_SIZE");
  const normalized = options.negativeDurationToMissing ? normalizeCustomerServiceDurations(sessionBytes) : { bytes: sessionBytes, anomalies: [] };
  const parsingBytes = normalized.bytes;
  // Evidence still parses every block and applies every resource/date/content
  // boundary. Only the per-conversation import count is irrelevant to closure.
  const policy = options.closureEvidenceOnly === true ? "closure_evidence" : "import";
  let rawChatText: string;
  let full: CustomerServiceParseResult;
  try {
    rawChatText = new TextDecoder("utf-8", { fatal: true }).decode(chatBytes);
    // Parse the raw, unfiltered chat text first (exactly the pre-existing
    // order and error shape): any content-level rejection unrelated to the
    // day-boundary quirk below (encoding, missing separators/speaker lines,
    // invalid timestamps, size/content limits) must surface as
    // PAIR_PARSE_REJECTED from this single call site, the same as before this
    // function ever filtered blocks by date.
    full = parseCustomerServiceImport(parsingBytes, rawChatText, policy);
  } catch (error) { throw new JdCustomerServiceWorkflowError("PAIR_PARSE_REJECTED", customerServicePairParseDetailCode(error), { cause: error }); }
  // JD's chat-log export filters sessions by "end of day" but still includes a
  // handful of conversations that *start* a few seconds into the day right
  // after the requested range's end date (observed 2026-12 on the cutmeat
  // store: two sessions starting 2026-12-01 00:00:01/00:00:04 for a period
  // ending 2026-11-30). Those sessions belong to the *next* day's rolling
  // window and are naturally picked up there; dropping them here avoids
  // rejecting the whole pair for a timing quirk outside this run's control.
  // Only a block starting AFTER period.endDate is dropped -- a block
  // starting BEFORE period.startDate is still a real out-of-scope error (see
  // the rejection below), since that cannot be explained by the same
  // end-of-day export boundary. The raw text already parsed successfully
  // above, so every block here is known-parseable; this loop only sorts
  // blocks by date, it never re-raises a parse error for content already
  // proven parseable (UNRECOGNIZED_LOG_BLOCK/INVALID_LOG_BLOCK would only
  // fire here if parseChatLog's own per-block behavior ever disagreed with
  // its whole-text behavior, which it does not for well-formed input).
  const droppedLogBlocks: { startedAt: string }[] = [];
  const keptChatBlocks: string[] = [];
  for (const block of rawChatText.replace(BOM_PATTERN, "").split(BLOCK_SEPARATOR_PATTERN)) {
    if (!block.trim()) continue;
    let parsedBlock;
    try { parsedBlock = parseChatLog(separator + block, policy); } catch { return reject("UNRECOGNIZED_LOG_BLOCK"); }
    if (parsedBlock.length !== 1) reject("INVALID_LOG_BLOCK");
    const day = parsedBlock[0].startedAt.slice(0, 10);
    if (day > period.endDate) { droppedLogBlocks.push({ startedAt: parsedBlock[0].startedAt }); continue; }
    if (day < period.startDate) reject("FILE_DATE_OUT_OF_SCOPE");
    keptChatBlocks.push(separator + block);
  }
  // Both the final full-range parse and the per-day split below must see the
  // exact same (filtered) chat text, so the fingerprint-equivalence check at
  // the end of this function still holds -- a block dropped above must
  // never reappear in logsByDate, and must never count toward `full` either.
  // Re-parsing here (rather than reusing the raw-text `full` above) is what
  // actually drops the block's conversation(s) from the business-value
  // comparison; the raw-text parse above exists only to preserve the
  // pre-existing error precedence for genuinely malformed input.
  if (droppedLogBlocks.length) {
    const chatText = keptChatBlocks.join(String.fromCharCode(10));
    try { full = parseCustomerServiceImport(parsingBytes, chatText, policy); }
    catch (error) { throw new JdCustomerServiceWorkflowError("PAIR_PARSE_REJECTED", customerServicePairParseDetailCode(error), { cause: error }); }
  }
  const sessions = parseSessionWorkbook(parsingBytes);
  const sourceBook = XLSX.read(parsingBytes, { type: "array", cellDates: false });
  const sourceSheet = sourceBook.SheetNames[0];
  const matrix = XLSX.utils.sheet_to_json<unknown[]>(sourceBook.Sheets[sourceSheet], { header: 1, defval: "", raw: true });
  const rowsByDate = new Map<string, unknown[][]>();
  for (const session of sessions) {
    const day = session.consultedAt.slice(0, 10);
    if (day < period.startDate || day > period.endDate) reject("FILE_DATE_OUT_OF_SCOPE");
    if (storeKey === undefined && session.agent.startsWith("志高厨电")) reject("IMPORT_SHOP_REWRITE_REJECTED");
    const group = rowsByDate.get(day) ?? [];
    group.push(matrix[session.sourceRowNumber - 1]); rowsByDate.set(day, group);
  }
  const logsByDate = new Map<string, string[]>();
  for (const block of keptChatBlocks) {
    const parsed = parseChatLog(block, policy);
    const day = parsed[0].startedAt.slice(0, 10);
    const group = logsByDate.get(day) ?? [];
    group.push(block); logsByDate.set(day, group);
  }
  const dates = [...new Set([...rowsByDate.keys(), ...logsByDate.keys()])].sort();
  if (!dates.length || dates.length > 30) reject("EMPTY_PAIR");
  const results: CustomerServiceDailyFile[] = [];
  const derivedFingerprints: string[] = [];
  let boundaryRelabeledCount = 0;
  const derivedRows: CustomerServiceParseResult["conversations"] = [];
  for (const date of dates) {
    const rows = rowsByDate.get(date); const logs = logsByDate.get(date);
    if (!rows?.length || !logs?.length) reject("UNPAIRED_SOURCE_DAY");
    const book = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(book, XLSX.utils.aoa_to_sheet([matrix[0], ...rows]), sourceSheet);
    const daySessionBytes = new Uint8Array(XLSX.write(book, { type: "array", bookType: "xlsx" }));
    const dayChatBytes = new TextEncoder().encode(logs.join(String.fromCharCode(10)));
    const parsed = parseCustomerServiceImport(daySessionBytes, new TextDecoder().decode(dayChatBytes), policy);
    const normalizedBytes = Buffer.byteLength(JSON.stringify(parsed.conversations));
    if (normalizedBytes > 16 * 1024 * 1024 || daySessionBytes.length > 25 * 1024 * 1024 || dayChatBytes.length > 25 * 1024 * 1024)
      reject("DAILY_PAYLOAD_TOO_LARGE");
    const values = fingerprints(parsed); derivedFingerprints.push(...values); derivedRows.push(...parsed.conversations);
    results.push({ date, sessionBytes: daySessionBytes, chatBytes: dayChatBytes,
      sessionSha256: sha256(daySessionBytes), chatSha256: sha256(dayChatBytes),
      contentSha256: sha256(JSON.stringify(values)), summary: parsed.summary,
      conversationCount: parsed.conversations.length, normalizedBytes });
  }
  if (JSON.stringify(derivedFingerprints.sort()) !== JSON.stringify(fingerprints(full))) {
    // Retry the comparison with the match label ignored only for chat rows next
    // to a day boundary. The daily files (what is imported) stay authoritative.
    const relaxed = (rows: CustomerServiceParseResult["conversations"]) => rows.map(row => fingerprint(row, boundaryRelabelOnly(row))).sort();
    if (JSON.stringify(relaxed(derivedRows)) !== JSON.stringify(relaxed(full.conversations))) reject("DAILY_PARTITION_CHANGED_BUSINESS_VALUES");
    const strict = new Set(derivedRows.map(row => fingerprint(row)));
    boundaryRelabeledCount = full.conversations.filter(row => !strict.has(fingerprint(row))).length;
  }
  return { files: results, durationAnomalies: normalized.anomalies, normalizedSessionSha256: sha256(parsingBytes), sourceSessionSha256: sha256(sessionBytes), sourceChatSha256: sha256(chatBytes),
    summary: full.summary, conversationCount: full.conversations.length,
    // Count + raw start timestamps only (no customer content) -- evidence
    // that a day-boundary artifact was dropped, for operator/log reading.
    droppedLogBlockCount: droppedLogBlocks.length,
    droppedLogBlockStartedAt: droppedLogBlocks.map(block => block.startedAt),
    // Chat-only rows next to a day boundary whose full-range match label
    // (ambiguous) differs from their own day file's (chat_only); imported as
    // in the day file.
    boundaryRelabeledCount };
}
