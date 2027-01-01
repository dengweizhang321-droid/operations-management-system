import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtemp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import * as XLSX from "xlsx";
import {
  classifyJdSelfOperatedError,
  jdSelfOperatedAutoimportRoute,
  jdSelfOperatedHelperRequestError,
  parseJdSelfOperatedTaskHeader,
  runJdSelfOperatedAutoimportTask,
  type JdSelfOperatedReportEvent,
} from "../tools/autoimport/jd-self-operated-runner";
import { runJdSelfOperatedExport } from "../tools/jd-self-operated-export";
import { JD_SELF_OPERATED_PROTOCOL_VERSION, type JdSelfOperatedTaskManifest } from "../lib/jd/self-operated-export-policy";
import { JdLoginGateError } from "../tools/jd-saved-login";
import { isolatedRequestIdentity } from "../tools/tmall-isolated-helper";

const sampleTask = {
  logicalRunId: "11111111-1111-4111-8111-111111111111",
  attemptId: "22222222-2222-4222-8222-222222222222",
  ruleKey: "jd-self-operated-daily",
  chain: "jd_self_operated",
  accountKey: "jd-self-operated-masitu",
  browserGroup: "jd",
  planDate: "2026-12-18",
  sources: ["supply_chain_inventory"],
  completedSources: [],
};
const executionId = `autoimport-${sampleTask.logicalRunId}-${sampleTask.attemptId}`;
const encoded = Buffer.from(JSON.stringify(sampleTask)).toString("base64url");

test("task header, helper identity and request guard validate jd_self_operated", () => {
  const parsed = parseJdSelfOperatedTaskHeader(encoded, executionId);
  assert.equal(parsed?.accountKey, "jd-self-operated-masitu");
  assert.equal(parseJdSelfOperatedTaskHeader(encoded, "wrong-exec-id"), null);

  const identity = isolatedRequestIdentity(jdSelfOperatedAutoimportRoute, {
    "x-teruisi-n8n-execution-id": executionId,
  });
  assert.deepEqual(identity, {
    key: "legacy",
    storeKey: null,
    workflow: "jd-self-operated",
    executionId,
  });

  assert.equal(jdSelfOperatedHelperRequestError("ready", false, jdSelfOperatedAutoimportRoute, executionId, executionId), null);
  assert.deepEqual(jdSelfOperatedHelperRequestError("running", false, jdSelfOperatedAutoimportRoute, executionId, executionId), { error: "jd_self_operated_stage_mismatch" });
});

test("error classifier enforces 3-segment failure codes and separates needs_human from retryable", () => {
  assert.deepEqual(
    classifyJdSelfOperatedError(new JdLoginGateError("waiting_login：凭据被拒", "credential_rejected")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED" },
  );
  assert.deepEqual(
    classifyJdSelfOperatedError(new JdLoginGateError("waiting_login：验证码", "challenge_present")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION" },
  );
  assert.deepEqual(
    classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_IDENTITY_MISMATCH: 供应商简码不一致")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_IDENTITY_MISMATCH" },
  );
  assert.deepEqual(
    classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR: 命中 2 条候选")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR" },
  );
  assert.deepEqual(
    classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH: 清单版本不一致")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH" },
  );
  const transient = classifyJdSelfOperatedError(new Error("fetch failed: ECONNRESET"));
  assert.equal(transient.needsHuman, false);
  assert.equal(transient.errorClass, "JD_SELF_OPERATED_RUN_NETWORK_FAILED");

  const sessionTimeout = classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_EXPORT_SESSION_HEADERS_TIMEOUT: 商智页面会话请求头未就绪"));
  assert.equal(sessionTimeout.needsHuman, false);
  assert.equal(sessionTimeout.errorClass, "JD_SELF_OPERATED_EXPORT_SESSION_HEADERS_TIMEOUT");

  const readback = classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_IMPORT_READBACK_FAILED: 未找到批次"));
  assert.equal(readback.needsHuman, false);
  assert.equal(readback.errorClass, "JD_SELF_OPERATED_IMPORT_READBACK_FAILED");
});

test("京东自营自动导入：classifyJdSelfOperatedError 只把四个已提交密码/平台拒绝的 reason 判为需人工，其余四个按普通失败重试", () => {
  for (const [reason, errorClass] of [
    ["challenge_present", "JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION"],
    ["credential_rejected", "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED"],
    ["temporarily_locked", "JD_SELF_OPERATED_LOGIN_LOCKED"],
    ["post_submit_unconfirmed", "JD_SELF_OPERATED_LOGIN_SUBMISSION_UNKNOWN"],
  ] as const) {
    assert.deepEqual(
      classifyJdSelfOperatedError(new JdLoginGateError(`waiting_login：x ${reason}`, reason)),
      { needsHuman: true, errorClass },
      reason,
    );
  }
  // Real gate messages: "尚未登录，请先人工登录" would match the text fallback if the reason did not decide first.
  for (const [reason, message] of [
    ["surface_pending", "waiting_login：x 登录状态在有界等待后仍无法确认，需要人工检查"],
    ["session_absent", "waiting_login：x 独立 Chromium 尚未登录，请先人工登录"],
    ["login_form_missing", "waiting_login：x macOS 钥匙串自动登录未完成，请人工检查"],
    ["login_control_unusable", "waiting_login：x 登录按钮缺失或不可用，请人工检查"],
  ] as const) {
    assert.deepEqual(
      classifyJdSelfOperatedError(new JdLoginGateError(message, reason)),
      { needsHuman: false, errorClass: "JD_SELF_OPERATED_RUN_LOGIN_NOT_COMPLETED" },
      reason,
    );
  }
});

test("京东自营自动导入：classifyJdSelfOperatedError 对非登录闸错误仍按固定码和页面文案判需人工", () => {
  for (const message of ["JD_SELF_OPERATED_LOGIN_MANUAL_ACTION: VC 商品列表未登录", "当前店铺尚未登录", "请重新登录后再试"]) {
    assert.deepEqual(
      classifyJdSelfOperatedError(new Error(message)),
      { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_MANUAL_ACTION" },
      message,
    );
  }
});

test("downloaded manifest resumes locally with preserved collectedAt and SHA-256 verification without browser", async () => {
  const tempRoot = await mkdtemp(path.join(os.tmpdir(), "jd-selfop-resume-"));
  try {
    const configDir = path.join(tempRoot, "config");
    const downloadDir = path.join(tempRoot, "downloads");
    const artifactDir = path.join(tempRoot, "artifacts");
    const profileDir = path.join(tempRoot, "profiles", "Default");
    await mkdir(configDir, { recursive: true });
    await mkdir(downloadDir, { recursive: true });
    await mkdir(artifactDir, { recursive: true });
    await mkdir(profileDir, { recursive: true });

    await writeFile(path.join(configDir, "jd-self-operated-accounts.json"), JSON.stringify({
      version: 1,
      accounts: [{
        accountKey: "jd-self-operated-masitu",
        accountLabel: "志高商用自营",
        platform: "京东",
        accountName: "志高商用自营",
        supplierCode: "fssmst",
        supplierName: "佛山市马思图电器科技有限公司",
        granularity: "配送中心",
        timeMode: "realtime",
        enabled: true,
        loginMode: "macos_workflow_vault",
        browser: {
          executablePath: "/nonexistent/chrome-must-not-be-launched",
          userDataDir: path.join(tempRoot, "profiles"),
          profileName: "Default",
          profileDir,
          debugPort: 19424,
          downloadDir,
        },
      }],
    }));

    const wb = XLSX.utils.book_new();
    const sheet = XLSX.utils.aoa_to_sheet([
      [
        "时间", "商品名称", "SKU", "店铺名称", "供应商简码", "供应商名称",
        "仓网类型", "RDC", "配送中心", "库存件数", "现货库存", "可用库存",
        "近7日出库商品件数", "近30日出库商品件数", "采购未到货",
      ],
      [
        "2026-12-17", "测试切片机", "100297776647", "志高商用京东自营旗舰店", "fssmst", "佛山市马思图电器科技有限公司",
        "自营中小件", "广州", "广州", 10, 10, 9, 2, 8, 5,
      ],
    ]);
    XLSX.utils.book_append_sheet(wb, sheet, "Sheet1");
    const fileName = "全部纵版-20261217-全部-全部-配送中心-纵版-实时-1293836656328212480.xlsx";
    const filePath = path.join(downloadDir, fileName);
    const bytes = new Uint8Array(XLSX.write(wb, { type: "buffer", bookType: "xlsx" }));
    await writeFile(filePath, bytes);
    const sha256 = createHash("sha256").update(bytes).digest("hex");
    const originalCollectedAt = "2026-12-18T00:41:05.000Z";

    const manifestPath = path.join(artifactDir, "task-jd-self-operated-masitu-2026-12-18.json");
    const downloadedManifest: JdSelfOperatedTaskManifest = {
      protocolVersion: JD_SELF_OPERATED_PROTOCOL_VERSION,
      accountKey: "jd-self-operated-masitu",
      accountName: "志高商用自营",
      supplierCode: "fssmst",
      granularity: "配送中心",
      timeMode: "realtime",
      planDate: "2026-12-18",
      stage: "downloaded",
      submittedAt: "2026-12-18T00:40:10.000Z",
      updatedAt: originalCollectedAt,
      sourceAsOf: "2026-12-18 08:40:00",
      expectedReportName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时",
      baselineReportIds: ["1000"],
      matchedReportId: "1293836656328212480",
      downloadedFileName: fileName,
      downloadedFilePath: filePath,
      collectedAt: originalCollectedAt,
      rawFileSha256: sha256,
    };
    await writeFile(manifestPath, JSON.stringify(downloadedManifest));

    let capturedCollectedAt = "";
    const fakeFetch: typeof fetch = async (input, init) => {
      const url = String(input);
      if (init?.method === "POST" && url.endsWith("/api/inventory/jd-self-operated")) {
        const form = init.body as FormData;
        capturedCollectedAt = String(form.get("collectedAt") ?? "");
        return new Response(JSON.stringify({
          success: true,
          data: {
            batchId: "batch-resume-1",
            departmentId: "jd-selfop-fssmst",
            status: "imported",
            businessDate: "2026-12-17",
            rowCount: 1,
          },
        }), { status: 201, headers: { "content-type": "application/json" } });
      }
      if (init?.method === "GET" && url.includes("operation=batches")) {
        return new Response(JSON.stringify({
          success: true,
          data: {
            items: [{
              batchId: "batch-resume-1",
              departmentId: "jd-selfop-fssmst",
              status: "imported",
              businessDate: "2026-12-17",
              fileName,
              rowCount: 1,
              productCount: 1,
              warehouseCount: 1,
              granularity: "配送中心",
              realtime: true,
              collectedAt: originalCollectedAt,
            }],
          },
        }), { status: 200, headers: { "content-type": "application/json" } });
      }
      throw new Error(`Unexpected request: ${url}`);
    };

    const result = await runJdSelfOperatedExport({
      root: tempRoot,
      accountKey: "jd-self-operated-masitu",
      planDate: "2026-12-18",
      artifactDir,
      baseUrl: "http://127.0.0.1:3000",
      autoImport: true,
      now: () => new Date("2026-12-18T02:00:00.000Z"),
      request: fakeFetch,
    });

    assert.equal(result.taskReused, true);
    assert.equal(result.verified, true);
    assert.equal(capturedCollectedAt, originalCollectedAt);
    assert.equal(result.importReceipt?.batchId, "batch-resume-1");
    const saved = JSON.parse(await readFile(manifestPath, "utf8")) as JdSelfOperatedTaskManifest;
    assert.equal(saved.stage, "completed");
    assert.equal(saved.batchId, "batch-resume-1");

    // Tampered file hash must fail closed
    await writeFile(manifestPath, JSON.stringify({ ...downloadedManifest, rawFileSha256: "0".repeat(64) }));
    await assert.rejects(() => runJdSelfOperatedExport({
      root: tempRoot,
      accountKey: "jd-self-operated-masitu",
      planDate: "2026-12-18",
      artifactDir,
      baseUrl: "http://127.0.0.1:3000",
      autoImport: true,
      request: fakeFetch,
    }), /JD_SELF_OPERATED_DOWNLOAD_FILE_INVALID/);
  } finally {
    await rm(tempRoot, { recursive: true, force: true });
  }
});

test("runner reports verified source and finished outcome on success", async () => {
  const events: JdSelfOperatedReportEvent[] = [];
  let heartbeats = 0;
  const result = await runJdSelfOperatedAutoimportTask(encoded, "/tmp/root", executionId, {
    heartbeatOverride: async () => { heartbeats += 1; },
    reportOverride: async (event) => { events.push(event); },
    exporter: async () => ({
      accountKey: "jd-self-operated-masitu",
      supplierCode: "fssmst",
      supplierName: "佛山市马思图电器科技有限公司",
      planDate: "2026-12-18",
      businessDate: "2026-12-17",
      granularity: "配送中心",
      realtime: true,
      sourceAsOf: "2026-12-18 08:40:00",
      filePath: "/tmp/file.xlsx",
      fileName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时-1293836656328212480.xlsx",
      fileSizeBytes: 12345,
      rawFileSha256: "a".repeat(64),
      rowCount: 86,
      productCount: 28,
      warehouseCount: 162,
      nationalMismatches: [],
      taskReused: false,
      verified: true,
      importReceipt: {
        batchId: "batch-123",
        departmentId: "jd-selfop-fssmst",
        status: "imported",
        businessDate: "2026-12-17",
        fileName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时-1293836656328212480.xlsx",
        rowCount: 86,
        productCount: 28,
        warehouseCount: 162,
        granularity: "配送中心",
        realtime: true,
        collectedAt: "2026-12-18T00:41:00.000Z",
      },
    }),
  });
  assert.equal(heartbeats, 1);
  assert.equal(result.outcome, "finished");
  assert.equal(events.length, 2);
  assert.deepEqual(events[0], {
    kind: "source",
    source: "supply_chain_inventory",
    status: "imported",
    stage: "verified",
    batchId: "batch-123",
    rowCount: 86,
    rawFileSha256: "a".repeat(64),
  });
  assert.equal(events[1]?.kind, "final");
  if (events[1]?.kind === "final") assert.equal(events[1].outcome, "finished");
});

test("runner reports needs_human on login gate failure", async () => {
  const events: JdSelfOperatedReportEvent[] = [];
  const result = await runJdSelfOperatedAutoimportTask(encoded, "/tmp/root", executionId, {
    heartbeatOverride: async () => undefined,
    reportOverride: async (event) => { events.push(event); },
    exporter: async () => {
      throw new JdLoginGateError("waiting_login：出现验证码", "challenge_present");
    },
  });
  assert.equal(result.outcome, "needs_human");
  assert.equal(events.length, 2);
  assert.equal(events[1]?.kind, "final");
  if (events[1]?.kind === "final") {
    assert.equal(events[1].outcome, "needs_human");
    assert.equal(events[1].errorClass, "JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION");
  }
});
