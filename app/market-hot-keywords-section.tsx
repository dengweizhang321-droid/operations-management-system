"use client";

import { useEffect, useMemo, useState } from "react";
import { decodeHotKeywords, HOT_KEYWORDS_PATH, JD_BATCH3_EMPTY_NOTE, type HotKeywordsResponse } from "@/lib/netshop/jd-batch3-contract";

/** 与 config/jd-market-ranking-daily.json 的 categories 一一对应（每日任务采集的 7 个类目）。 */
const HOT_KEYWORD_CATEGORIES = [
  { key: "commercial-water-purifier", systemCategory: "商用净水设备", label: "商用净水设备" },
  { key: "commercial-water-boiler-milk-foamer", systemCategory: "商用开水器蒸气奶泡机", label: "商用开水器/蒸气奶泡机" },
  { key: "commercial-cooking-machine", systemCategory: "商用炒菜机", label: "商用炒菜机" },
  { key: "commercial-meat-cutter", systemCategory: "商用绞肉机切肉机切片机", label: "商用绞肉机/切肉机/切片机" },
  { key: "commercial-vegetable-cutter", systemCategory: "商用切菜机", label: "商用切菜机" },
  { key: "commercial-dishwasher", systemCategory: "商用洗碗机", label: "商用洗碗机" },
  { key: "commercial-grinder-pulverizer", systemCategory: "商用磨粉机粉碎机", label: "商用磨粉机/粉碎机" },
] as const;

const fmtInt = (v: number | null) => v === null ? "—" : v.toLocaleString("zh-CN");
const fmtPct = (v: number | null) => v === null ? "—" : `${(v * 100).toFixed(1)}%`;
const fmtPrice = (cents: number | null) => cents === null ? "—" : `¥${(cents / 100).toFixed(2)}`;

/** 行业汇报里跟随当前类目筛选的热搜词 / 飙升词；类目筛选多选或未匹配时用本节自己的类目下拉。 */
export default function MarketHotKeywordsSection({ categories }: { categories: readonly string[] }) {
  const followed = useMemo(() => HOT_KEYWORD_CATEGORIES.find(item => categories.includes(item.systemCategory) || categories.includes(item.label))?.key ?? HOT_KEYWORD_CATEGORIES[0].key, [categories]);
  const [categoryKey, setCategoryKey] = useState<string>(followed);
  const [list, setList] = useState<"hot" | "soar">("hot");
  const [state, setState] = useState<{ key: string; data: HotKeywordsResponse | null; error: string }>({ key: "", data: null, error: "" });
  useEffect(() => setCategoryKey(followed), [followed]);
  const key = `${categoryKey}|${list}`;
  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const response = await fetch(`${HOT_KEYWORDS_PATH}?${new URLSearchParams({ category: categoryKey, list })}`, { cache: "no-store", signal: controller.signal });
        const body = await response.json().catch(() => null) as { error?: string } | null;
        if (!response.ok) throw new Error(body?.error || `热门关键词读取失败（${response.status}）`);
        const data = decodeHotKeywords(body);
        if (!controller.signal.aborted) setState({ key, data, error: "" });
      } catch (reason) {
        if (!controller.signal.aborted) setState({ key, data: null, error: reason instanceof Error ? reason.message : "热门关键词读取失败" });
      }
    })();
    return () => controller.abort();
  }, [key, categoryKey, list]);
  const current = state.key === key ? state : null;
  const data = current?.data ?? null;
  return <section className="panel market-section market-hot-keywords" aria-busy={!current}>
    <div className="section-header"><div><h2>类目热搜词与飙升词</h2><p>来源京东商智·热门关键词；搜索人气、点击率均为区间指数，不是真实人数；每天随商品任务采一次。</p></div>
      <div className="market-hot-tools">
        <label>类目 <select aria-label="热门关键词类目" value={categoryKey} onChange={event => setCategoryKey(event.target.value)}>{HOT_KEYWORD_CATEGORIES.map(item => <option key={item.key} value={item.key}>{item.label}</option>)}</select></label>
        <div className="market-hot-tabs" role="group" aria-label="榜单">{([["hot", "热搜榜"], ["soar", "飙升榜"]] as const).map(([value, label]) => <button type="button" className="secondary-button" key={value} aria-pressed={list === value} onClick={() => setList(value)}>{label}</button>)}</div>
      </div></div>
    {current?.error && <div className="market-feedback error" role="alert">{current.error}</div>}
    {!current && <div className="table-state" role="status">正在读取热门关键词…</div>}
    {data && <>
      <p className="market-hot-note">{data.latestDate ? `数据日期 ${data.latestDate} · ${data.category.label} · ${data.listLabel}前 ${data.returned} 个${data.truncated ? `（共 ${data.total} 个）` : ""}。“商智有成交”：近 ${data.ownWindowDays} 天四家店进店搜索词里该词有成交；“京准通在投”：近 ${data.ownWindowDays} 天有花费的推广词。` : ""}</p>
      <div className="data-table-wrap"><table className="data-table" data-column-filter-scope="none"><thead><tr><th className="market-hot-num">排名</th><th>搜索词</th><th>搜索人气（区间）</th><th>点击率（区间）</th><th className="market-hot-num">成交转化率</th><th className="market-hot-num">快车参考价</th>{list === "soar" && <th className="market-hot-num">飙升值</th>}<th>我方情况</th></tr></thead>
        <tbody>{data.items.map(item => {
          const gap = !item.shopSearchDeal && !item.promotionActive;
          return <tr key={`${item.rank}:${item.keyword}`} className={gap ? "market-hot-gap" : undefined}><td className="market-hot-num">{item.rank ?? "—"}</td><td>{item.keyword}</td><td>{item.searchRange || fmtInt(item.searchIndex)}</td><td>{item.clickRateRange || fmtPct(item.clickRate)}</td><td className="market-hot-num">{fmtPct(item.conversionRate)}</td><td className="market-hot-num">{fmtPrice(item.bidPriceCents)}</td>{list === "soar" && <td className="market-hot-num">{fmtInt(item.soarValue)}</td>}
            <td><div className="market-hot-tags">{item.shopSearchDeal && <span className="market-hot-tag">商智有成交</span>}{item.promotionActive && <span className="market-hot-tag">京准通在投</span>}{gap && <span className="market-hot-tag warn">未覆盖·机会词</span>}</div></td></tr>;
        })}
          {!data.items.length && <tr><td colSpan={list === "soar" ? 8 : 7}><div className="table-state">{JD_BATCH3_EMPTY_NOTE}</div></td></tr>}</tbody></table></div>
    </>}
  </section>;
}
