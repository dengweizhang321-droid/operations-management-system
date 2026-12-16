import * as XLSX from "xlsx";

export const LARGE_FILE_CHAT_LIMIT_BYTES = 512 * 1024;
export const SCHEDULE_DRAFT_STORAGE_KEY = "teruisi-ai-schedule-prefill:v1";

export type SchedulePrefillDraft = {
  name: string;
  prompt: string;
  createdAt: string;
};

const WEEKDAY_LABELS = ["", "周一", "周二", "周三", "周四", "周五", "周六", "周日"] as const;

export function formatScheduleWeekday(day: number): string {
  if (Number.isInteger(day) && day >= 1 && day <= 7) {
    return WEEKDAY_LABELS[day] ?? `周${day}`;
  }
  return `第${day}天`;
}

export function formatCentsToYuan(cents: number | null | undefined, emptyLabel = "不可合计或测算"): string {
  if (typeof cents !== "number" || !Number.isFinite(cents)) return emptyLabel;
  const yuan = cents / 100;
  return `¥${yuan.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

export function detectMemoryRiskHint(content: string): string | null {
  const trimmed = content.trim();
  if (!trimmed) return null;
  if (/(?:20\d{2}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?|今天|昨天|前天|本周|上周|本月|上月|昨日|今日)/.test(trimmed)) {
    return "检测到具体日期或短期时间词：经营数据应实时查询，建议去除日期后再保存为长期个人记忆，否则可能被服务端拦截。";
  }
  if (/(?:[¥￥]\s*\d|\d+(?:\.\d+)?\s*(?:万元|亿元|元|单|件|%|个百分点))/.test(trimmed)) {
    return "检测到具体金额、数量或百分比数值：建议只保存稳定偏好或分析口径，不固化瞬时经营数字。";
  }
  return null;
}

/**
 * Protect long numeric IDs (SKUs, order numbers, tracking numbers) and leading-zero codes
 * from Excel automatic float/scientific-notation coercion.
 */
export function shouldPreserveExcelText(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  if (/^0\d+$/.test(trimmed)) return true;
  if (/^\d{12,}$/.test(trimmed)) return true;
  if (/^[=+\-@]/.test(trimmed) && !/^[-+]?\d+(?:\.\d+)?$/.test(trimmed)) return true;
  return false;
}

function sanitizeSheetName(name: string): string {
  const cleaned = name.replace(/[\\/*?:[\]]+/g, "_").trim().replace(/^'+|'+$/g, "");
  return Array.from(cleaned || "数据表").slice(0, 31).join("");
}

export function buildExcelWorkbookBytes(
  columns: string[],
  rows: (string | number | boolean | null | undefined)[][],
  sheetName = "数据表",
): Uint8Array {
  const aoa: (string | number | boolean | null)[][] = [
    columns.map((c) => String(c ?? "")),
    ...rows.map((row) =>
      columns.map((_, idx) => {
        const cell = row[idx];
        return cell === undefined ? null : cell;
      }),
    ),
  ];
  const sheet = XLSX.utils.aoa_to_sheet(aoa);
  // Enforce string cell type for long numeric IDs, leading-zero codes, and formula-like text,
  // while converting plain/comma-formatted numeric strings into real Excel numeric cells so SUM/sort work.
  for (let r = 1; r < aoa.length; r += 1) {
    for (let c = 0; c < columns.length; c += 1) {
      const value = aoa[r]?.[c];
      if (value == null) continue;
      const addr = XLSX.utils.encode_cell({ r, c });
      if (typeof value === "string") {
        if (shouldPreserveExcelText(value)) {
          sheet[addr] = { t: "s", v: value, z: "@" };
        } else {
          const trimmed = value.trim();
          if (/^[-+]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$/.test(trimmed)) {
            const num = Number(trimmed.replaceAll(",", ""));
            if (Number.isFinite(num) && Math.abs(num) < 1e11) {
              sheet[addr] = { t: "n", v: num };
            }
          }
        }
      } else if (typeof value === "number" && Number.isInteger(value) && Math.abs(value) >= 1e11) {
        sheet[addr] = { t: "s", v: String(value), z: "@" };
      }
    }
  }
  sheet["!cols"] = columns.map((col, colIdx) => {
    let width = Math.min(36, Math.max(10, col.length * 2 + 2));
    for (const row of rows.slice(0, 100)) {
      const str = row[colIdx] == null ? "" : String(row[colIdx]);
      width = Math.min(42, Math.max(width, Math.min(42, str.length + 3)));
    }
    return { wch: width };
  });
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, sheet, sanitizeSheetName(sheetName));
  const out = XLSX.write(wb, { bookType: "xlsx", type: "array" }) as ArrayBuffer | Uint8Array;
  return out instanceof Uint8Array ? out : new Uint8Array(out);
}

const SUMMARY_ROW_LABEL_RE = /^(?:合\s*计|总\s*计|小\s*计|汇\s*总|总\s*和|全部合计|全渠道合计|total|subtotal|grand\s*total|summary)$/i;
const PREFERRED_ENTITY_COL_RE = /(?:店铺|门店|商品|货品|名称|标题|sku|spu|品类|类目|子类目|品牌|仓库|渠道|日期|月份|周|周期|计划|关键词)/i;
const RANK_OR_INDEX_COL_RE = /^(?:排名|序号|名次|rank|no\.?|#)$/i;

/** Detect summary/total rows (e.g. 合计 / 总计 / 小计) so charts never double-count totals. */
export function isSummaryTableRow(
  row: readonly (string | number | boolean | null | undefined)[],
  textColIndices: readonly number[],
): boolean {
  const colsToCheck = textColIndices.length ? textColIndices.slice(0, 3) : [0, 1];
  for (const colIdx of colsToCheck) {
    const raw = row[colIdx];
    if (typeof raw !== "string") continue;
    const cleaned = raw.replace(/\*\*/g, "").trim();
    if (cleaned && SUMMARY_ROW_LABEL_RE.test(cleaned)) {
      return true;
    }
  }
  return false;
}

/** Pick the most informative non-numeric column for chart x-axis / donut legend labels. */
export function pickChartLabelColumn(
  columns: readonly string[],
  rows: readonly (readonly (string | number | boolean | null | undefined)[])[],
  numericCols: readonly number[],
): number {
  const numericSet = new Set(numericCols);
  const candidates: number[] = [];
  for (let i = 0; i < columns.length; i += 1) {
    if (!numericSet.has(i)) candidates.push(i);
  }
  if (!candidates.length) return 0;
  if (candidates.length === 1) return candidates[0]!;
  const sample = rows.slice(0, 50);
  let bestCol = candidates[0]!;
  let bestScore = -1;
  for (const colIdx of candidates) {
    const header = String(columns[colIdx] ?? "").trim();
    const values = new Set<string>();
    let nonEmpty = 0;
    for (const row of sample) {
      const val = row[colIdx];
      const text = val === null || val === undefined ? "" : String(val).trim();
      if (text) {
        nonEmpty += 1;
        values.add(text);
      }
    }
    const uniqueness = nonEmpty > 0 ? values.size / nonEmpty : 0;
    const isRank = RANK_OR_INDEX_COL_RE.test(header);
    const isPreferred = PREFERRED_ENTITY_COL_RE.test(header);
    // Prioritize distinct entity columns (e.g. 店铺 with 20/20 unique values) over low-cardinality grouping columns (e.g. 平台 with 6/20).
    const score = (isRank ? -1 : uniqueness * 10) + (isPreferred ? 1.5 : 0) + (nonEmpty > 0 ? 0.1 : 0);
    if (score > bestScore) {
      bestScore = score;
      bestCol = colIdx;
    }
  }
  return bestCol;
}

export function buildCsvContent(
  columns: string[],
  rows: (string | number | boolean | null | undefined)[][],
): string {
  const encodeCell = (raw: string | number | boolean | null | undefined): string => {
    if (raw == null) return "";
    let text = String(raw);
    const trimmed = text.trim();
    const safeSignedNumber = /^[-+]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?%?$/.test(trimmed);
    if (!safeSignedNumber && /^[\s\u200b-\u200f\u2060]*[=+\-@\t\r＝＋＠－]/.test(text)) {
      text = `'${text}`;
    }
    if (/[",\r\n]/.test(text)) {
      return `"${text.replace(/"/g, '""')}"`;
    }
    return text;
  };
  const lines = [
    columns.map(encodeCell).join(","),
    ...rows.map((row) => columns.map((_, idx) => encodeCell(row[idx])).join(",")),
  ];
  return `\uFEFF${lines.join("\r\n")}`;
}

export function saveSchedulePrefillDraft(draft: SchedulePrefillDraft): void {
  try {
    sessionStorage.setItem(SCHEDULE_DRAFT_STORAGE_KEY, JSON.stringify(draft));
  } catch { /* ignore restricted storage */ }
}

export function consumeSchedulePrefillDraft(): SchedulePrefillDraft | null {
  try {
    const raw = sessionStorage.getItem(SCHEDULE_DRAFT_STORAGE_KEY);
    if (!raw) return null;
    sessionStorage.removeItem(SCHEDULE_DRAFT_STORAGE_KEY);
    const parsed = JSON.parse(raw) as Partial<SchedulePrefillDraft>;
    if (typeof parsed.prompt !== "string" || !parsed.prompt.trim()) return null;
    return {
      name: typeof parsed.name === "string" && parsed.name.trim() ? parsed.name.trim().slice(0, 100) : "AI 对话定时推送",
      prompt: parsed.prompt.trim().slice(0, 4000),
      createdAt: typeof parsed.createdAt === "string" ? parsed.createdAt : new Date().toISOString(),
    };
  } catch {
    return null;
  }
}
