"use client";

import { useEffect, useState } from "react";
import { decodeSkuKeywordRanks, KEYWORD_RANKS_PATH, type SkuKeywordRanksResponse } from "@/lib/netshop/jd-batch3-contract";
import { ProductsPanel } from "./ProductsPrimitives";

const fmtInt = (value: number | null) => value === null ? "—" : value.toLocaleString("zh-CN");
const fmtMoney = (cents: number) => `¥${(cents / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
function change(value: number | null) {
  if (value === null) return <span className="np-caption">—</span>;
  if (value === 0) return <span className="np-caption">持平</span>;
  return <span className={value > 0 ? "np-comparison np-up" : "np-comparison np-down"}>{value > 0 ? `▲ ${value}` : `▼ ${Math.abs(value)}`}</span>;
}

/** 单品详情的「关键词搜索排名」：只读商智排名定位；京东 SKU 且有数据时才显示。 */
export function KeywordRanksPanel({ shopName, skuId, endDate }: { shopName: string; skuId: string; endDate: string }) {
  const [state, setState] = useState<{ key: string; data: NonNullable<SkuKeywordRanksResponse["ranks"]> | null }>({ key: "", data: null });
  const key = `${shopName}\u001f${skuId}\u001f${endDate}`;
  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ shop: shopName, skuId, endDate });
    void (async () => {
      try {
        const response = await fetch(`${KEYWORD_RANKS_PATH}?${query}`, { cache: "no-store", signal: controller.signal });
        if (!response.ok) throw new Error(`读取失败（${response.status}）`);
        const body = decodeSkuKeywordRanks(await response.json());
        if (!controller.signal.aborted) setState({ key, data: body.ranks });
      } catch {
        // The section is optional: an unreadable or empty answer simply hides it.
        if (!controller.signal.aborted) setState({ key, data: null });
      }
    })();
    return () => controller.abort();
  }, [key, shopName, skuId, endDate]);
  const ranks = state.key === key ? state.data : null;
  if (!ranks || !ranks.items.length) return null;
  return <ProductsPanel title="关键词搜索排名" note={`来源：京东商智·排名定位；最新 ${ranks.latestDate}，商品排名为商智口径（该词下的曝光排名），共 ${ranks.total} 个词${ranks.truncated ? `，展示前 ${ranks.returned} 个` : ""}`}>
    <div className="np-table-wrap"><table className="np-table"><thead><tr><th>关键词</th><th className="np-number">商品排名</th><th className="np-number">较昨天</th><th className="np-number">较 7 天前</th><th className="np-number">曝光量</th><th className="np-number">点击量</th><th className="np-number">近 7 天成交</th></tr></thead>
      <tbody>{ranks.items.map(row => <tr key={row.keyword}><td>{row.keyword}</td><td className="np-number">{fmtInt(row.rank)}</td><td className="np-number">{change(row.changeVsYesterday)}</td><td className="np-number">{change(row.changeVs7Days)}</td><td className="np-number">{fmtInt(row.impressions)}</td><td className="np-number">{fmtInt(row.clicks)}</td><td className="np-number">{fmtMoney(row.amountCents7d)} / {fmtInt(row.quantity7d)} 件</td></tr>)}</tbody></table></div>
  </ProductsPanel>;
}
