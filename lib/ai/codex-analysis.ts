export type Point = {label: string; value: number | null; previous?: number | null; change?: string | null};
type Metric = {label: string; value: number | string | null; unit?: string; change?: string | null};
export type Chart = {
  type: "trend" | "rank"; title: string; unit?: string; points: Point[]; total?: Point;
  dimension?: string; previousLabel?: string; currentLabel?: string; changeLabel?: string;
};
export type Data = {metrics: Metric[]; chart?: Chart; source?: string; version?: string; asOf?: string; filters?: string; next?: string};
const text = (v: unknown, max = 200) => typeof v === "string" && v.length <= max && !!v.trim()
  && !/[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/.test(v);
const numeric = (v: unknown) => v === null || (typeof v === "number" && Number.isFinite(v) && Math.abs(v) <= Number.MAX_SAFE_INTEGER);
const fields = (v: unknown, keys: string): v is Record<string,unknown> => !!v && typeof v === "object" &&
  !Array.isArray(v) && Object.keys(v).every(k => keys.split(" ").includes(k));
const unit = (v: unknown) => v === undefined || text(v, 24);

function point(p: unknown) {
  return fields(p, "label value previous change") && text(p.label, 100) && numeric(p.value)
    && (p.previous === undefined || numeric(p.previous)) && (p.change == null || text(p.change, 80));
}

function period(label: string) {
  const m = /^(\d{4})[-年/](\d{1,2})(?:[-月/](\d{1,2})日?|月)?$/.exec(label);
  if (!m || +m[2] < 1 || +m[2] > 12 || (m[3] && (+m[3] < 1 || +m[3] > 31))) return;
  return Number(m[1])*10000 + Number(m[2])*100 + Number(m[3] || 0);
}

function normalize(chart: Chart): Chart {
  const dated = chart.points.every(p => period(p.label) !== undefined);
  const type = chart.type ?? (dated ? "trend" : "rank");
  const points = [...chart.points];
  if (type === "rank") points.sort((a,b) => (b.value ?? -Infinity) - (a.value ?? -Infinity));
  else if (dated) points.sort((a,b) => period(a.label)! - period(b.label)!);
  return {...chart, type, points};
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

export function parse(raw: string): Data | null {
  if (raw.length > 64_000) return null;
  let d: unknown;
  try { d = JSON.parse(raw); } catch { return null; }
  if (!fields(d, "metrics chart source version asOf filters next")) return null;
  if (![d.source, d.version, d.asOf, d.filters, d.next].every(v => v === undefined || text(v, 400))) return null;
  const metrics = d.metrics === undefined ? [] : d.metrics;
  if (!Array.isArray(metrics) || metrics.length > 4 || (!metrics.length && !d.chart) ||
    !metrics.every(m => fields(m, "label value change unit") && text(m.label, 80) && (numeric(m.value) || text(m.value, 80)) &&
      unit(m.unit) && (m.change == null || text(m.change, 80)))) return null;
  const c = d.chart;
  if (c === undefined) return {...d, metrics} as Data;
  if (!fields(c, "type title unit points dimension previousLabel currentLabel changeLabel total")
    || (c.type !== undefined && c.type !== "rank" && c.type !== "trend") || !text(c.title) || !unit(c.unit)
    || ![c.dimension,c.previousLabel,c.currentLabel,c.changeLabel].every(v => v === undefined || text(v,80))
    || (c.total !== undefined && !point(c.total)) || !Array.isArray(c.points)
    || !c.points.length || c.points.length > 100 || !c.points.every(point)) return null;
  const chart = normalize(c as Chart);
  const rows = chart.total ? [chart.total, ...chart.points] : chart.points;
  const visible = metrics.map((m: Metric) => {
    const point = rows.find(p => p.label === m.label && p.previous !== undefined);
    return point && (!point.previous || point.value === null) ? {...m,change:undefined} : m;
  });
  return {...d, chart, metrics: visible.length ? visible : cards(chart)} as Data;
}


// Upgrade only simple GFM tables with an unambiguous dimension and unit.
// The original table and its copy/expand controls remain the source of truth.
export function fromTable(markdown: string): Data | null {
  if (markdown.length > 32000 || /[\\`<>\[\]]/.test(markdown)) return null;
  const lines = markdown.trim().split(/\r?\n/);
  if (lines.length < 4 || lines.length > 103) return null;
  const split = (line: string) => line.trim().replace(/^\||\|$/g,"").split("|").map(s => s.trim().replace(/^\*\*(.+)\*\*$/, "$1"));
  const heading = split(lines[0]);
  if (![2,4].includes(heading.length)) return null;
  const [dimension, first, second, changeLabel] = heading;
  if (!/^(渠道|店铺|平台|品类|品牌|商品|地区|日期|月份|时间|季度|周)$/.test(dimension)) return null;
  const read = (s: string) => /^(.{1,50}?)\s*[（(](元|万元|分|件|台|单|人|次|%)[）)]$/.exec(s);
  const left = read(first), right = second ? read(second) : null;
  if (!left || (second !== undefined && (!right || left[2] !== right[2] || !/^(环比|同比|增幅|变化率)(?:[（(]%[）)])?$/.test(changeLabel)))) return null;
  const isTime = /^(日期|月份|时间|季度|周)$/.test(dimension);
  const parseNumber = (s: string): number | null | undefined => {
    if (/^(?:—|--|缺测|暂无|无数据|N\/A)$/.test(s)) return null;
    if (!/^[+−-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?$/.test(s)) return;
    const value = Number(s.replaceAll(",","").replace("−","-"));
    return numeric(value) ? value : undefined;
  };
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
  if (points.length < 2 || points.length > 100 || (isTime && !points.every(p => period(p.label) !== undefined))) return null;
  const chart = normalize({type:isTime ? "trend" : "rank", dimension, unit:left[2], points, total,
    title: (right ?? left)[1] + (isTime ? "趋势" : " · " + dimension + "排名"),
    previousLabel: right ? left[1] : undefined, currentLabel: (right ?? left)[1], changeLabel});
  return {chart, metrics:cards(chart)};
}
