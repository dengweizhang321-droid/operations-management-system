"use client";

import { useEffect, useMemo, useState } from "react";
import { requestJson } from "@/lib/http/api-client";
import { readViewSnapshot, writeViewSnapshot } from "@/lib/http/view-cache";
import type { ShopKeywordRankGroup, ShopKeywordRanks } from "@/lib/netshop/jd-batch3-contract";
import type { NetshopColumnProps } from "../shared/module-slots";
import { NetshopSlideDrawer, NetshopSparkline } from "../shared/redesign-primitives";
import { ProductPicture } from "./ProductsPrimitives";
import { KeywordRanksPanel } from "./KeywordRanksPanel";
import { DashboardGridSkeleton } from "../../ui/skeleton";

const fmtInt = (v: number | null) => (v === null ? "—" : v.toLocaleString("zh-CN"));
const fmtCny = (cents: number) =>
  `¥${(cents / 100).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

function RankChangePill({ change }: { change: number | null }) {
  if (change === null) return <span className="nr-delta" data-dir="flat">—</span>;
  if (change === 0) return <span className="nr-delta" data-dir="flat">持平</span>;
  return (
    <span className="nr-delta" data-dir={change > 0 ? "up" : "down"}>
      {change > 0 ? `▲ ${change}` : `▼ ${Math.abs(change)}`}
    </span>
  );
}

type ShopKeywordRanksDirectoryPayload = {
  shops: string[];
  selectedShop: string | null;
  ranks: ShopKeywordRanks | null;
};

/** Pure-platform 排名定位 sub-tab (reads lightweight /api/netshop/keyword-ranks?mode=shop + single-SKU /api/netshop/keyword-ranks). */
export function ProductsRankingTab({
  props,
  jdShops,
}: {
  props: NetshopColumnProps;
  jdShops: string[];
}) {
  const preloadedJdShops = useMemo(
    () => [
      ...new Set([
        ...jdShops,
        ...(props.authorizedShops ?? []).filter((k) => k.startsWith("京东\u001f")),
      ]),
    ],
    [jdShops, props.authorizedShops],
  );
  const selectedFromContext = props.context.outlets.find((k) => k.startsWith("京东\u001f")) ?? null;
  const [pickedShop, setPickedShop] = useState<string>("");
  const [queryText, setQueryText] = useState("");
  const [onlyMovers, setOnlyMovers] = useState<"all" | "dropped" | "improved">("all");
  const [drawerItem, setDrawerItem] = useState<ShopKeywordRankGroup | null>(null);

  const requestedShopKey = pickedShop || selectedFromContext || preloadedJdShops[0] || "";
  const requestedShopName = requestedShopKey ? requestedShopKey.split("\u001f")[1] ?? "" : "";
  const principal = JSON.stringify([
    props.currentUser?.email ?? "edge-local",
    props.currentUser?.role ?? "edge-local",
    props.currentUser?.scopeRestricted ?? false,
  ]);
  const cacheScope = `${requestedShopName}|${props.endDate}`;
  const readKey = `${principal}|${cacheScope}`;

  const [state, setState] = useState<{
    key: string;
    loading: boolean;
    error: string;
    shops: string[];
    selectedShop: string | null;
    ranks: ShopKeywordRanks | null;
  }>(() => {
    const cached = readViewSnapshot<ShopKeywordRanksDirectoryPayload>(principal, "netshop-shop-ranks", cacheScope);
    return cached
      ? {
          key: readKey,
          loading: false,
          error: "",
          shops: cached.value.shops,
          selectedShop: cached.value.selectedShop,
          ranks: cached.value.ranks,
        }
      : { key: "", loading: true, error: "", shops: [], selectedShop: null, ranks: null };
  });

  useEffect(() => {
    const controller = new AbortController();
    const cached = readViewSnapshot<ShopKeywordRanksDirectoryPayload>(principal, "netshop-shop-ranks", cacheScope);
    if (cached) {
      setState({
        key: readKey,
        loading: false,
        error: "",
        shops: cached.value.shops,
        selectedShop: cached.value.selectedShop,
        ranks: cached.value.ranks,
      });
    } else {
      setState((prev) => ({
        key: readKey,
        loading: prev.ranks === null,
        error: "",
        shops: prev.shops,
        selectedShop: prev.selectedShop,
        ranks: prev.ranks,
      }));
    }
    const params = new URLSearchParams({ mode: "shop", endDate: props.endDate });
    if (requestedShopName) params.set("shop", requestedShopName);
    void requestJson<ShopKeywordRanksDirectoryPayload>(`/api/netshop/keyword-ranks?${params.toString()}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (controller.signal.aborted) return;
        const payload: ShopKeywordRanksDirectoryPayload = {
          shops: Array.isArray(res?.shops) ? res.shops : [],
          selectedShop: typeof res?.selectedShop === "string" ? res.selectedShop : null,
          ranks: res?.ranks ?? null,
        };
        writeViewSnapshot(principal, "netshop-shop-ranks", cacheScope, payload);
        setState({
          key: readKey,
          loading: false,
          error: "",
          shops: payload.shops,
          selectedShop: payload.selectedShop,
          ranks: payload.ranks,
        });
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setState({
          key: readKey,
          loading: false,
          error: err instanceof Error ? err.message : "排名定位读取失败",
          shops: [],
          selectedShop: null,
          ranks: null,
        });
      });
    return () => controller.abort();
  }, [cacheScope, principal, props.endDate, readKey, requestedShopName]);

  const effectiveJdShops = useMemo(
    () => [...new Set([...preloadedJdShops, ...(state.key === readKey ? state.shops : [])])],
    [preloadedJdShops, readKey, state.key, state.shops],
  );
  const activeShopKey =
    (pickedShop && effectiveJdShops.includes(pickedShop) ? pickedShop : null) ??
    (state.key === readKey ? state.selectedShop : null) ??
    selectedFromContext ??
    effectiveJdShops[0] ??
    "";
  const activeShopName = activeShopKey ? activeShopKey.split("\u001f")[1] ?? "" : "";
  const directoryLoading = effectiveJdShops.length === 0 && (state.key !== readKey || state.loading);
  const ranks = state.key === readKey ? state.ranks : readViewSnapshot<ShopKeywordRanksDirectoryPayload>(principal, "netshop-shop-ranks", cacheScope)?.value.ranks ?? null;
  const loading = state.key === readKey ? state.loading : ranks === null;
  const error = state.key === readKey ? state.error : "";

  const filteredItems = useMemo(() => {
    const list = ranks?.items ?? [];
    const q = queryText.trim().toLowerCase();
    return list.filter((item) => {
      if (onlyMovers === "dropped" && !(item.changeVsYesterday !== null && item.changeVsYesterday <= -10)) return false;
      if (onlyMovers === "improved" && !(item.changeVsYesterday !== null && item.changeVsYesterday > 0)) return false;
      if (q && !item.keyword.toLowerCase().includes(q) && !item.productName.toLowerCase().includes(q) && !item.skuId.toLowerCase().includes(q)) {
        return false;
      }
      return true;
    });
  }, [ranks, queryText, onlyMovers]);

  if (directoryLoading) {
    return (
      <DashboardGridSkeleton
        title="正在读取京东授权店铺目录"
        note="同步当前权限内的京东店铺以加载商智排名定位…"
        kpiCount={4}
        tableRows={5}
        showChart={false}
      />
    );
  }

  if (!activeShopKey) {
    return (
      <div className="nr-card">
        <div className="nr-empty-box">
          <strong>当前范围暂无京东店铺</strong>
          <p style={{ marginTop: 4 }}>「排名定位」来自京东商智排名定位报表，请在上方选择京东平台或具体京东店铺后查看。</p>
        </div>
      </div>
    );
  }

  return (
    <div className="nr-root">
      {effectiveJdShops.length > 1 && (
        <section className="nr-context-bar" aria-label="排名定位店铺选择">
          <span className="nr-control-label">京东店铺</span>
          <div className="nr-chip-wrap">
            {effectiveJdShops.map((key) => {
              const name = key.split("\u001f")[1] ?? key;
              return (
                <button
                  key={key}
                  type="button"
                  className={`nr-chip${key === activeShopKey ? " active" : ""}`}
                  onClick={() => setPickedShop(key)}
                >
                  {name}
                </button>
              );
            })}
          </div>
        </section>
      )}

      {error ? (
        <div className="nr-alert-banner" role="alert">
          <span>排名定位读取失败：{error}</span>
        </div>
      ) : loading ? (
        <DashboardGridSkeleton title="正在读取商智排名定位" note={`同步 ${activeShopName} 近 7 天主推款关键词曝光排名…`} kpiCount={4} tableRows={5} showChart={false} />
      ) : !ranks ? (
        <div className="nr-card">
          <div className="nr-empty-box">
            <strong>{activeShopName} 暂无商智排名定位记录</strong>
            <p style={{ marginTop: 4 }}>京东商智排名定位数据每天随商品任务采集一次，导入后自动展示近 7 天主推款核心词排名走势。</p>
          </div>
        </div>
      ) : (
        <>
          <section className="nr-kpi-grid" style={{ gridTemplateColumns: "repeat(4, minmax(0, 1fr))" }}>
            <article className="nr-kpi-card active">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">监控词×品组合</span>
                <span className="nr-kpi-tag">前 {ranks.summary.skuCount} 主推款</span>
              </div>
              <strong className="nr-kpi-value">{fmtInt(ranks.summary.groupCount)}</strong>
              <div className="nr-kpi-foot"><span>数据截至 {ranks.latestDate}</span></div>
            </article>
            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">进入前 {ranks.summary.topRankThreshold} 名</span>
                <span className="nr-kpi-tag">商智曝光排名</span>
              </div>
              <strong className="nr-kpi-value">{fmtInt(ranks.summary.inTopLatest)}</strong>
              <div className="nr-kpi-foot"><span>昨日同口径 {fmtInt(ranks.summary.inTopPrevious)} 组</span></div>
            </article>
            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">较昨日上升</span>
                <span className="nr-kpi-tag">正向攀升</span>
              </div>
              <strong className="nr-kpi-value" style={{ color: "var(--nr-up)" }}>{fmtInt(ranks.summary.improvedCount)}</strong>
              <div className="nr-kpi-foot"><span>排名数值变小即上升</span></div>
            </article>
            <article className="nr-kpi-card">
              <div className="nr-kpi-head">
                <span className="nr-kpi-label">较昨日下降 ≥10 位</span>
                <span className="nr-kpi-tag">重点预警</span>
              </div>
              <strong className="nr-kpi-value" style={{ color: "var(--nr-down)" }}>{fmtInt(ranks.summary.droppedCount)}</strong>
              <div className="nr-kpi-foot"><span>建议点击行核查全部词排名</span></div>
            </article>
          </section>

          <section className="nr-card">
            <header className="nr-card-head">
              <div>
                <h2>主推款关键词曝光排名 · {activeShopName}</h2>
                <p className="nr-card-sub">
                  来源：京东商智·排名定位（曝光排名口径，非前台自然页位）· 点击任意行展开该 SKU 完整关键词清单
                </p>
              </div>
              <div className="nr-card-actions">
                <input
                  type="search"
                  className="nr-search-input"
                  aria-label="筛选排名关键词或商品"
                  placeholder="搜索关键词 / 商品 / SKU..."
                  value={queryText}
                  onChange={(e) => setQueryText(e.target.value)}
                />
                <div className="nr-seg" role="group" aria-label="排名异动筛选">
                  <button type="button" aria-pressed={onlyMovers === "all"} onClick={() => setOnlyMovers("all")}>全部</button>
                  <button type="button" aria-pressed={onlyMovers === "dropped"} onClick={() => setOnlyMovers("dropped")}>下降 ≥10</button>
                  <button type="button" aria-pressed={onlyMovers === "improved"} onClick={() => setOnlyMovers("improved")}>上升</button>
                </div>
              </div>
            </header>

            <div className="nr-table-wrap">
              <table className="nr-table">
                <thead>
                  <tr>
                    <th className="left">商品 / SKU</th>
                    <th className="left">关键词</th>
                    <th>最新排名</th>
                    <th>较昨日</th>
                    <th>近 7 天走势</th>
                    <th>近 7 天词成交</th>
                    <th>近 7 天曝光</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredItems.map((item) => (
                    <tr
                      key={`${item.skuId}:${item.keyword}`}
                      className="clickable"
                      onClick={() => setDrawerItem(item)}
                    >
                      <td className="left">
                        <div className="nr-product-cell">
                          <ProductPicture
                            title={item.productName || item.skuId}
                            url={item.imageUrl || null}
                            imageStatus={item.imageUrl ? "available" : "missing"}
                          />
                          <div className="nr-product-meta">
                            <strong className="nr-product-title" title={item.productName || item.skuId}>
                              {item.productName || item.skuId}
                            </strong>
                            <small>SKU {item.skuId}</small>
                          </div>
                        </div>
                      </td>
                      <td className="left"><strong>{item.keyword}</strong></td>
                      <td><strong>{item.latestRank ?? "—"}</strong></td>
                      <td><RankChangePill change={item.changeVsYesterday} /></td>
                      <td>
                        <NetshopSparkline
                          values={item.series.map((v) => (v === null ? null : -v))}
                          color="#396149"
                          width={76}
                          height={22}
                          label={`${item.keyword}近7天排名`}
                        />
                      </td>
                      <td>{fmtCny(item.amountCents7d)}</td>
                      <td>{fmtInt(item.impressions7d)}</td>
                    </tr>
                  ))}
                  {filteredItems.length === 0 && (
                    <tr>
                      <td colSpan={7}><div className="nr-empty-box">没有符合条件的关键词排名记录。</div></td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <NetshopSlideDrawer
            open={drawerItem !== null}
            title={drawerItem ? drawerItem.productName || drawerItem.skuId : ""}
            subtitle={drawerItem ? `${activeShopName} · SKU ${drawerItem.skuId} · 截至 ${ranks.latestDate}` : undefined}
            onClose={() => setDrawerItem(null)}
          >
            {drawerItem && (
              <KeywordRanksPanel shopName={activeShopName} skuId={drawerItem.skuId} endDate={props.endDate} />
            )}
          </NetshopSlideDrawer>
        </>
      )}
    </div>
  );
}
