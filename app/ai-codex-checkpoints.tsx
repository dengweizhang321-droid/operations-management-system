"use client";

import { useState } from "react";
import type { PiEvent } from "./ai-pi-agent-view";

export function providerFailure(code: string | undefined, diagnostics: unknown) {
  if (code !== "provider_error") return;
  const d = diagnostics as Record<string, unknown> | null;
  if (d?.stage !== "provider_http" || typeof d.httpStatus !== "number" ||
      !Number.isInteger(d.httpStatus) || d.httpStatus < 400 || d.httpStatus > 599) {
    return "模型服务请求失败，本轮已暂停。";
  }
  return "模型接入服务返回 HTTP " + d.httpStatus + "，本轮已中断。";
}

type Snapshot = {
  start: string; end: string; asOf: string; category: string; partial: boolean;
  netSalesCents: number; netQuantity: number; grossMarginRate: number | null; refundRate: number | null;
};

const headers = ["品类", "统计区间", "记录截至", "净销售额（元）", "净销量（件）", "大毛利率", "退款金额率"];
const percent = (v: number | null) => v != null && Number.isFinite(v)
  ? v.toLocaleString("zh-CN", { style:"percent", maximumFractionDigits:2 }) : "不可算";

function salesRows(events: PiEvent[]) {
  const rows = new Map<string,string[]>();
  for (const event of events) {
    if (event.type !== "tool_end" || event.data.status !== "completed" ||
        event.data.tool !== "get_sales_category_analysis") continue;
    const v = event.data.categorySnapshot as Snapshot | undefined;
    if (!v || typeof v.category !== "string" || !Number.isSafeInteger(v.netSalesCents) ||
      !Number.isSafeInteger(v.netQuantity) || ![v.start,v.end,v.asOf].every(day => /^\d{4}-\d\d-\d\d$/.test(day))) continue;
    const key = JSON.stringify([v.category,v.start,v.end]);
    rows.delete(key);
    rows.set(key, [v.category, v.start+" 至 "+v.end, v.asOf+(v.partial ? "（未覆盖期末）" : ""),
      (v.netSalesCents/100).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2}),
      v.netQuantity.toLocaleString("zh-CN"), percent(v.grossMarginRate), percent(v.refundRate)]);
  }
  return [...rows.values()].slice(-6);
}

export function CodexCheckpoints({events, interrupted, onContinue}: {
  events: PiEvent[]; interrupted: boolean; onContinue?: (draft: string) => void;
}) {
  const [copied,setCopied] = useState("");
  const rows = salesRows(events);
  if (!rows.length) return null;
  const note = "来源为 ERP 品类分析，仅含原会话授权范围内已记录的销售，按上海业务日期统计。净销售额已扣退款，未覆盖日期不按零计算。";
  const summary = [note,headers.join("　"),...rows.map(row => row.join("　"))].join("\n");
  const draft = "请基于以下历史阶段汇总继续只读分析，先核对权限、日期和口径，不重复原操作，不生成文件。若范围一致，请对比可比期间，说明尚待核实的渠道、店铺和日趋势。\n"+summary;
  async function copy() {
    try { await navigator.clipboard.writeText(summary); setCopied("已复制汇总"); }
    catch { setCopied("复制失败，请选中表格复制"); }
  }
  return <section className="cx-checkpoint" aria-label="阶段汇总">
    <strong>{interrupted ? "分析中断，已保留阶段汇总" : "已取得品类汇总，分析仍在进行"}</strong>
    <div className="cx-checkpoint-grid">
      <table data-column-filter-scope="none">
        <thead><tr>{headers.map(h => <th key={h} scope="col">{h}</th>)}</tr></thead>
        <tbody>{rows.map((row,i) => <tr key={i}>{row.map((cell,j) => <td key={j}>{cell}</td>)}</tr>)}</tbody>
      </table>
    </div>
    <small>{note} 显示最近取得的最多 6 组数据，尚无最终结论。</small>
    <div><button type="button" className="ai-workbench-text" onClick={() => void copy()}>{copied || "复制汇总"}</button></div>
    {interrupted && onContinue && <details>
      <summary>核实后继续分析</summary>
      <p>请确认原操作已停止，且没有待核实的业务操作。将新建同范围 Codex 对话，仅填入以下草稿，需手动发送。</p>
      <div className="cx-checkpoint-draft">{draft}</div>
      <button type="button" className="ai-vision-switch-btn" onClick={() => onContinue(draft)}>已核实，新建续查草稿</button>
    </details>}
  </section>;
}
