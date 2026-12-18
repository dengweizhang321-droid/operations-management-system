import assert from "node:assert/strict";
import test from "node:test";
import {
  assertSelfOperatedHeaderIdentity,
  assertSelfOperatedTaskManifest,
  buildMyReportRowFingerprint,
  extractGeneratedReportName,
  selectMyReportTaskRow,
  validateSelfOperatedDownloadedWorkbook,
  type JdMyReportRow,
  type JdSelfOperatedTaskManifest,
} from "../lib/jd/self-operated-export-policy";
import type { JdSelfOperatedWorkbook } from "../lib/inventory/jd-self-operated-workbook";

test("header identity requires unique matching supplier account name and role", () => {
  const ok = assertSelfOperatedHeaderIdentity(
    [{ accountName: "志高商用自营", roleText: "志高商用自营 供应商" }],
    { accountName: "志高商用自营" },
  );
  assert.equal(ok.accountName, "志高商用自营");

  assert.throws(() => assertSelfOperatedHeaderIdentity(
    [{ accountName: "志高商用设备旗舰店", roleText: "志高商用设备旗舰店 POP" }],
    { accountName: "志高商用自营" },
  ), /JD_SELF_OPERATED_IDENTITY_MISMATCH/);

  assert.throws(() => assertSelfOperatedHeaderIdentity(
    [
      { accountName: "志高商用自营", roleText: "志高商用自营 供应商" },
      { accountName: "另一个自营", roleText: "另一个自营 供应商" },
    ],
    { accountName: "志高商用自营" },
  ), /JD_SELF_OPERATED_IDENTITY_MISMATCH/);
});

test("extractGeneratedReportName parses exact report name from confirmation modal", () => {
  const modal = "下载数据已生成\n数据将采用离线任务的方式下载，报表【全部纵版-20261217-全部-全部-配送中心-纵版-实时】已生成\n您可以前往下载中心查看。";
  assert.equal(extractGeneratedReportName(modal), "全部纵版-20261217-全部-全部-配送中心-纵版-实时");
  assert.equal(extractGeneratedReportName("普通提示文本"), null);
});

test("selectMyReportTaskRow excludes baseline rows and enforces uniqueness", () => {
  const oldRow: JdMyReportRow = {
    reportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    reportType: "供应链库存-商品明细报表",
    createdAt: "2026-12-18 08:30:00",
    status: "已生成",
    hasDownloadAction: true,
  };
  const newRow: JdMyReportRow = {
    reportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    reportType: "供应链库存-商品明细报表",
    createdAt: "2026-12-18 08:41:12",
    status: "已生成",
    hasDownloadAction: true,
  };
  const baseline = [buildMyReportRowFingerprint(oldRow)];

  const ready = selectMyReportTaskRow([newRow, oldRow], {
    expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    granularity: "配送中心",
    timeMode: "realtime",
    baselineFingerprints: baseline,
    submittedAtIso: "2026-12-18T08:40:50+08:00",
  });
  assert.equal(ready.kind, "ready");
  if (ready.kind === "ready") assert.equal(ready.row.createdAt, "2026-12-18 08:41:12");

  const pending = selectMyReportTaskRow([{ ...newRow, status: "生成中", hasDownloadAction: false }], {
    expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    granularity: "配送中心",
    timeMode: "realtime",
    baselineFingerprints: baseline,
    submittedAtIso: "2026-12-18T08:40:50+08:00",
  });
  assert.equal(pending.kind, "pending");

  const ambiguous = selectMyReportTaskRow([newRow, { ...newRow, createdAt: "2026-12-18 08:41:15" }], {
    expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
    granularity: "配送中心",
    timeMode: "realtime",
    baselineFingerprints: baseline,
    submittedAtIso: "2026-12-18T08:40:50+08:00",
  });
  assert.equal(ambiguous.kind, "ambiguous");
});

test("validateSelfOperatedDownloadedWorkbook enforces supplier, granularity, timeMode and date window", () => {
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
  assert.throws(() => validateSelfOperatedDownloadedWorkbook({ ...sample, businessDate: "2026-12-15" }, account, "2026-12-18"), /SOURCE_DATE_MISMATCH/);
  assert.throws(() => validateSelfOperatedDownloadedWorkbook({ ...sample, granularity: "RDC" }, account, "2026-12-18"), /GRANULARITY_MISMATCH/);
  assert.throws(() => validateSelfOperatedDownloadedWorkbook({ ...sample, supplierCode: "other" }, account, "2026-12-18"), /SUPPLIER_MISMATCH/);

  const manifest: JdSelfOperatedTaskManifest = {
    protocolVersion: "jd-self-operated-v1",
    accountKey: "jd-self-operated-masitu",
    accountName: "志高商用自营",
    supplierCode: "fssmst",
    granularity: "配送中心",
    timeMode: "realtime",
    planDate: "2026-12-18",
    stage: "submitted",
    submittedAt: "2026-12-18T00:40:00.000Z",
    updatedAt: "2026-12-18T00:40:10.000Z",
    baselineFingerprints: [],
  };
  assert.doesNotThrow(() => assertSelfOperatedTaskManifest(manifest, {
    accountKey: "jd-self-operated-masitu",
    accountName: "志高商用自营",
    supplierCode: "fssmst",
    granularity: "配送中心",
    timeMode: "realtime",
    planDate: "2026-12-18",
  }));
  assert.throws(() => assertSelfOperatedTaskManifest(manifest, {
    accountKey: "jd-self-operated-masitu",
    accountName: "志高商用自营",
    supplierCode: "fssmst",
    granularity: "RDC",
    timeMode: "realtime",
    planDate: "2026-12-18",
  }), /MANIFEST_MISMATCH/);
});
