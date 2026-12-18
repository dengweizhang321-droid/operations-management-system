import assert from "node:assert/strict";
import test from "node:test";
import {
  assertJdSelfOperatedDownloadUrl,
  assertSelfOperatedTaskManifest,
  buildSupplyChainProExportBody,
  JD_SELF_OPERATED_PROTOCOL_VERSION,
  parseAndAssertSelfOperatedGlobalInfo,
  parseExportSubmissionResponse,
  parseMyReportApiList,
  parseStockRealTimePayload,
  parseUserTypePayload,
  safeReportFilenameSegment,
  selectAllVerticalTemplate,
  selectMyReportApiTask,
  validateSelfOperatedDownloadedWorkbook,
  type JdMyReportApiItem,
  type JdSelfOperatedTaskManifest,
} from "../lib/jd/self-operated-export-policy";
import type { JdSelfOperatedWorkbook } from "../lib/inventory/jd-self-operated-workbook";

const expectedAccount = {
  accountName: "志高商用自营",
  supplierCode: "fssmst",
  supplierName: "佛山市马思图电器科技有限公司",
};

test("parseAndAssertSelfOperatedGlobalInfo enforces supplier role, vendor, vendorCode and vendorName", () => {
  const ok = parseAndAssertSelfOperatedGlobalInfo({
    status: 0,
    content: {
      globalInfo: {
        partbType: 1,
        user: {
          userInfo: {
            vendor: "志高商用自营",
            vendorCode: "fssmst",
            vendorName: "佛山市马思图电器科技有限公司",
          },
        },
      },
    },
  }, expectedAccount);
  assert.deepEqual(ok, {
    vendor: "志高商用自营",
    vendorCode: "fssmst",
    vendorName: "佛山市马思图电器科技有限公司",
    partbType: 1,
  });

  // Wrong partbType (POP merchant instead of self-operated supplier)
  assert.throws(() => parseAndAssertSelfOperatedGlobalInfo({
    status: 0,
    content: {
      globalInfo: {
        partbType: 0,
        user: { userInfo: { vendor: "志高商用自营", vendorCode: "fssmst", vendorName: "佛山市马思图电器科技有限公司" } },
      },
    },
  }, expectedAccount), /JD_SELF_OPERATED_IDENTITY_MISMATCH/);

  // Wrong vendorCode
  assert.throws(() => parseAndAssertSelfOperatedGlobalInfo({
    status: 0,
    content: {
      globalInfo: {
        partbType: 1,
        user: { userInfo: { vendor: "志高商用自营", vendorCode: "other", vendorName: "佛山市马思图电器科技有限公司" } },
      },
    },
  }, expectedAccount), /JD_SELF_OPERATED_IDENTITY_MISMATCH/);

  // Non-zero API status must not masquerade as identity mismatch
  assert.throws(() => parseAndAssertSelfOperatedGlobalInfo({ status: 500 }, expectedAccount), /JD_SELF_OPERATED_EXPORT_API_FAILED/);
});

test("template selection, userType, stockRealTime and export payload builder enforce exact contracts", () => {
  assert.equal(parseUserTypePayload({ status: 0, content: { userType: 1 } }), 1);
  assert.throws(() => parseUserTypePayload({ status: 0, content: { userType: 9 } }), /JD_SELF_OPERATED_EXPORT_API_FAILED/);

  const tpl = selectAllVerticalTemplate({
    status: "0",
    content: {
      templateInfos: [
        { id: 1, name: "默认横版", type: "erp", direction: "horizontal" },
        { id: 121510, name: "全部纵版", type: "erp", direction: "vertical" },
      ],
    },
  });
  assert.equal(tpl.id, 121510);

  assert.throws(() => selectAllVerticalTemplate({
    status: "0",
    content: { templateInfos: [{ id: 1, name: "默认横版", type: "erp", direction: "horizontal" }] },
  }), /JD_SELF_OPERATED_EXPORT_TEMPLATE_AMBIGUOUS/);

  const rt = parseStockRealTimePayload({
    status: "0",
    content: { stockRealTime: "2026-12-18 08:40:12", queryDate: "2026-12-17" },
  });
  assert.deepEqual(rt, { stockRealTime: "2026-12-18 08:40:12", queryDate: "2026-12-17" });

  const dcBody = buildSupplyChainProExportBody({
    granularity: "配送中心",
    timeMode: "realtime",
    planDate: "2026-12-18",
    queryDate: rt.queryDate,
    templateId: tpl.id,
  });
  assert.deepEqual(dcBody, {
    isRdc: "1",
    brandId: "all",
    firstCategoryId: "",
    secondCategoryId: "",
    thirdCategoryId: "all",
    date: "2026-12-17",
    startDate: "2026-12-17",
    endDate: "2026-12-17",
    skuId: "",
    skuStatusCd: "",
    dataType: "realtime",
    id: 121510,
    excludeEmpty: "0",
  });

  const rdcDayBody = buildSupplyChainProExportBody({
    granularity: "RDC",
    timeMode: "day",
    planDate: "2026-12-18",
    queryDate: "2026-12-17",
    templateId: 121510,
  });
  assert.equal(rdcDayBody.isRdc, "0");
  assert.equal(rdcDayBody.dataType, "offline");

  assert.throws(() => buildSupplyChainProExportBody({
    granularity: "配送中心",
    timeMode: "realtime",
    planDate: "2026-12-18",
    queryDate: "2026-12-15",
    templateId: 121510,
  }), /JD_SELF_OPERATED_DOWNLOAD_SOURCE_DATE_MISMATCH/);
});

test("parseExportSubmissionResponse fails closed unless HTTP 200 JSON confirms matching taskName", () => {
  const ok = parseExportSubmissionResponse(
    { status: 0, content: { taskName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时" } },
    { granularity: "配送中心", timeMode: "realtime" },
  );
  assert.equal(ok.taskName, "全部纵版-20261217-全部-全部-配送中心-纵版-实时");

  const okFlat = parseExportSubmissionResponse(
    { status: "0", taskName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时" },
    { granularity: "配送中心", timeMode: "realtime" },
  );
  assert.equal(okFlat.taskName, "全部纵版-20261217-全部-全部-配送中心-纵版-实时");

  assert.throws(() => parseExportSubmissionResponse(
    { status: 1, msg: "请求频繁" },
    { granularity: "配送中心", timeMode: "realtime" },
  ), /JD_SELF_OPERATED_EXPORT_SUBMISSION_UNCONFIRMED/);

  assert.throws(() => parseExportSubmissionResponse(
    { status: 0, taskName: "" },
    { granularity: "配送中心", timeMode: "realtime" },
  ), /JD_SELF_OPERATED_EXPORT_SUBMISSION_UNCONFIRMED/);

  assert.throws(() => parseExportSubmissionResponse(
    { status: 0, taskName: "全部纵版-20261217-全部-全部-RDC汇总-纵版-实时" },
    { granularity: "配送中心", timeMode: "realtime" },
  ), /JD_SELF_OPERATED_EXPORT_SUBMISSION_UNCONFIRMED/);
});

test("parseMyReportApiList and selectMyReportApiTask bind by immutable reportId and statusCode", () => {
  const items = parseMyReportApiList({
    status: 0,
    content: {
      data: [
        {
          reportId: "1001",
          reportType: "supplyChainPro",
          reportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
          createTime: "2026-12-18 08:30:00",
          status: "2",
          downloadLink: "https://storage.jd.com/sc-data-common-bucket/old.xlsx",
          origin: "供应链库存-商品明细",
        },
        {
          reportId: "1002",
          reportType: "supplyChainPro",
          reportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
          createTime: "2026-12-18 08:41:12",
          status: "2",
          downloadLink: "https://storage.jd.com/sc-data-common-bucket/new.xlsx",
          origin: "供应链库存-商品明细",
        },
        {
          reportId: "1003",
          reportType: "otherReport",
          reportName: "经营状况-商品明细月报.xlsx",
          createTime: "2026-12-18 08:41:13",
          status: "2",
          downloadLink: "https://storage.jd.com/other.xlsx",
          origin: "经营状况",
        },
      ],
    },
  });
  assert.equal(items.length, 3);

  const ready = selectMyReportApiTask(items, {
    expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    granularity: "配送中心",
    timeMode: "realtime",
    baselineReportIds: ["1001"],
    submittedAtIso: "2026-12-18T08:40:50+08:00",
  });
  assert.equal(ready.kind, "ready");
  if (ready.kind === "ready") assert.equal(ready.item.reportId, "1002");

  const pendingItem: JdMyReportApiItem = { ...items[1]!, statusCode: 1, downloadLink: null };
  const pending = selectMyReportApiTask([pendingItem, items[0]!], {
    expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    granularity: "配送中心",
    timeMode: "realtime",
    baselineReportIds: ["1001"],
    submittedAtIso: "2026-12-18T08:40:50+08:00",
  });
  assert.equal(pending.kind, "pending");

  const failed = selectMyReportApiTask([{ ...items[1]!, statusCode: 3 }], {
    granularity: "配送中心",
    timeMode: "realtime",
    baselineReportIds: ["1001"],
    submittedAtIso: "2026-12-18T08:40:50+08:00",
    matchedReportId: "1002",
  });
  assert.equal(failed.kind, "failed");

  const ambiguous = selectMyReportApiTask([items[1]!, { ...items[1]!, reportId: "1004" }], {
    expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    granularity: "配送中心",
    timeMode: "realtime",
    baselineReportIds: ["1001"],
    submittedAtIso: "2026-12-18T08:40:50+08:00",
  });
  assert.equal(ambiguous.kind, "ambiguous");
});

test("assertJdSelfOperatedDownloadUrl and safeReportFilenameSegment reject unsafe URLs and filenames", () => {
  assert.equal(
    assertJdSelfOperatedDownloadUrl("https://storage.jd.com/sc-data-common-bucket/file.xlsx"),
    "https://storage.jd.com/sc-data-common-bucket/file.xlsx",
  );
  assert.throws(() => assertJdSelfOperatedDownloadUrl("http://storage.jd.com/file.xlsx"), /JD_SELF_OPERATED_DOWNLOAD_URL_INVALID/);
  assert.throws(() => assertJdSelfOperatedDownloadUrl("https://evil.example.com/file.xlsx"), /JD_SELF_OPERATED_DOWNLOAD_URL_INVALID/);
  assert.throws(() => assertJdSelfOperatedDownloadUrl("https://user:pass@storage.jd.com/file.xlsx"), /JD_SELF_OPERATED_DOWNLOAD_URL_INVALID/);
  assert.equal(safeReportFilenameSegment("全部纵版-20261217.xlsx"), "全部纵版-20261217");
  assert.throws(() => safeReportFilenameSegment(".."), /JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID/);
});

test("validateSelfOperatedDownloadedWorkbook and assertSelfOperatedTaskManifest enforce v2 protocol", () => {
  const sample: JdSelfOperatedWorkbook = {
    supplierCode: "fssmst",
    supplierName: "佛山市马思图电器科技有限公司",
    businessDate: "2026-12-17",
    realtime: true,
    rows: [{ goodsCode: "100297776647", warehouseName: "广州", availableQuantity: 9, outbound30dQuantity: 5 }],
    granularity: "配送中心",
    nationalMismatches: [],
    warehouses: [{ networkType: "自营中小件", warehouseName: "广州", regionName: "广州" }],
    sourceRowCount: 10,
    summaryRowCount: 1,
    emptyRowCount: 8,
    missingColumns: [],
    unmappedColumns: [],
  };
  const account = { supplierCode: "fssmst", granularity: "配送中心" as const, timeMode: "realtime" as const };
  assert.doesNotThrow(() => validateSelfOperatedDownloadedWorkbook(sample, account, "2026-12-18"));
  assert.doesNotThrow(() => validateSelfOperatedDownloadedWorkbook({ ...sample, businessDate: "2026-12-18" }, account, "2026-12-18"));
  assert.throws(() => validateSelfOperatedDownloadedWorkbook({ ...sample, businessDate: "2026-12-15" }, account, "2026-12-18"), /JD_SELF_OPERATED_DOWNLOAD_SOURCE_DATE_MISMATCH/);
  assert.throws(() => validateSelfOperatedDownloadedWorkbook({ ...sample, granularity: "RDC" }, account, "2026-12-18"), /JD_SELF_OPERATED_DOWNLOAD_GRANULARITY_MISMATCH/);
  assert.throws(() => validateSelfOperatedDownloadedWorkbook({ ...sample, supplierCode: "other" }, account, "2026-12-18"), /JD_SELF_OPERATED_DOWNLOAD_SUPPLIER_MISMATCH/);

  const manifest: JdSelfOperatedTaskManifest = {
    protocolVersion: JD_SELF_OPERATED_PROTOCOL_VERSION,
    accountKey: "jd-self-operated-masitu",
    accountName: "志高商用自营",
    supplierCode: "fssmst",
    granularity: "配送中心",
    timeMode: "realtime",
    planDate: "2026-12-18",
    stage: "submitted",
    submittedAt: "2026-12-18T00:40:00.000Z",
    updatedAt: "2026-12-18T00:40:10.000Z",
    baselineReportIds: ["1001"],
  };
  assert.doesNotThrow(() => assertSelfOperatedTaskManifest(manifest, {
    accountKey: "jd-self-operated-masitu",
    accountName: "志高商用自营",
    supplierCode: "fssmst",
    granularity: "配送中心",
    timeMode: "realtime",
    planDate: "2026-12-18",
  }));
  assert.throws(() => assertSelfOperatedTaskManifest(
    { ...manifest, protocolVersion: "jd-self-operated-v1" as unknown as typeof JD_SELF_OPERATED_PROTOCOL_VERSION },
    {
      accountKey: "jd-self-operated-masitu",
      accountName: "志高商用自营",
      supplierCode: "fssmst",
      granularity: "配送中心",
      timeMode: "realtime",
      planDate: "2026-12-18",
    },
  ), /JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH/);
});
