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

function normalize(chart: Chart): Chart {
  const dated = datedPoints(chart.points);
  const type = chart.type ?? (dated ? "trend" : "rank");
  const points = [...chart.points];
  if (type === "rank") points.sort((a,b) => (b.value ?? -Infinity) - (a.value ?? -Infinity));
  else if (dated) points.sort((a,b) => period(a.label)![1] - period(b.label)![1]);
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
  const metrics = d.metrics ?? [];
  if (!Array.isArray(metrics) || metrics.length > 4 || (!metrics.length && !d.chart) ||
    !metrics.every(m => fields(m, "label value change unit") && text(m.label, 80) && (numeric(m.value) || text(m.value, 80)) &&
      unit(m.unit) && (m.change == null || text(m.change, 80)))) return null;
  const c = d.chart;
  if (c == null) return {...d, metrics, chart: undefined} as Data;
  if (!fields(c, "type title unit points dimension previousLabel currentLabel changeLabel total")
    || (c.type !== undefined && c.type !== "rank" && c.type !== "trend") || !text(c.title) || !unit(c.unit)
    || ![c.dimension,c.previousLabel,c.currentLabel,c.changeLabel].every(v => v === undefined || text(v,80))
    || (c.total != null && !point(c.total)) || !Array.isArray(c.points)
    || !c.points.length || c.points.length > 100 || !c.points.every(point)) return null;
  const chart = normalize(c as Chart);
  // For a comparison, a missing previous cell carries no direction, even
  // when the model has also supplied a conflicting change on a metric.
  const compare = chart.total?.previous !== undefined || chart.points.some(p => p.previous !== undefined);
  const rows = chart.total ? [chart.total, ...chart.points] : chart.points;
  const visible = metrics.map((m: Metric) => {
    const point = compare && rows.find(p => p.label === m.label);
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
  if (points.length < 2 || points.length > 100 || (isTime && !datedPoints(points))) return null;
  const chart = normalize({type:isTime ? "trend" : "rank", dimension, unit:left[2], points, total,
    title: (right ?? left)[1] + (isTime ? "趋势" : " · " + dimension + "排名"),
    previousLabel: right ? left[1] : undefined, currentLabel: (right ?? left)[1], changeLabel});
  return {chart, metrics:cards(chart)};
}
