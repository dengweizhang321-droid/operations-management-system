import test from "node:test";
import assert from "node:assert/strict";
import { decodeCsManager, decodeHotKeywords, decodeSkuKeywordRanks } from "../lib/netshop/jd-batch3-contract";
import { decodeStorePanorama } from "../app/netshop/panorama/contract";
import { getDefaultModuleView, getModuleSubNavItems, getModuleViews, isModuleViewKey } from "../app/shell/navigation-catalog";
import { panoramaFixture, panoramaFixtureQuery } from "./netshop-panorama-fixture";

test("客服分析 gains the 客服管家 sub-page while 会话与聊天记录 stays the default", () => {
  assert.equal(getDefaultModuleView("customer_service"), "conversations");
  assert.deepEqual([...getModuleViews("customer_service")], ["conversations", "manager"]);
  assert.ok(isModuleViewKey("customer_service", "manager"));
  assert.deepEqual(getModuleSubNavItems("customer_service").map(item => [item.view, item.label]), [["conversations", "会话与聊天记录"], ["manager", "客服管家"]]);
});

test("malformed third-batch bodies become read errors instead of crashes", () => {
  assert.throws(() => decodeCsManager({}), /客服管家响应格式不完整/);
  assert.throws(() => decodeHotKeywords({ items: [] }), /热门关键词响应格式不完整/);
  assert.throws(() => decodeSkuKeywordRanks({ ranks: { items: "x" } }), /关键词排名响应格式不完整/);
  assert.deepEqual(decodeSkuKeywordRanks({ ranks: null }), { ranks: null });
  assert.equal(decodeHotKeywords({ items: [], categories: [], category: { key: "k", label: "l" } }).items.length, 0);
});

test("store panorama carries optional keywordRanks without touching the six sources", () => {
  const ranks = {
    latestDate: "2026-12-20", previousDate: "2026-12-19", windowDates: ["2026-12-19", "2026-12-20"],
    summary: { groupCount: 1, skuCount: 1, topRankThreshold: 20, inTopLatest: 1, inTopPrevious: 0, improvedCount: 1, droppedCount: 0 },
    items: [{ skuId: "S1", productName: "商品", imageUrl: "", keyword: "词", latestRank: 5, previousRank: 8, changeVsYesterday: 3, series: [8, 5], amountCents7d: 100, impressions7d: 10, skuSalesCents7d: 900 }],
    total: 1, returned: 1, truncated: false,
  };
  const fixture = panoramaFixture();
  const base = { ...fixture, shopInsights: { tradeOverview: null, trafficSources: null, searchWords: null, b2bSummary: null, keywordRanks: ranks } };
  const query = panoramaFixtureQuery();
  const revision = fixture.context.sourceRevisions.find(item => item.kind === "owning_revision")!.revision;
  const decoded = decodeStorePanorama(base, query, revision);
  assert.equal(decoded.shopInsights?.keywordRanks?.items[0]?.changeVsYesterday, 3);
  assert.deepEqual(Object.keys(decoded.sources).sort(), ["finance", "productSeries", "products", "promotion", "sales", "workflow"]);
  const broken = { ...base, shopInsights: { ...base.shopInsights, keywordRanks: { ...ranks, items: [{ ...ranks.items[0], series: "x" }] } } };
  assert.throws(() => decodeStorePanorama(broken, query, revision));
  const without = decodeStorePanorama({ ...fixture, shopInsights: { tradeOverview: null, trafficSources: null, searchWords: null } }, query, revision);
  assert.equal(without.shopInsights?.keywordRanks, undefined);
});
