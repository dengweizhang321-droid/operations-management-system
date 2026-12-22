import assert from "node:assert/strict";
import { mkdtemp, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import { zipSync } from "fflate";
import * as XLSX from "xlsx";

import { prepareNormalizedNetshopImport } from "../lib/netshop/normalized-import";
import type { NetshopSource } from "../lib/netshop/database";
import {
  JD_CS_PROMOTED_HEADERS,
  JD_CS_RECEPTION_HEADERS,
  JD_CS_RECOMMENDED_HEADERS,
  percentCell,
  receptionRow,
  zeroStoreTotals,
} from "../tools/jd-cs-manager-export";
import { groupJdCsDays, parseJdCsPromotedExport, parseJdCsRecommendedExport, verifyJdCsOrders } from "../tools/jd-cs-orders-file";
import { exportJdCsOrders, withJdCsRawDir } from "../tools/jd-cs-orders-page";
import { failureCode } from "../tools/autoimport/failure-reason";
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

const range = { startDate: "2026-12-19", endDate: "2026-12-20" };
const selected = "2026-12-19 / 2026-12-20";
const PROMOTED_FILE_HEADER = "选择日期,选择客服组（个人）,选择订单状态,选择商品编号,选择顾客账号,选择订单编号,咨询时间,下单时间,商品编号,商品名称,客服,客户,所属订单编号,商品单价(?),购买数量,订单状态,是否专享".split(",");
const RECOMMENDED_FILE_HEADER = "选择日期,选择客服组（个人）,选择订单状态,选择商品编号,选择顾客账号,选择订单编号,推荐日期,下单时间,商品编码,商品名称,客服,技能组名称,客户,所属订单编号,商品单价,购买数量,订单状态,关联会话".split(",");
const HIDDEN = "SHOULD_NEVER_APPEAR";

function promotedLine(changes: { selected?: string; contact?: string; waiter?: string; order?: string; price?: number; quantity?: number } = {}) {
  const contact = changes.contact ?? "2026-12-20 19:46:30";
  return [changes.selected ?? selected, "全部", "全部", "", HIDDEN, "", contact, "2026-12-20 19:49:38", "900000000001",
    "测试商品,甲款", changes.waiter ?? "测试客服甲(推算)", HIDDEN, changes.order ?? "8000000000000001",
    changes.price ?? 30.5, changes.quantity ?? 2, "已出库", "否"];
}

function xlsxBytes(rows: unknown[][], header: string[] = PROMOTED_FILE_HEADER): Uint8Array {
  const workbook = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(workbook, XLSX.utils.aoa_to_sheet([header, ...rows]), "促成订单");
  return new Uint8Array(XLSX.write(workbook, { type: "array", bookType: "xlsx" }) as ArrayBuffer);
}

/** Node has no GBK encoder: build the reverse table of the two-byte area from the decoder. */
const gbkTable = (() => {
  const decoder = new TextDecoder("gb18030");
  const table = new Map<string, number[]>();
  for (let high = 0x81; high <= 0xfe; high += 1) {
    for (let low = 0x40; low <= 0xfe; low += 1) table.set(decoder.decode(new Uint8Array([high, low])), [high, low]);
  }
  return table;
})();
const gbk = (text: string) => Uint8Array.from([...text].flatMap((char) => char.charCodeAt(0) < 128 ? [char.charCodeAt(0)] : gbkTable.get(char)!));

function recommendedLine(changes: { selected?: string; recommended?: string; waiter?: string; status?: string; name?: string } = {}) {
  return [changes.selected ?? selected, "全部", "全部", "", HIDDEN, "", changes.recommended ?? "2026-12-19 10:26:08", "2026-12-19 10:26:25",
    "'900000000002", changes.name ?? "测试商品,乙款,含逗号", changes.waiter ?? "测试客服乙", "测试技能组", HIDDEN, "'8000000000000002",
    "100.00", "1", changes.status ?? "已支付", HIDDEN].join(",");
}

const zipBytes = (lines: string[], header: string[] = RECOMMENDED_FILE_HEADER) =>
  zipSync({ "data.csv": gbk([header.join(","), ...lines].join("\r\n") + "\r\n") });

/** Also asserts that the customer account and 关联会话 are in no message and no result. */
function failsWith(code: string, work: () => unknown) {
  assert.throws(work, (error: Error) => error.message === code && !error.message.includes(HIDDEN), code);
}

test("促成订单导出 → 导入行：去掉“推算”、金额=数量×单价、无客服组，顾客账号不出解析器", async () => {
  const file = parseJdCsPromotedExport(xlsxBytes([promotedLine(), promotedLine(), promotedLine({ waiter: "测试客服丙（推算）", contact: "2026-12-19 08:00:00" })]));
  assert.deepEqual([file.dataRowCount, file.ranges], [3, [range]]);
  assert.ok(!JSON.stringify(file).includes(HIDDEN));
  const rows = verifyJdCsOrders("promoted", file, range, 3);
  assert.equal(rows.length, 2, "repeated order+SKU+客服 is stored once");
  assert.deepEqual(rows[0], ["2026-12-20", "8000000000000001", "900000000001", "测试商品,甲款", "2", "30.5", "61",
    "测试客服甲", "", "2026-12-20 19:46:30", "2026-12-20 19:49:38", "已出库"]);
  assert.equal(rows[1]![7], "测试客服丙");
  const [promoted] = await prepare("jd_cs_promoted_orders", buildCsv(JD_CS_PROMOTED_HEADERS, rows), ["2026-12-19", "2026-12-20"]);
  assert.equal(promoted.dataset, "cs_promoted_order_daily");
  assert.equal(promoted.productCode, "8000000000000001");
  assert.equal(promoted.skuId, "900000000001");
  assert.equal(promoted.warehouseType, "已出库");
  assert.equal(promoted.metrics.quantity, 2);
  assert.equal(promoted.metrics.unitPriceCents, 3050);
  assert.equal(promoted.metrics.amountCents, 6100);
  assert.deepEqual(Object.keys(promoted.raw).filter((key) => /顾客|客户|customer|会话/i.test(key)), []);
});

test("推荐订单导出 → 导入行：GBK、去掉前导引号、名称含逗号、状态映射、实付留空", async () => {
  const file = parseJdCsRecommendedExport(zipBytes([
    recommendedLine(),
    recommendedLine({ recommended: "2026-12-20 09:00:00", status: "待支付" }),
    recommendedLine({ waiter: "另一位测试客服", status: "已取消" }),
  ]));
  assert.deepEqual([file.dataRowCount, file.ranges], [3, [range]]);
  assert.ok(!JSON.stringify(file).includes(HIDDEN));
  const rows = verifyJdCsOrders("recommended", file, range, null);
  assert.deepEqual(rows[0], ["2026-12-19", "8000000000000002", "900000000002", "测试商品,乙款,含逗号", "1", "100", "",
    "测试客服乙", "测试技能组", "2026-12-19 10:26:08", "2026-12-19 10:26:25", "", "2"]);
  assert.deepEqual(rows.map((row) => row[12]), ["2", "1", "已取消"]);
  const prepared = await prepare("jd_cs_recommended_orders", buildCsv(JD_CS_RECOMMENDED_HEADERS, rows), ["2026-12-19", "2026-12-20"]);
  assert.equal(new Set(prepared.map((row) => row.sourceRowKey)).size, 3);
  const [recommended] = prepared;
  assert.equal(recommended.dataset, "cs_recommended_order_daily");
  assert.equal(recommended.productCode, "8000000000000002");
  assert.equal(recommended.skuId, "900000000002");
  assert.equal(recommended.warehouseType, "2");
  assert.equal(recommended.metrics.amountCents, 10000);
  assert.equal(recommended.metrics.paidAmountCents, null);
  assert.equal(recommended.raw["推荐时间"], "2026-12-19 10:26:08");
});

test("订单导出文件：只有表头为 0 行，范围、表头、行数、坏行各报固定代码", () => {
  assert.deepEqual(verifyJdCsOrders("promoted", parseJdCsPromotedExport(xlsxBytes([])), range, 0), []);
  assert.deepEqual(verifyJdCsOrders("recommended", parseJdCsRecommendedExport(zipBytes([])), range, null), []);
  const promoted = (line: unknown[]) => parseJdCsPromotedExport(xlsxBytes([line]));
  failsWith("JD_CS_MANAGER_EXPORT_RANGE_MISMATCH", () => verifyJdCsOrders("promoted", promoted(promotedLine({ selected: "2026-12-01 / 2026-12-02" })), range, null));
  failsWith("JD_CS_MANAGER_EXPORT_RANGE_MISMATCH", () => verifyJdCsOrders("recommended",
    parseJdCsRecommendedExport(zipBytes([recommendedLine({ recommended: "2026-12-18 23:59:59" })])), range, null));
  failsWith("JD_CS_MANAGER_ORDER_COUNT_MISMATCH", () => verifyJdCsOrders("promoted", promoted(promotedLine()), range, 2));
  failsWith("JD_CS_MANAGER_RECOMMEND_COUNT_MISMATCH", () => verifyJdCsOrders("recommended", parseJdCsRecommendedExport(zipBytes([])), range, 1));
  failsWith("JD_CS_MANAGER_EXPORT_HEADER_CHANGED", () => parseJdCsPromotedExport(xlsxBytes([], PROMOTED_FILE_HEADER.slice(1))));
  failsWith("JD_CS_MANAGER_EXPORT_HEADER_CHANGED", () => parseJdCsRecommendedExport(zipBytes([], [...RECOMMENDED_FILE_HEADER, "新列"])));
  failsWith("JD_CS_MANAGER_EXPORT_FILE_INVALID", () => promoted(promotedLine({ order: "" })));
  failsWith("JD_CS_MANAGER_EXPORT_FILE_INVALID", () => parseJdCsRecommendedExport(zipBytes([`${selected},${HIDDEN}`])));
  failsWith("JD_CS_MANAGER_EXPORT_FILE_INVALID", () => parseJdCsPromotedExport(new TextEncoder().encode("<html>")));
  failsWith("JD_CS_MANAGER_EXPORT_FILE_INVALID", () => parseJdCsRecommendedExport(zipSync({ "a.csv": gbk("x"), "b.csv": gbk("y") })));
  assert.equal(failureCode("JD_PRODUCTS", "CS_MANAGER", new Error("JD_CS_MANAGER_EXPORT_RANGE_MISMATCH")), "JD_PRODUCTS_CS_MANAGER_EXPORT_RANGE_MISMATCH");
});

test("已完成日期按连续区间分段，每段最多 7 天，不含没要求的日期", () => {
  assert.deepEqual(groupJdCsDays([]), []);
  assert.deepEqual(groupJdCsDays(["2026-12-21", "2026-11-02", "2026-11-01"]), [
    { startDate: "2026-11-01", endDate: "2026-11-02" }, { startDate: "2026-12-21", endDate: "2026-12-21" },
  ]);
  const nine = ["2026-10-28", "2026-10-29", "2026-10-30", "2026-10-31", "2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"];
  assert.deepEqual(groupJdCsDays(nine), [
    { startDate: "2026-10-28", endDate: "2026-11-03" }, { startDate: "2026-11-04", endDate: "2026-11-05" },
  ]);
});

/** A minimal stand-in for the order page: one export button with the page's four states. */
function fakeOrdersPage(options: { leftover: boolean; taskDate?: string; file: Uint8Array }) {
  let button = options.leftover ? "下载" : "导出数据";
  const log: string[] = [];
  const inputs = ["", ""];
  const waiting: Array<{ match: (value: unknown) => boolean; resolve: (value: unknown) => void }> = [];
  const emit = (value: unknown) => {
    const index = waiting.findIndex((item) => item.match(value));
    if (index >= 0) waiting.splice(index, 1)[0]!.resolve(value);
  };
  const response = (url: string) => ({ url: () => url, status: () => 200, json: async () => ({ success: "1" }), request: () => ({ postData: () => null }) });
  const wait = (match: (value: unknown) => boolean) => new Promise((resolve) => waiting.push({ match, resolve }));
  const download = {
    saveAs: async (target: string) => { log.push("save"); await writeFile(target, options.file); },
    delete: async () => { log.push("discard"); },
  };
  const page = {
    on() {}, off() {},
    waitForTimeout: async () => {},
    getByText: () => ({ first: () => ({ isVisible: async () => false }) }),
    getByRole: (_role: string, { name }: { name: string }) => ({
      click: async () => {
        if (name !== "商品促成") emit(response(`https://kf.jd.com/offlineDownload/getTaskStatus?type=${name === "客服促成" ? "2" : "11"}`));
      },
    }),
    locator: (selector: string) => selector.includes("picker") ? {
      nth: (index: number) => ({ click: async () => {}, press: async () => {}, fill: async (value: string) => { inputs[index] = value; }, inputValue: async () => inputs[index] }),
    } : {
      first: () => ({
        innerText: async () => button,
        click: async () => {
          log.push("export");
          button = "下载";
          const parms = JSON.stringify({ startTime: options.taskDate ?? inputs[0], endTime: inputs[1] });
          emit(response(`https://kf.jd.com/offlineDownload/addTask?type=2&parms=${encodeURIComponent(parms)}`));
        },
        locator: () => ({ click: async () => { button = "导出数据"; emit(download); } }),
      }),
    },
    waitForResponse: (match: (value: unknown) => boolean) => wait((value) => value !== download && match(value)),
    waitForEvent: () => wait((value) => value === download),
  };
  return { page: page as never, log };
}

test("导出按钮流程：先丢弃遗留下载，任务日期不符即拒绝，失败后原始文件目录不留", async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), "jd-cs-raw-"));
  const rawDir = path.join(root, ".raw");
  const run = (fake: ReturnType<typeof fakeOrdersPage>) =>
    withJdCsRawDir(rawDir, () => exportJdCsOrders(fake.page, { ranges: [range], rawDir }));
  try {
    const wrong = fakeOrdersPage({ leftover: true, taskDate: "2026-12-01", file: new Uint8Array() });
    await assert.rejects(run(wrong), /^Error: JD_CS_MANAGER_EXPORT_RANGE_MISMATCH$/);
    assert.deepEqual(wrong.log, ["discard", "export"]);
    const broken = fakeOrdersPage({ leftover: false, file: new TextEncoder().encode(HIDDEN) });
    await assert.rejects(run(broken), /^Error: JD_CS_MANAGER_EXPORT_FILE_INVALID$/);
    assert.deepEqual(broken.log, ["export", "save", "discard"]);
    await assert.rejects(stat(rawDir), { code: "ENOENT" });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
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
