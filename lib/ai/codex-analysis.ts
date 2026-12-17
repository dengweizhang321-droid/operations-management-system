export type Point = {label: string; value: number | null; previous?: number | null; change?: string | null};
export type ChartSeries = {
  key: string; label: string; unit?: string; kind?: "bar" | "line" | "dashed"; values: Array<number | null>;
};
export type Metric = {
  label: string; value: number | string | null; unit?: string;
  change?: string | null; mom?: string | null; yoy?: string | null;
};
export type Chart = {
  type: "trend" | "rank"; title: string; unit?: string; points: Point[]; total?: Point;
  dimension?: string; previousLabel?: string; currentLabel?: string; changeLabel?: string;
  series?: ChartSeries[];
};
export type Data = {metrics: Metric[]; chart?: Chart; source?: string; version?: string; asOf?: string; filters?: string; next?: string};
const text = (v: unknown, max = 200) => typeof v === "string" && v.length <= max && !!v.trim()
  && !/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/.test(v);
const numeric = (v: unknown) => v === null || (typeof v === "number" && Number.isFinite(v) && Math.abs(v) <= Number.MAX_SAFE_INTEGER);
const fields = (v: unknown, keys: string): v is Record<string,unknown> => !!v && typeof v === "object" &&
  !Array.isArray(v) && Object.keys(v).every(k => keys.split(" ").includes(k));
// Optional strings may be explicitly null in persisted model replies. Only
// normalize known keys on the freshly decoded object, never values or labels.
function optionalText(row: Record<string, unknown>, keys: string[], limit: number) {
  for (const key of keys) {
    if (row[key] === null) delete row[key];
    else if (row[key] !== undefined && !text(row[key], limit)) return false;
  }
  return true;
}

function point(p: unknown) {
  return fields(p, "label value previous change") && text(p.label, 100) && numeric(p.value)
    && (p.previous === undefined || numeric(p.previous)) && (p.change == null || text(p.change, 80));
}

function seriesItem(s: unknown, expectedLen: number) {
  return fields(s, "key label unit kind values")
    && text(s.key, 40) && text(s.label, 60)
    && optionalText(s, ["unit"], 24)
    && (s.kind === undefined || s.kind === "bar" || s.kind === "line" || s.kind === "dashed")
    && Array.isArray(s.values) && s.values.length === expectedLen && s.values.every(numeric);
}

// Only order periods at a single, explicit granularity. Do not guess a
// missing year, conflate quarters with months or turn bad dates into zero.
function period(label: string): [string, number] | undefined {
  const special = /^(\d{4})(?:年|-)?(?:Q([1-4])|第?([1-4])季度|W(\d{1,2})|第(\d{1,2})周)$/i.exec(label);
  if (special) {
    const quarter = special[2] ?? special[3];
    const n = Number(quarter ?? special[4] ?? special[5]);
    if (n >= 1 && n <= 53) return [quarter ? "quarter" : "week", Number(special[1])*100+n];
    return;
  }
  const match = /^(\d{4})(?:[-/](\d{1,2})(?:[-/](\d{1,2}))?|年(\d{1,2})月(?:(\d{1,2})日)?)$/.exec(label);
  if (!match) return;
  const year = +match[1], month = Number(match[2] ?? match[4]), date = match[3] ?? match[5];
  if (month < 1 || month > 12) return;
  if (!date) return ["month",year*100+month];
  if (+date < 1 || +date > new Date(Date.UTC(year,month,0)).getUTCDate()) return;
  return ["day",year*10000+month*100+Number(date)];
}

function datedPoints(points: Point[]) {
  const dates = points.map(p => period(p.label));
  return dates.every(d => d && d[0] === dates[0]?.[0]);
}

const SUMMARY_POINT_LABEL_RE = /^(?:合\s*计|总\s*计|小\s*计|汇\s*总|总\s*和|全部合计|全渠道合计|total|subtotal|grand\s*total|summary)$/i;

function normalize(chart: Chart): Chart {
  let indexed = chart.points.map((point, index) => ({ point, index }));
  let total = chart.total;
  const nonSummary = indexed.filter(item => !SUMMARY_POINT_LABEL_RE.test(item.point.label.trim()));
  if (nonSummary.length > 0 && nonSummary.length < indexed.length) {
    if (!total) {
      total = indexed.find(item => SUMMARY_POINT_LABEL_RE.test(item.point.label.trim()))?.point;
    }
    indexed = nonSummary;
  }
  const dated = datedPoints(indexed.map(item => item.point));
  const type = chart.type ?? (dated ? "trend" : "rank");
  if (type === "rank") indexed.sort((a,b) => (b.point.value ?? -Infinity) - (a.point.value ?? -Infinity));
  else if (dated) indexed.sort((a,b) => period(a.point.label)![1] - period(b.point.label)![1]);
  const points = indexed.map(item => item.point);
  const series = chart.series?.map(s => ({
    ...s,
    values: indexed.map(item => s.values[item.index] ?? null),
  }));
  return {...chart, type, points, ...(series ? { series } : {}), ...(total ? { total } : {})};
}

// Only present values carried by the reply. Never derive totals or changes here.
export function changeOf(point: Point) {
  return point.previous == null || point.previous === 0 || point.value == null ? null : point.change;
}

function cards(chart: Chart): Metric[] {
  const main = chart.type === "trend" ? chart.points.slice(-3) : chart.points;
  const entries = chart.total ? [chart.total, ...main] : main;
  return entries.filter(p => p.value !== null).slice(0,3).map(p => ({
    label: p.label, value: p.value, unit: chart.unit,
    change: changeOf(p) ? [chart.changeLabel, p.change].filter(Boolean).join(" ") : undefined,
  }));
}

// Split metric comparison labels into top (MoM / 环比 above the big number)
// and bottom (YoY / 同比 below the big number), supporting both structured
// {mom, yoy} fields and legacy combined `change` strings.
export function splitMetricChanges(metric: Pick<Metric, "change" | "mom" | "yoy">): { top?: string; bottom?: string } {
  let top = metric.mom?.trim() || undefined;
  let bottom = metric.yoy?.trim() || undefined;
  const rawChange = metric.change?.trim();
  if (rawChange && (!top || !bottom)) {
    const parts = rawChange.split(/[，,;；|/]+/).map(s => s.trim()).filter(Boolean);
    for (const part of parts) {
      if (/(?:环比|较前|较昨[日天]|较上[周月]|MoM|QoQ|WoW)/i.test(part)) {
        if (!top) top = part;
      } else if (/(?:同比|较去年|去年同期|上年同期|YoY)/i.test(part)) {
        if (!bottom) bottom = part;
      } else if (!bottom) {
        bottom = part;
      }
    }
  }
  return { ...(top ? { top } : {}), ...(bottom ? { bottom } : {}) };
}

export function parse(raw: string): Data | null {
  if (raw.length > 64_000) return null;
  let d: unknown;
  try { d = JSON.parse(raw); } catch { return null; }
  if (!fields(d, "metrics chart source version asOf filters next")) return null;
  if (!optionalText(d, ["source","version","asOf","filters","next"], 400)) return null;
  const metrics = d.metrics ?? [];
  if (!Array.isArray(metrics) || metrics.length > 4 || (!metrics.length && !d.chart) ||
    !metrics.every(m => fields(m, "label value change unit mom yoy") && text(m.label, 80) && (numeric(m.value) || text(m.value, 80)) &&
      optionalText(m, ["unit"], 24) && (m.change == null || text(m.change, 80))
      && (m.mom == null || text(m.mom, 80)) && (m.yoy == null || text(m.yoy, 80)))) return null;
  const c = d.chart;
  if (c == null) return {...d, metrics, chart: undefined} as Data;
  if (!fields(c, "type title unit points dimension previousLabel currentLabel changeLabel total series")
    || (c.type !== undefined && c.type !== "rank" && c.type !== "trend") || !text(c.title) || !optionalText(c, ["unit"], 24)
    || !optionalText(c, ["dimension","previousLabel","currentLabel","changeLabel"], 80)
    || (c.total != null && !point(c.total)) || !Array.isArray(c.points)
    || !c.points.length || c.points.length > 100 || !c.points.every(point)) return null;
  const pointCount = c.points.length;
  if (c.series !== undefined && (!Array.isArray(c.series) || c.series.length < 2 || c.series.length > 4
    || !c.series.every(item => seriesItem(item, pointCount)))) return null;
  const chart = normalize(c as Chart);
  // For a comparison, a missing previous cell carries no direction, even
  // when the model has also supplied a conflicting change on a metric.
  const compare = chart.total?.previous !== undefined || chart.points.some(p => p.previous !== undefined);
  const rows = chart.total ? [chart.total, ...chart.points] : chart.points;
  const visible = metrics.map((m: Metric) => {
    const point = compare && rows.find(p => p.label === m.label);
    return point && (!point.previous || point.value === null) ? {...m, change: undefined, mom: undefined, yoy: undefined} : m;
  });
  return {...d, chart, metrics: visible.length ? visible : cards(chart)} as Data;
}

// Markdown may close an unfinished fence at EOF. Require a literal matching
// closer from the final reply before interpreting even syntactically valid JSON.
export function parseAnalysisBlock(block: string, raw: string) {
  const lines = block.trim().split(/\r?\n/);
  const open = /^(`{3,}|~{3,})analysis[ \t]*$/.exec(lines[0]);
  const close = lines.at(-1)?.trim();
  if (!open || !close || close.length < open[1].length || close !== open[1][0].repeat(close.length)) return null;
  return parse(raw);
}

/**
 * Convert ```analysis JSON fences into human-readable Markdown (KPI bullets + GFM table)
 * for clipboard copy, memory prefill, and offline HTML/MD report exports.
 */
export function renderAnalysisFencesToReadableMarkdown(markdown: string): string {
  if (!markdown.includes("analysis")) return markdown;
  const lines = markdown.replace(/\r\n/g, "\n").split("\n");
  const out: string[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    const open = /^(\s*)(`{3,}|~{3,})analysis[ \t]*$/.exec(line);
    if (!open) {
      out.push(line);
      i += 1;
      continue;
    }
    const fenceChar = open[2]![0]!;
    const fenceLen = open[2]!.length;
    const blockLines = [line];
    const bodyLines: string[] = [];
    i += 1;
    let closed = false;
    while (i < lines.length) {
      const cur = lines[i] ?? "";
      blockLines.push(cur);
      const trimmed = cur.trim();
      if (trimmed.length >= fenceLen && trimmed === fenceChar.repeat(trimmed.length)) {
        closed = true;
        i += 1;
        break;
      }
      bodyLines.push(cur);
      i += 1;
    }
    const parsed = closed ? parseAnalysisBlock(blockLines.join("\n"), bodyLines.join("\n")) : null;
    if (!parsed) {
      out.push(...blockLines);
      continue;
    }
    const fmt = (v: number | string | null | undefined) =>
      v === null || v === undefined ? "缺测" : typeof v === "number" ? v.toLocaleString("zh-CN") : v;
    if (parsed.metrics.length) {
      out.push("**核心指标**");
      for (const m of parsed.metrics) {
        const val = `${fmt(m.value)}${m.unit && m.value !== null ? m.unit : ""}`;
        const delta = m.value !== null ? splitMetricChanges(m) : {};
        const deltaText = [delta.top, delta.bottom].filter(Boolean).join("，");
        out.push(`- ${m.label}：${val}${deltaText ? `（${deltaText}）` : ""}`);
      }
      out.push("");
    }
    if (parsed.chart) {
      const c = parsed.chart;
      const unit = c.unit ? `（${c.unit}）` : "";
      const first = c.dimension ?? (c.series?.length ? "日期" : "项目");
      const hasPrev = c.points.some(p => p.previous !== undefined) || c.total?.previous !== undefined;
      out.push(`**${c.title}**${c.unit && !c.series?.length ? `（单位：${c.unit}）` : ""}`);
      const all = c.total ? [...c.points, c.total] : c.points;
      if (c.series?.length) {
        out.push(`| ${first} | ${c.series.map(s => `${s.label}${s.unit ? `（${s.unit}）` : ""}`).join(" | ")} |`);
        out.push(`| ${["---", ...c.series.map(() => "---")].join(" | ")} |`);
        c.points.forEach((p, idx) => {
          out.push(`| ${p.label} | ${c.series!.map(s => fmt(s.values[idx] ?? null)).join(" | ")} |`);
        });
      } else if (hasPrev) {
        out.push(`| ${first} | ${(c.previousLabel ?? "上期") + unit} | ${(c.currentLabel ?? "本期") + unit} | ${c.changeLabel ?? "变动"} |`);
        out.push("| --- | --- | --- | --- |");
        for (const p of all) {
          out.push(`| ${p.label} | ${fmt(p.previous ?? null)} | ${fmt(p.value)} | ${changeOf(p) ?? "—"} |`);
        }
      } else {
        out.push(`| ${first} | ${(c.currentLabel ?? c.title) + unit} |`);
        out.push("| --- | --- |");
        for (const p of all) {
          out.push(`| ${p.label} | ${fmt(p.value)} |`);
        }
      }
      out.push("");
    }
    const meta = [
      parsed.source ? `来源：${parsed.source}` : "",
      parsed.version ? `版本：${parsed.version}` : "",
      parsed.asOf ? `截至：${parsed.asOf}` : "",
      parsed.filters ? `筛选：${parsed.filters}` : "",
    ].filter(Boolean);
    if (meta.length) {
      out.push(`> ${meta.join(" · ")}`);
      out.push("");
    }
  }
  return out.join("\n").replace(/\n{3,}/g, "\n\n").trim();
}

function parseNumber(s: string): number | null | undefined {
  if (/^(?:—|--|缺测|暂无|无数据|N\/A)$/.test(s)) return null;
  if (!/^[+−-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$/.test(s)) return;
  const value = Number(s.replaceAll(",","").replace("−","-"));
  return numeric(value) ? value : undefined;
}

// A related-category table can describe a different population from the KPI
// cards. Rank one explicit amount column only, without deriving cards or totals.
function salesRank(heading: string[], rows: string[][]): Data | null {
  const dimension = heading[0];
  if (!/^(?:ERP\s*)?(渠道|店铺|平台|品类|品牌|商品|地区)$/i.test(dimension)) return null;
  const amounts = heading.map(h => /^((?:(?:最近|近)\d{1,3}天|本月|当月|本期)?净销售额)\s*(?:[（(](元|万元|分)[）)])?$/.exec(h));
  const column = amounts.findIndex(Boolean);
  const match = amounts[column];
  if (!match || amounts.filter(Boolean).length !== 1) return null;
  // Treat a second sales header as ambiguous unless it is explicitly a
  // period comparison with percentage (or missing) cells.
  for (const [i,header] of heading.entries()) {
    if (i === column || !header.includes("净销售额")) continue;
    if (!/较|环比|同比/.test(header) ||
      !rows.every(row => /^(?:[+−-]?\d+(?:\.\d+)?%|—|--|不可算|缺测)$/.test(row[i]))) return null;
  }
  const labels = new Set<string>();
  const points: Point[] = [];
  let currency: string | undefined = match[2];
  for (const cells of rows) {
    const label = cells[0];
    if (cells.length !== heading.length || !text(label,100) || labels.has(label)) return null;
    labels.add(label);
    if (/^(合计|总计)$/.test(label)) continue;
    if (/(小计|合计|总计|汇总)/.test(label)) return null;
    const cell = cells[column];
    const suffix = /(万元|元|分)$/.exec(cell)?.[1];
    const value = parseNumber(suffix ? cell.slice(0,-suffix.length).trimEnd() : cell);
    if (value === undefined || (value !== null && !suffix && !match[2])) return null;
    if (suffix && currency && currency !== suffix) return null;
    currency ??= suffix;
    points.push({label,value});
  }
  if (!currency || points.length > 100 || points.filter(p => p.value !== null).length < 2) return null;
  const chart = normalize({type:"rank", dimension, unit:currency, points, currentLabel:match[1],
    title:match[1] + " · " + dimension + "排名"});
  return {chart, metrics:[]};
}

// Upgrade only simple GFM tables with an unambiguous dimension and unit.
// The original table and its copy/expand controls remain the source of truth.
export function fromTable(markdown: string): Data | null {
  if (markdown.length > 32000 || /[\\`<>\[\]]/.test(markdown)) return null;
  const lines = markdown.trim().split(/\r?\n/);
  if (lines.length < 4 || lines.length > 103) return null;
  const split = (line: string) => line.trim().replace(/^\||\|$/g,"").split("|").map(s => s.trim().replace(/^\*\*(.+)\*\*$/, "$1"));
  const heading = split(lines[0]);
  if (heading.length < 2 || heading.length > 12) return null;
  const sales = () => salesRank(heading, lines.slice(2).map(split));
  if (![2,4].includes(heading.length)) return sales();
  const [dimension, first, second, changeLabel] = heading;
  if (!/^(渠道|店铺|平台|品类|品牌|商品|地区|日期|月份|时间|季度|周)$/.test(dimension)) return sales();
  const read = (s: string) => /^(.{1,50}?)\s*[（(](元|万元|分|件|台|单|人|次|%)[）)]$/.exec(s);
  const left = read(first), right = second ? read(second) : null;
  if (!left || (second !== undefined && (!right || left[2] !== right[2] || !/^(环比|同比|增幅|变化率)(?:[（(]%[）)])?$/.test(changeLabel)))) return sales();
  // Avoid comparing two unrelated metrics merely because both are in yuan.
  if (right) {
    const before = left[1].trim(), after = right[1].trim();
    const a = period(before), b = period(after);
    const pairs = [
      ["上月","本月"], ["上月","当月"], ["上期","本期"], ["上期","当期"], ["上周","本周"],
      ["上季度","本季度"], ["上季","本季"], ["去年同期","今年同期"], ["去年同期","本期"],
      ["上年同期","本期"], ["昨日","今日"], ["昨天","今天"], ["基期","报告期"],
    ];
    const paired = pairs.some(([prior, current]) => before.startsWith(prior) && after.startsWith(current)
      && before.slice(prior.length).trim() === after.slice(current.length).trim());
    const month = /^(1[0-2]|0?[1-9])月(.*)$/;
    const start = month.exec(before), end = month.exec(after);
    if (!paired && !(start && end && +start[1] < +end[1] && start[2] === end[2])
        && !(a && b && a[0] === b[0] && a[1] < b[1])) return null;
  }
  const isTime = /^(日期|月份|时间|季度|周)$/.test(dimension);
  const labels = new Set<string>();
  const points: Point[] = [];
  let total: Point | undefined;
  for (const line of lines.slice(2)) {
    const parts = split(line);
    const [label, a, b, change] = parts;
    if (parts.length !== (right ? 4 : 2) || !text(label,100) || labels.has(label)) return null;
    labels.add(label);
    const value = parseNumber(right ? b : a);
    if (value === undefined) return null;
    const row: Point = {label,value};
    if (right) {
      const previous = parseNumber(a);
      if (previous === undefined || !/^(?:[+−-]?\d+(?:\.\d+)?%|—|--|不可算|缺测)$/.test(change)) return null;
      row.previous = previous;
      row.change = change.endsWith("%") ? change : null;
    }
    if (/^(合计|总计)$/.test(label)) {
      if (total) return null;
      total = row;
    } else points.push(row);
  }
  if (points.length < 2 || points.length > 100 || (isTime && !datedPoints(points))) return null;
  const chart = normalize({type:isTime ? "trend" : "rank", dimension, unit:left[2], points, total,
    title: (right ?? left)[1] + (isTime ? "趋势" : " · " + dimension + "排名"),
    previousLabel: right ? left[1] : undefined, currentLabel: (right ?? left)[1], changeLabel});
  return {chart, metrics:cards(chart)};
}
