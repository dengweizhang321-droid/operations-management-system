import assert from "node:assert/strict";
import test from "node:test";

import {
  TMALL_DIRECT_PROMOTION_BIZ_CODES,
  TMALL_DIRECT_PROMOTION_FIELDS,
  assertTmallSignedDownloadUrl,
  buildTmallDirectPromotionRequestBody,
  directPromotionLegacyAuditBlocks,
  discoverTmallAlimamaIdentifiers,
  findTmallDirectPromotionTask,
  parseTmallAlimamaIdentifiers,
} from "../tools/tmall-direct-promotion-export";
import type { Page, Request } from "playwright-core";
import type { TmallStore } from "../lib/netshop/tmall-store-registry";
import { TMALL_PROMOTION_DOWNLOAD_LIST_URL } from "../tools/tmall-promotion-export";
import {
  TMALL_MTOP_API,
  TMALL_MTOP_EXPORT_PATH,
  TMALL_MTOP_LIST_PATH,
  assertTmallProductDownloadUrl,
  buildTmallMtopListBody,
  buildTmallMtopSign,
  extractTmallExportRecords,
  makeTmallDirectProductBatches,
  parseTmallExportSubmitResult,
  parseTmallMtopListRequest,
  resolveTmallDirectProductMasterSnapshotDate,
  selectNewTmallExportRecord,
} from "../tools/tmall-direct-product-master-export";
import {
  TMALL_YIJIU_DIRECT_PM_PROTOCOL,
  tmallDirectPmProtocolError,
  tmallDirectProductMasterRoute,
  tmallDirectPromotionRoute,
} from "../tools/tmall-yijiu-direct-pm-contract";

test("亿玖 P 直连请求固定为单日、四场景、商品+计划维度和现行归因口径", () => {
  const body = buildTmallDirectPromotionRequestBody({
    date: "2026-09-01",
    reportName: "商品报表_20260901_test",
    csrfId: "csrf-safe",
    loginPointId: "123456",
  });
  assert.equal(body.startTime, "2026-09-01");
  assert.equal(body.endTime, "2026-09-01");
  assert.equal(body.splitType, "day");
  assert.equal(body.fieldType, "all");
  assert.equal(body.unifyType, "last_click_by_effect_time");
  assert.equal(body.effectEqual, 15);
  assert.deepEqual(body.bizCodeIn, [...TMALL_DIRECT_PROMOTION_BIZ_CODES]);
  assert.deepEqual(body.queryDomains, ["promotion", "campaign"]);
  assert.deepEqual(body.queryFieldIn, [...TMALL_DIRECT_PROMOTION_FIELDS]);
  assert.equal("subPromotionTypes" in body, false);
  assert.throws(() => buildTmallDirectPromotionRequestBody({
    date: "2026-09-01..02",
    reportName: "bad",
    csrfId: "csrf",
    loginPointId: "point",
  }), /YYYY-MM-DD/);
});

test("P 只从 bpcommon 下载列表真实请求取得临时标识并按唯一 taskId 认领", () => {
  assert.deepEqual(parseTmallAlimamaIdentifiers(
    "https://bpcommon.alimama.com/commonapi/report/async/findPage.json?csrfId=csrf-1&loginPointId=point-2",
  ), { csrfId: "csrf-1", loginPointId: "point-2" });
  assert.equal(parseTmallAlimamaIdentifiers(
    "https://one.alimama.com/commonapi/report/async/findPage.json?csrfId=csrf-1&loginPointId=point-2",
  ), null);
  assert.equal(parseTmallAlimamaIdentifiers(
    "https://bpcommon.alimama.com/commonapi/report/async/findPage.json?csrfId=csrf-1",
  ), null);
  assert.deepEqual(findTmallDirectPromotionTask({
    data: { list: [{ id: 41, status: "RUNNING" }, { id: 42, status: "SUCCESS" }] },
  }, "42"), { id: 42, status: "SUCCESS" });
  assert.throws(() => findTmallDirectPromotionTask({
    data: { list: [{ id: 42 }, { id: "42" }] },
  }, "42"), /重复 taskId/);
});

test("P 在首次导航前监听会话标识，登录身份通过后直接使用首次请求", async () => {
  let requestListener: ((request: Request) => void) | undefined;
  let navigations = 0;
  let fallbackWaits = 0;
  let detached = false;
  const page = {
    url: () => "about:blank",
    on: (event: string, listener: (request: Request) => void) => {
      assert.equal(event, "request");
      requestListener = listener;
    },
    off: (event: string, listener: (request: Request) => void) => {
      assert.equal(event, "request");
      assert.equal(listener, requestListener);
      detached = true;
    },
    goto: async () => {
      navigations += 1;
      requestListener?.({
        url: () => "https://bpcommon.alimama.com/commonapi/report/async/findPage.json?csrfId=first-load&loginPointId=store-session",
      } as Request);
    },
    waitForRequest: async () => {
      fallbackWaits += 1;
      throw new Error("首次导航已捕获时不应再次等待");
    },
  } as unknown as Page;
  const store = { storeKey: "tmall-yijiu" } as TmallStore;

  const identifiers = await discoverTmallAlimamaIdentifiers(page, store, {
    waitForIdentity: async () => {},
    captureTimeoutMs: 1,
  });

  assert.deepEqual(identifiers, { csrfId: "first-load", loginPointId: "store-session" });
  assert.equal(navigations, 1);
  assert.equal(fallbackWaits, 0);
  assert.equal(detached, true);
});

test("连续两日 P 在同一 hash 下载页取得本日新请求，不能沿用上一日标识", async () => {
  let url = "about:blank";
  let listener: ((request: Request) => void) | undefined;
  let loads = 0;
  let reloads = 0;
  let identities = 0;
  const emit = () => {
    loads += 1;
    listener?.({ url: () => `https://bpcommon.alimama.com/commonapi/report/async/findPage.json?csrfId=day-${loads}&loginPointId=store-session` } as Request);
  };
  const page = {
    url: () => url,
    on: (_event: string, next: typeof listener) => { listener = next; },
    off: () => { listener = undefined; },
    goto: async (target: string) => {
      if (target === url) return; // Chromium can retain the same hash document.
      url = target;
      emit();
    },
    reload: async () => { reloads += 1; emit(); },
    waitForRequest: async () => { throw new Error("Fresh list request must be captured"); },
  } as unknown as Page;
  const store = { storeKey: "tmall-tuofeng" } as TmallStore;
  const options = { waitForIdentity: async () => { identities += 1; }, captureTimeoutMs: 1 };
  assert.equal((await discoverTmallAlimamaIdentifiers(page, store, options)).csrfId, "day-1");
  assert.equal((await discoverTmallAlimamaIdentifiers(page, store, options)).csrfId, "day-2");
  assert.equal(url, TMALL_PROMOTION_DOWNLOAD_LIST_URL);
  assert.equal(reloads, 1);
  assert.equal(identities, 2);
  assert.equal(listener, undefined);
});

test("首次下载页无列表请求时只重载一次，仍须通过身份守护且失败移除监听", async () => {
  let url = "about:blank";
  let listener: ((request: Request) => void) | undefined;
  let resolveRequest: ((request: Request) => void) | undefined;
  let reloads = 0;
  let identities = 0;
  const page = {
    url: () => url,
    on: (_event: string, next: typeof listener) => { listener = next; },
    off: () => { listener = undefined; },
    goto: async (target: string) => { url = target; },
    waitForRequest: () => new Promise<Request>((resolve) => { resolveRequest = resolve; }),
    reload: async () => {
      reloads += 1;
      assert.ok(resolveRequest, "Subscribe before reloading");
      const request = { url: () => "https://bpcommon.alimama.com/commonapi/report/async/findPage.json?csrfId=fresh&loginPointId=store-session" } as Request;
      listener?.(request);
      resolveRequest?.(request);
    },
  } as unknown as Page;
  await assert.rejects(discoverTmallAlimamaIdentifiers(page, { storeKey: "tmall-cuizhiwang" } as TmallStore, {
    waitForIdentity: async () => { if (++identities === 2) throw new Error("store_identity_mismatch"); },
    captureTimeoutMs: 1,
  }), /store_identity_mismatch/);
  assert.equal(reloads, 1);
  assert.equal(identities, 2);
  assert.equal(listener, undefined);
});

const listRequest = (csrfId: string) => ({
  url: () => `https://bpcommon.alimama.com/commonapi/report/async/findPage.json?csrfId=${csrfId}&loginPointId=${csrfId}-point`,
}) as Request;
const navigationRequest = (url: string, navigation = true) => ({ url: () => url, isNavigationRequest: () => navigation }) as unknown as Request;

/** Fake download-list page: `onEnter` and `onIdentity` emit requests per round. */
function identifierPage(onEnter: (round: number, emit: (request: Request) => void) => void,
  onIdentity: (round: number, emit: (request: Request) => void) => void = () => {}) {
  let url = "about:blank";
  let listener: ((request: Request) => void) | undefined;
  const waiters: Array<{ matches: (request: Request) => boolean; resolve: (request: Request) => void }> = [];
  const state = { rounds: 0, identities: 0, attached: () => listener !== undefined };
  const emit = (request: Request) => {
    listener?.(request);
    for (const waiter of waiters) if (waiter.matches(request)) waiter.resolve(request);
  };
  const enter = async () => { onEnter(++state.rounds, emit); };
  const page = {
    url: () => url,
    on: (_event: string, next: typeof listener) => { listener = next; },
    off: () => { listener = undefined; },
    goto: async (target: string) => { url = target; await enter(); },
    reload: enter,
    waitForRequest: (matches: (request: Request) => boolean) => new Promise<Request>(resolve => { waiters.push({ matches, resolve }); }),
  } as unknown as Page;
  const options = { waitForIdentity: async () => { onIdentity(++state.identities, emit); }, captureTimeoutMs: 1 };
  return { page, options, state };
}
const csrfStore = { storeKey: "tmall-yijiu" } as TmallStore;

test("登录前捕获的 csrfId 在重新登录后作废，改用登录后列表请求的新值", async () => {
  const f = identifierPage((_round, emit) => emit(listRequest("stale")), (_round, emit) => {
    emit(navigationRequest("https://login.taobao.com/jump?target=x"));
    emit(navigationRequest("https://pass.alimama.com/add?x=1"));
    emit(listRequest("fresh"));
  });
  assert.deepEqual(await discoverTmallAlimamaIdentifiers(f.page, csrfStore, f.options), { csrfId: "fresh", loginPointId: "fresh-point" });
  assert.equal(f.state.rounds, 1);
  assert.equal(f.state.attached(), false);
});

test("重新登录后尚无列表请求时重进下载页取新值，不沿用旧值", async () => {
  const f = identifierPage((round, emit) => emit(listRequest(round === 1 ? "stale" : "fresh")), (round, emit) => {
    if (round === 1) emit(navigationRequest("https://pass.alimama.com/add"));
  });
  assert.equal((await discoverTmallAlimamaIdentifiers(f.page, csrfStore, f.options)).csrfId, "fresh");
  assert.equal(f.state.rounds, 2);
});

test("重进后再次登录且没有新请求时在提交前停止", async () => {
  const f = identifierPage((_round, emit) => emit(listRequest("stale")), (_round, emit) => {
    emit(navigationRequest("https://pass.alimama.com/add"));
  });
  await assert.rejects(discoverTmallAlimamaIdentifiers(f.page, csrfStore, f.options), /未捕获到阿里妈妈下载列表的 csrfId/);
  assert.equal(f.state.attached(), false);
});

test("未重新登录时取最新列表请求，登录域名的普通资源请求不影响", async () => {
  const f = identifierPage((_round, emit) => { emit(listRequest("first")); emit(listRequest("second")); },
    (_round, emit) => emit(navigationRequest("https://login.taobao.com/status.js", false)));
  assert.equal((await discoverTmallAlimamaIdentifiers(f.page, csrfStore, f.options)).csrfId, "second");
  assert.equal(f.state.rounds, 1);
});

test("P/M 临时下载链接限制在 HTTPS 阿里云 OSS，且旧业务动作清单阻止协议切换", () => {
  assert.match(assertTmallSignedDownloadUrl("https://example.oss-cn-hangzhou.aliyuncs.com/signed.zip"), /^https:/);
  assert.throws(() => assertTmallSignedDownloadUrl("https://evil.example/signed.zip"), /受控 HTTPS/);
  assert.match(assertTmallProductDownloadUrl(
    "https://excel-tmall-item.oss-cn-qingdao.aliyuncs.com/path/file.xlsx?signature=redacted",
  ), /^https:/);
  assert.throws(() => assertTmallProductDownloadUrl(
    "https://other-bucket.oss-cn-qingdao.aliyuncs.com/path/file.xlsx",
  ), /受控 HTTPS/);
  assert.equal(directPromotionLegacyAuditBlocks({ stage: "completed" }), false);
  assert.equal(directPromotionLegacyAuditBlocks({ stage: "report_submitting" }), true);
  assert.equal(directPromotionLegacyAuditBlocks({ stage: "failed", resumeStage: "importing" }), true);
});

test("M 只接受千牛首屏的固定 MTOP 只读列表模板且服务端分页固定为 20", () => {
  const data = {
    url: TMALL_MTOP_LIST_PATH,
    jsonBody: JSON.stringify({
      tab: "on_sale",
      pagination: { current: 1, pageSize: 20 },
      filtertab: "",
      filter: { status: "onsale" },
      table: {},
    }),
  };
  const postData = new URLSearchParams({ data: JSON.stringify(data) }).toString();
  const template = parseTmallMtopListRequest({
    url: `https://h5api.m.taobao.com/h5/mtop.tmall.sell.pc.manage.async/1.0/?api=${TMALL_MTOP_API}`,
    postData,
  });
  assert.deepEqual(template, {
    tab: "on_sale",
    filtertab: "",
    filter: { status: "onsale" },
    table: {},
  });
  assert.deepEqual(buildTmallMtopListBody(template!, 2).pagination, { current: 2, pageSize: 20 });
  assert.equal(parseTmallMtopListRequest({
    url: `https://h5api.m.taobao.com/h5/mtop.tmall.sell.pc.manage.async/1.0/?api=${TMALL_MTOP_API}`,
    postData: new URLSearchParams({ data: JSON.stringify({ ...data, url: TMALL_MTOP_EXPORT_PATH }) }).toString(),
  }), null);
});

test("M 的 MTOP 签名与唯一写类导出路径被逐字固定，商品按 itemId 确定性分批", () => {
  assert.equal(TMALL_MTOP_EXPORT_PATH,
    "/tmall/manager/batchFastEdit.htm?optType=batchExportItem&action=submit");
  assert.equal(buildTmallMtopSign("abc", "123", "{\"x\":1}"), "ff46cbf9a6f9180534756d48e4d58b91");
  const items = Array.from({ length: 43 }, (_, index) => ({
    itemId: String(43 - index).padStart(3, "0"),
    catId: "500",
  }));
  const batches = makeTmallDirectProductBatches(items);
  assert.deepEqual(batches.map((batch) => batch.items.length), [20, 20, 3]);
  assert.equal(batches[0]?.items[0]?.itemId, "001");
  assert.equal(batches[2]?.items.at(-1)?.itemId, "043");
  assert.throws(() => makeTmallDirectProductBatches([
    { itemId: "1", catId: "500" },
    { itemId: "1", catId: "500" },
  ]), /重复 itemId/);
  assert.deepEqual(parseTmallExportSubmitResult({ success: true, traceId: "trace:123" }), { traceId: "trace:123" });
  assert.throws(() => parseTmallExportSubmitResult({ success: false, traceId: "trace:123" }), /success=true/);
});

test("M 用提交前 id 基线唯一认领新记录，并同时核对行数、时间窗和完成状态", () => {
  const records = extractTmallExportRecords({
    data: {
      table: {
        dataSource: [
          { id: 100, rowCount: 20, taskStatus: "已完成", gmtCreate: "2026-09-02 12:50:00", reportUrl: "https://excel-tmall-item.oss-cn-qingdao.aliyuncs.com/old" },
          { id: 101, rowCount: 20, taskStatus: "已完成", gmtCreate: "2026-09-02 13:00:05", reportUrl: "https://excel-tmall-item.oss-cn-qingdao.aliyuncs.com/new" },
        ],
      },
    },
  });
  assert.equal(selectNewTmallExportRecord({
    records,
    baselineRecordIds: ["100"],
    expectedRows: 20,
    submittedAt: "2026-09-02T05:00:00.000Z",
    now: new Date("2026-09-02T05:01:00.000Z"),
  })?.id, "101");
  assert.throws(() => selectNewTmallExportRecord({
    records: [...records, {
      id: "102", rowCount: 20, status: "已完成", createdAt: "2026-09-02 13:00:10",
      reportUrl: "https://excel-tmall-item.oss-cn-qingdao.aliyuncs.com/newer",
    }],
    baselineRecordIds: ["100"],
    expectedRows: 20,
    submittedAt: "2026-09-02T05:00:00.000Z",
  }), /多个新天猫导出记录/);
  assert.throws(() => selectNewTmallExportRecord({
    records: [{ ...records[1]!, rowCount: 19 }],
    baselineRecordIds: [],
    expectedRows: 20,
    submittedAt: "2026-09-02T05:00:00.000Z",
  }), /行数 19/);
});

test("M 接受唯一具名的空导出记录列表，并拒绝无关空数组", () => {
  assert.deepEqual(extractTmallExportRecords({
    data: { table: { dataSource: [] } },
    ret: [],
  }), []);
  assert.throws(() => extractTmallExportRecords({ ret: [], warnings: [] }), /没有唯一记录数组/);
  assert.equal(extractTmallExportRecords({
    data: { table: { dataSource: [
      { id: 100, rowCount: 20, taskStatus: "已完成", gmtCreate: "2026-09-02 12:50:00" },
    ] } },
    ret: [],
  })[0]?.id, "100");
});

test("M 默认续跑未完成快照，显式冲突和非法日期失败关闭", () => {
  assert.equal(resolveTmallDirectProductMasterSnapshotDate(undefined, undefined, "2026-09-07"), "2026-09-07");
  assert.equal(resolveTmallDirectProductMasterSnapshotDate(undefined, "2026-09-06", "2026-09-07"), "2026-09-06");
  assert.equal(resolveTmallDirectProductMasterSnapshotDate("2026-09-06", "2026-09-06", "2026-09-07"), "2026-09-06");
  assert.throws(() => resolveTmallDirectProductMasterSnapshotDate("2026-09-07", "2026-09-06", "2026-09-07"), /拒绝覆盖/);
  assert.throws(() => resolveTmallDirectProductMasterSnapshotDate("2026-9-7", undefined, "2026-09-07"), /YYYY-MM-DD/);
  assert.throws(() => resolveTmallDirectProductMasterSnapshotDate(undefined, "bad", "2026-09-07"), /YYYY-MM-DD/);
  assert.throws(() => resolveTmallDirectProductMasterSnapshotDate(undefined, undefined, "bad"), /YYYY-MM-DD/);
});

test("亿玖现行协议保持兼容，丽力不能使用亿玖协议", () => {
  for (const route of [tmallDirectPromotionRoute, tmallDirectProductMasterRoute]) {
    assert.equal(tmallDirectPmProtocolError({
      route,
      storeKey: "tmall-yijiu",
      protocol: TMALL_YIJIU_DIRECT_PM_PROTOCOL,
    }), null);
    assert.deepEqual(tmallDirectPmProtocolError({
      route,
      storeKey: "tmall-yijiu",
      protocol: undefined,
    }), { error: "missing_or_invalid_tmall_direct_pm_protocol" });
    assert.deepEqual(tmallDirectPmProtocolError({
      route,
      storeKey: "tmall-lili",
      protocol: TMALL_YIJIU_DIRECT_PM_PROTOCOL,
    }), { error: "missing_or_invalid_tmall_direct_pm_protocol" });
  }
  assert.equal(tmallDirectPmProtocolError({ route: "/promotion", storeKey: "tmall-lili", protocol: undefined }), null);
});
