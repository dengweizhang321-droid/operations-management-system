import assert from "node:assert/strict";
import test from "node:test";

import { prepareNormalizedNetshopImport } from "../lib/netshop/normalized-import";
import type { NetshopSource } from "../lib/netshop/database";
import {
  JD_CS_PROMOTED_HEADERS,
  JD_CS_RECEPTION_HEADERS,
  JD_CS_RECOMMENDED_HEADERS,
  percentCell,
  promotedOrderRow,
  receptionRow,
  recommendedOrderRow,
  shanghaiTimestamp,
  zeroStoreTotals,
} from "../tools/jd-cs-manager-export";
import { buildCsv, decimalCell, indexMedian, indexRangeText } from "../tools/jdsz-shop-insights-export";

async function prepare(source: NetshopSource, csv: string, range: [string, string] = ["2026-12-20", "2026-12-20"]) {
  const bytes = new TextEncoder().encode(csv);
  const result = await prepareNormalizedNetshopImport({
    bytes, fileName: `${source}_${range[0]}_${range[1]}.csv`, fileSizeBytes: bytes.length,
    source, platform: "京东", shopName: "志高商用设备旗舰店", expectedStartDate: range[0], expectedEndDate: range[1],
  });
  assert.equal(result.disposition, "prepared", JSON.stringify(result.errors));
  return result.rows!;
}

const near = (actual: unknown, expected: number) => {
  assert.equal(typeof actual, "number");
  assert.ok(Math.abs((actual as number) - expected) < 1e-9, `${String(actual)} != ${expected}`);
};

test("jd_cs_reception: 店铺合计与客服行、金额进分、百分数存成小数、NaN 比率留空", async () => {
  const day = "2026-12-20";
  const rows = await prepare("jd_cs_reception", buildCsv(JD_CS_RECEPTION_HEADERS, [
    receptionRow(day, "客服", "志高亿用-小何", {
      consultNum: 50, receiveNum: 50, beforeOrderCusNum: 4, orderCusNum: 1, orderNum: 1, orderWareNum: 1, orderSalePrice: 218.5,
      orderConversionRate: "25.0", responseAvgDuration: "7.62", responseAvgSpeed: "1.82", receiveNum30Rate: "98.57",
      mallPhaseNoMore180sResponseRate: "96.0", responseRate: "100.0", satisfiedRate: "NaN", evaluationNum: 0,
    }),
    receptionRow(day, "店铺合计", "店铺合计", { consultNum: 270, receiveNum: 269, leaveMsgNum: 4, dutyWaiterNum: "11", satisfiedRate: "100.0" },
      { sugPeoNum: 22, sugOrderPeoNum: 7, orderNum: 7, orderSalePrice: "710.00", sugRate: "31.82" }),
  ]));
  assert.equal(rows.length, 2);
  const [waiter, total] = rows;
  assert.equal(waiter.dataset, "cs_reception_daily");
  assert.equal(waiter.businessDate, day);
  assert.equal(waiter.productCode, "志高亿用-小何");
  assert.equal(waiter.warehouseType, "客服");
  assert.equal(total.productCode, "店铺合计");
  assert.equal(total.warehouseType, "店铺合计");
  assert.notEqual(waiter.sourceRowKey, total.sourceRowKey);
  assert.equal(waiter.metrics.consultCount, 50);
  assert.equal(waiter.metrics.promotedAmountCents, 21850);
  near(waiter.metrics.preSaleConversionRate, 0.25);
  near(waiter.metrics.response30sRate, 0.9857);
  near(waiter.metrics.response3minRate, 0.96);
  near(waiter.metrics.responseRate, 1);
  assert.equal(waiter.metrics.satisfiedRate, null); // "NaN" must not become 0
  assert.equal(waiter.metrics.responseAvgSeconds, 7.62);
  assert.equal(waiter.metrics.firstResponseAvgSeconds, 1.82);
  assert.equal(waiter.metrics.recommendOrders, null);
  assert.equal(total.metrics.recommendCustomers, 22);
  assert.equal(total.metrics.recommendOrderCustomers, 7);
  assert.equal(total.metrics.recommendAmountCents, 71000);
  near(total.metrics.recommendConversionRate, 0.3182);
  assert.equal(total.metrics.dutyWaiterCount, 11);
  assert.equal(total.metrics.leaveMessageCount, 4);
});

test("百分数文字被导入器解析为小数：16.9% 是 0.169，而裸 16.9 不会被换算", async () => {
  assert.equal(percentCell("16.9"), "16.9%");
  assert.equal(percentCell("NaN"), "");
  assert.equal(percentCell(""), "");
  assert.equal(percentCell(null), "");
  const header = "日期,行类型,客服账号,售前下单转化率,满意率";
  const rows = await prepare("jd_cs_reception", `\uFEFF${header}\n2026-12-20,店铺合计,店铺合计,16.9%,0.169\n2026-12-20,客服,甲,16.9,\n`);
  near(rows[0].metrics.preSaleConversionRate, 0.169);
  near(rows[0].metrics.satisfiedRate, 0.169);
  // The importer keeps a bare "16.9" as 16.9, which is why the collector always writes the "%".
  assert.equal(rows[1].metrics.preSaleConversionRate, 16.9);
});

test("jd_cs_promoted_orders / jd_cs_recommended_orders：行键、指标，CSV 与 raw 不含顾客字段", async () => {
  const day = "2026-12-20";
  const promotedItem = {
    strOrderId: "3718440010061276", strPid: "10128148518128", goodsName: "补邮费链接", num: 2, singlePrice: 30.5,
    service: "志高亿用-景星", groupName: "售后咨询组", consultationDate: "2026-12-20 19:46:30", orderDate: "2026-12-20 19:49:38",
    stateDesc: "已出库", customer: "SHOULD_NEVER_APPEAR",
  };
  const promotedCsv = buildCsv(JD_CS_PROMOTED_HEADERS, [promotedOrderRow(day, promotedItem)]);
  assert.ok(!promotedCsv.includes("SHOULD_NEVER_APPEAR"));
  assert.ok(!/顾客|customer/i.test(promotedCsv));
  const [promoted] = await prepare("jd_cs_promoted_orders", promotedCsv);
  assert.equal(promoted.dataset, "cs_promoted_order_daily");
  assert.equal(promoted.productCode, "3718440010061276");
  assert.equal(promoted.skuId, "10128148518128");
  assert.equal(promoted.warehouseType, "已出库");
  assert.equal(promoted.productName, "补邮费链接");
  assert.equal(promoted.metrics.quantity, 2);
  assert.equal(promoted.metrics.unitPriceCents, 3050);
  assert.equal(promoted.metrics.amountCents, 6100);
  assert.deepEqual(Object.keys(promoted.raw).filter((key) => /顾客|customer/i.test(key)), []);

  const recommendedItem = {
    orderId: 3718407006069994, sku: 10032142914989, skuName: "补邮费 100元", saleQtty: 1, skuAmount: 100, payAmount: 99.5,
    waiter: "志高亿用售后-嘉雯", groupName: "售后咨询组", msgTime: 1797733568000, ordTime: 1797733585000, payTime: 1797733594000,
    orderStatus: 2, customer: "SHOULD_NEVER_APPEAR",
  };
  const recommendedCsv = buildCsv(JD_CS_RECOMMENDED_HEADERS, [recommendedOrderRow(day, recommendedItem)]);
  assert.ok(!recommendedCsv.includes("SHOULD_NEVER_APPEAR"));
  const [recommended] = await prepare("jd_cs_recommended_orders", recommendedCsv);
  assert.equal(recommended.dataset, "cs_recommended_order_daily");
  assert.equal(recommended.productCode, "3718407006069994");
  assert.equal(recommended.skuId, "10032142914989");
  assert.equal(recommended.warehouseType, "2");
  assert.equal(recommended.metrics.amountCents, 10000);
  assert.equal(recommended.metrics.paidAmountCents, 9950);
  assert.match(String(recommended.raw["推荐时间"]), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
  assert.equal(shanghaiTimestamp(1797733568000), "2026-12-20 10:26:08");
  assert.deepEqual(Object.keys(recommended.raw).filter((key) => /顾客|customer/i.test(key)), []);
  // Same order + SKU but a different recommend time or waiter is a different row.
  const twice = await prepare("jd_cs_recommended_orders", buildCsv(JD_CS_RECOMMENDED_HEADERS, [
    recommendedOrderRow(day, recommendedItem),
    recommendedOrderRow(day, { ...recommendedItem, msgTime: 1797733999000 }),
    recommendedOrderRow(day, { ...recommendedItem, waiter: "另一位客服" }),
  ]));
  assert.equal(new Set(twice.map((row) => row.sourceRowKey)).size, 3);
});

test("jd_rank_locate：SKU×关键词行键，排名/曝光占比为小数，人气区间只留文字", async () => {
  const header = "日期,商品SKU,商品名称,商品主图,关键词,商品排名,曝光量,关键词总曝光,曝光占比,点击量,成交金额,成交件数,搜索人气指数,搜索人气区间,商智排名变化";
  const line = (sku: string, keyword: string) =>
    `2026-12-19,${sku},切肉片机,http://img10.360buyimg.com/n3/jfs/a.png,${keyword},13,110,2464,${decimalCell(0.044642857142857144)},10,288,1,${decimalCell(indexMedian({ median: 300 }))},"200~400",13`;
  const rows = await prepare("jd_rank_locate", `\uFEFF${header}\n${line("10205027335550", "切片机")}\n${line("10205027335550", "切肉机")}\n${line("10205027335551", "切片机")}\n`, ["2026-12-19", "2026-12-19"]);
  assert.equal(rows.length, 3);
  assert.equal(new Set(rows.map((row) => row.sourceRowKey)).size, 3);
  assert.equal(rows[0].dataset, "rank_locate_daily");
  assert.equal(rows[0].productCode, "切片机");
  assert.equal(rows[0].skuId, "10205027335550");
  assert.equal(rows[0].metrics.rank, 13);
  assert.equal(rows[0].metrics.impressions, 110);
  assert.equal(rows[0].metrics.keywordImpressions, 2464);
  near(rows[0].metrics.impressionShare, 0.044643);
  assert.equal(rows[0].metrics.transactionAmountCents, 28800);
  assert.equal(rows[0].metrics.transactionQuantity, 1);
  assert.equal(rows[0].metrics.keywordVisitorsIndex, 300);
  assert.ok(!("商智排名变化" in rows[0].metrics), "raw only");
  assert.equal(rows[0].raw["商智排名变化"], "13");
  assert.equal(rows[0].raw["搜索人气区间"], "200~400");
  // A duplicate SKU×keyword inside one file is rejected, never silently merged.
  const bytes = new TextEncoder().encode(`\uFEFF${header}\n${line("1", "词")}\n${line("1", "词")}\n`);
  const rejected = await prepareNormalizedNetshopImport({
    bytes, fileName: "jd_rank_locate_2026-12-19_2026-12-19.csv", fileSizeBytes: bytes.length, source: "jd_rank_locate",
    platform: "京东", shopName: "志高商用设备旗舰店", expectedStartDate: "2026-12-19", expectedEndDate: "2026-12-19",
  });
  assert.notEqual(rejected.disposition, "prepared");
});

test("jd_hot_keywords：类目×榜单×搜索词行键，点击率/转化率为小数，飙升值只在飙升榜", async () => {
  const header = "日期,类目键,类目名称,榜单,排名,搜索词,搜索人气指数,搜索人气区间,点击人气指数,点击率,点击率区间,成交金额指数,成交转化率,快车参考价,飙升值,词所属类目";
  const rows = await prepare("jd_hot_keywords", [
    `\uFEFF${header}`,
    `2026-12-20,commercial-dishwasher,商用洗碗机,热搜榜,1,洗碗机,3000,"2,000~4,000",30,${decimalCell(0.0375)},2.5%~5%,9000,0.0175,2.818,,洗碗机`,
    `2026-12-20,commercial-dishwasher,商用洗碗机,飙升榜,1,洗碗机,150,100~200,7.5,0.0375,2.5%~5%,0,0,,36.2036,柴火灶`,
    `2026-12-20,commercial-meat-cutter,商用绞肉机/切肉机/切片机,热搜榜,1,洗碗机,3000,"2,000~4,000",30,0.0375,2.5%~5%,0,0,,,洗碗机`,
  ].join("\n") + "\n");
  assert.equal(rows.length, 3);
  assert.equal(new Set(rows.map((row) => row.sourceRowKey)).size, 3);
  const [hot, soar] = rows;
  assert.equal(hot.dataset, "hot_keywords_daily");
  assert.equal(hot.productCode, "洗碗机");
  assert.equal(hot.spuId, "commercial-dishwasher");
  assert.equal(hot.warehouseType, "热搜榜");
  assert.equal(soar.warehouseType, "飙升榜");
  assert.equal(hot.metrics.searchVisitorsIndex, 3000);
  assert.equal(hot.metrics.clickVisitorsIndex, 30);
  near(hot.metrics.clickRate, 0.0375);
  near(hot.metrics.conversionRate, 0.0175);
  assert.equal(hot.metrics.gmvIndex, 9000);
  assert.equal(hot.metrics.bidPriceCents, 282);
  assert.equal(hot.metrics.soarValue, null);
  near(soar.metrics.soarValue, 36.2036);
  assert.equal(hot.raw["搜索人气区间"], "2,000~4,000");
});

test("商智区间单元格：转成可读区间文本，指数取中位数，比率保持小数", () => {
  const cell = { median: 3000, left: "2,000", right: "4,000", leftUnit: "", rightUnit: "" };
  assert.equal(indexRangeText(cell), "2,000~4,000");
  assert.equal(indexRangeText({ median: 0.0375, left: "2.5", right: "5", leftUnit: "%", rightUnit: "%" }), "2.5%~5%");
  assert.equal(indexRangeText(undefined), "");
  assert.equal(indexMedian(cell), 3000);
  assert.equal(indexMedian({ median: "0.0175" }), 0.0175);
  assert.equal(indexMedian(null), null);
  assert.equal(decimalCell(0.044642857142857144), "0.044643");
  assert.equal(decimalCell(null), "");
  assert.equal(decimalCell("abc"), "");
  assert.equal(Object.keys(zeroStoreTotals()).length > 0, true);
});
