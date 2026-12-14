import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import * as XLSX from "xlsx";

import type { JdStore } from "../lib/jd/store-registry";
import { JdLoginGateError } from "../tools/jd-saved-login";
import { JdCustomerServiceWorkflowError } from "../lib/jd/customer-service-workflow";
import { exportCustomerServicePair, importCustomerServiceDailyPair } from "../tools/jd-customer-service-n8n-pipeline";
import {
  AttemptNotCurrent,
  jdCustomerServiceAutoimportAccountKeyHeader,
  jdCustomerServiceAutoimportAttemptIdHeader,
  jdCustomerServiceAutoimportChainHeader,
  jdCustomerServiceAutoimportCompletedSourcesHeader,
  jdCustomerServiceAutoimportLogicalRunIdHeader,
  jdCustomerServiceAutoimportPlanDateHeader,
  jdCustomerServiceAutoimportRuleKeyHeader,
  jdCustomerServiceAutoimportSource,
  jdCustomerServiceAutoimportSourcesHeader,
  parseJdCustomerServiceAutoimportTaskHeaders,
  runJdCustomerServiceAutoimportTask,
  sessionNeedsHuman,
  type JdCustomerServiceAutoimportTask,
  type ReportAbandonEvent,
  type ReportFinalEvent,
  type ReportSourceEvent,
  type SessionResult,
} from "../tools/autoimport/jd-customer-service-runner";

function store(overrides: Partial<JdStore> = {}): JdStore {
  return {
    storeKey: "jd-yiyong-director",
    accountLabel: "志高亿用-总监",
    platform: "京东",
    shopName: "志高商用设备旗舰店",
    shopId: "701455",
    enabled: true,
    browser: {
      executablePath: "unused/chromium.exe",
      userDataDir: "unused/user-data",
      profileName: "Default",
      profileDir: "unused/user-data/Default",
      debugPort: 9224,
      downloadDir: "unused/downloads",
    },
    ...overrides,
  };
}

function task(overrides: Partial<JdCustomerServiceAutoimportTask> = {}): JdCustomerServiceAutoimportTask {
  return {
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-cs-equipment-daily",
    chain: "jd_customer_service",
    accountKey: "jd-yiyong-director",
    planDate: "2026-12-05",
    sources: [jdCustomerServiceAutoimportSource] as const,
    completedSources: [] as const,
    ...overrides,
  };
}

type RecordedEvent = ReportSourceEvent | ReportFinalEvent | ReportAbandonEvent;

type Harness = {
  events: RecordedEvent[];
  report: (event: RecordedEvent) => Promise<void>;
  heartbeat: () => Promise<void>;
  heartbeatCount: () => number;
};

function harness(): Harness {
  const events: RecordedEvent[] = [];
  let heartbeatCount = 0;
  const report = async (event: RecordedEvent) => { events.push(event); };
  const heartbeat = async () => { heartbeatCount += 1; };
  return { events, report, heartbeat, heartbeatCount: () => heartbeatCount };
}

test("京东客服自动导入：header 解析只接受 rolling_window 单一来源", () => {
  const headers: Record<string, string | string[] | undefined> = {
    [jdCustomerServiceAutoimportLogicalRunIdHeader]: "11111111-1111-1111-1111-111111111111",
    [jdCustomerServiceAutoimportAttemptIdHeader]: "22222222-2222-2222-2222-222222222222",
    [jdCustomerServiceAutoimportRuleKeyHeader]: "jd-cs-equipment-daily",
    [jdCustomerServiceAutoimportChainHeader]: "jd_customer_service",
    [jdCustomerServiceAutoimportAccountKeyHeader]: "jd-yiyong-director",
    [jdCustomerServiceAutoimportPlanDateHeader]: "2026-12-05",
    [jdCustomerServiceAutoimportSourcesHeader]: "rolling_window",
    [jdCustomerServiceAutoimportCompletedSourcesHeader]: "",
  };
  const parsed = parseJdCustomerServiceAutoimportTaskHeaders(headers);
  assert.ok(parsed);
  assert.equal(parsed?.accountKey, "jd-yiyong-director");
  assert.equal(parseJdCustomerServiceAutoimportTaskHeaders({ ...headers, [jdCustomerServiceAutoimportSourcesHeader]: "flow" }), null);
  assert.equal(parseJdCustomerServiceAutoimportTaskHeaders({ ...headers, [jdCustomerServiceAutoimportChainHeader]: "jd_promotion" }), null);
  assert.equal(parseJdCustomerServiceAutoimportTaskHeaders({ ...headers, [jdCustomerServiceAutoimportAccountKeyHeader]: "" }), null);
  assert.equal(parseJdCustomerServiceAutoimportTaskHeaders({ ...headers, [jdCustomerServiceAutoimportCompletedSourcesHeader]: "rolling_window" }), null);
  assert.equal(parseJdCustomerServiceAutoimportTaskHeaders({ ...headers, [jdCustomerServiceAutoimportLogicalRunIdHeader]: undefined }), null);
});

test("京东客服自动导入：sessionNeedsHuman 识别 JdLoginGateError 的四个会话级 reason，排除可重试 reason", () => {
  assert.equal(sessionNeedsHuman(new JdLoginGateError("waiting_login：x 出现验证码或安全验证，需要人工处理", "challenge_present")), true);
  assert.equal(sessionNeedsHuman(new JdLoginGateError("waiting_login：x 本机加密凭据未被平台接受", "credential_rejected")), true);
  assert.equal(sessionNeedsHuman(new JdLoginGateError("waiting_login：x 登录操作受限或过于频繁", "temporarily_locked")), true);
  assert.equal(sessionNeedsHuman(new JdLoginGateError("waiting_login：x 自动提交后仍未完成登录", "post_submit_unconfirmed")), true);
  // Retryable login-gate reasons must NOT be session-level needs_human.
  for (const reason of ["surface_pending", "session_absent", "login_form_missing", "login_control_unusable"] as const) {
    assert.equal(sessionNeedsHuman(new JdLoginGateError(`waiting_login：x ${reason}`, reason)), false, reason);
  }
});

test("京东客服自动导入：sessionNeedsHuman 识别四个店铺/身份固定码", () => {
  for (const code of ["PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION", "STORE_REGISTRY_MISMATCH_MANUAL_ACTION",
    "PLAN_STORE_IDENTITY_MISMATCH_MANUAL_ACTION", "JD_IDENTITY_RATE_LIMIT_MANUAL_ACTION"]) {
    assert.equal(sessionNeedsHuman(new JdCustomerServiceWorkflowError(code)), true, code);
  }
});

test("京东客服自动导入：sessionNeedsHuman 不把结尾同为 _MANUAL_ACTION 的普通错误误判为需人工", () => {
  // 方案.md §3 item 5: many legacy codes end in _MANUAL_ACTION even though
  // they are ordinary, retryable failures here -- classification must be by
  // the explicit code list, never by suffix.
  for (const code of ["PAIRED_EXPORT_EVIDENCE_MISMATCH_MANUAL_ACTION", "SOURCE_FILE_EVIDENCE_MISMATCH_MANUAL_ACTION",
    "DEDICATED_BROWSER_ALREADY_IN_USE_MANUAL_ACTION", "BROWSER_CONTEXT_AMBIGUOUS_MANUAL_ACTION",
    "IMPORT_NOT_CONFIRMED_MANUAL_ACTION", "EXACT_BATCH_NOT_FOUND_MANUAL_ACTION", "CUSTOMER_SERVICE_FAILED_MANUAL_ACTION"]) {
    assert.equal(sessionNeedsHuman(new JdCustomerServiceWorkflowError(code)), false, code);
  }
  assert.equal(sessionNeedsHuman(new Error("CUSTOMER_SERVICE_NAVIGATION_TIMEOUT")), false);
  assert.equal(sessionNeedsHuman(new Error("CUSTOMER_SERVICE_LOGIN_PENDING")), false);
});

test("京东客服自动导入：全部30天导入成功时回报 imported 并 finished", async () => {
  const h = harness();
  const importedDays = Array.from({ length: 30 }, (_, i) => ({
    date: `2026-11-${String((i % 30) + 1).padStart(2, "0")}`, status: "imported" as const,
    batchId: `batch-${i}`, conversationCount: 2,
  }));
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async (): Promise<SessionResult> => ({ importedDays }),
  });
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents.length, 1);
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[0]?.successDateCount, 30);
  assert.equal(sourceEvents[0]?.failedDateCount, 0);
  assert.equal(sourceEvents[0]?.batchId, "batch-29");
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents.length, 1);
  assert.equal(finalEvents[0]?.outcome, "finished");
});

test("京东客服自动导入：部分天导入成功（普通失败中途停止）时回报 partial 仍 finished", async () => {
  const h = harness();
  const importedDays = [
    { date: "2026-11-01", status: "imported" as const, batchId: "batch-1", conversationCount: 3 },
    { date: "2026-11-02", status: "imported" as const, batchId: "batch-2", conversationCount: 1 },
  ];
  // A TimeoutError (the real shape customerServiceFailureCode checks for
  // page.goto/page.reload timeouts) -- an ordinary, retryable failure, not
  // needs_human, but still a specific recognizable code rather than the
  // bare fallback.
  const timeoutError = new Error("page.goto: Timeout 60000ms exceeded.");
  timeoutError.name = "TimeoutError";
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async (): Promise<SessionResult> => ({ importedDays, failure: timeoutError }),
  });
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "partial");
  assert.equal(sourceEvents[0]?.successDateCount, 2);
  assert.equal(sourceEvents[0]?.failedDateCount, 28);
  assert.equal(sourceEvents[0]?.errorClass, "CUSTOMER_SERVICE_NAVIGATION_TIMEOUT_MANUAL_ACTION");
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "finished");
  assert.equal(finalEvents[0]?.errorClass, "CUSTOMER_SERVICE_NAVIGATION_TIMEOUT_MANUAL_ACTION");
});

test("京东客服自动导入：一天都没导入（普通失败）时回报 failed", async () => {
  const h = harness();
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async (): Promise<SessionResult> => ({ importedDays: [], failure: new Error("CUSTOMER_SERVICE_CONTROL_TIMEOUT") }),
  });
  assert.equal(result.outcome, "failed");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.successDateCount, 0);
  assert.equal(sourceEvents[0]?.failedDateCount, 30);
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "failed");
});

test("京东客服自动导入：会话级需人工时已成功的天数回报 partial，final needs_human", async () => {
  const h = harness();
  const importedDays = [{ date: "2026-11-01", status: "imported" as const, batchId: "batch-1", conversationCount: 1 }];
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async (): Promise<SessionResult> => ({ importedDays, haltErrorClass: "PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION" }),
  });
  assert.equal(result.outcome, "needs_human");
  if (result.outcome === "needs_human") assert.equal(result.errorClass, "PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "partial");
  assert.equal(sourceEvents[0]?.successDateCount, 1);
  const finalEvents = h.events.filter((event): event is ReportFinalEvent => event.kind === "final");
  assert.equal(finalEvents[0]?.outcome, "needs_human");
  assert.equal(finalEvents[0]?.errorClass, "PAGE_STORE_IDENTITY_MISMATCH_MANUAL_ACTION");
});

test("京东客服自动导入：会话级需人工且没有任何一天成功时回报 failed 的 source 和 needs_human 的 final", async () => {
  const h = harness();
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async (): Promise<SessionResult> => ({ importedDays: [], haltErrorClass: "LOGIN_GATE_MANUAL_ACTION" }),
  });
  assert.equal(result.outcome, "needs_human");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "failed");
  assert.equal(sourceEvents[0]?.errorClass, "LOGIN_GATE_MANUAL_ACTION");
});

test("京东客服自动导入：Chromium 锁忙且本次尚未成功任何一天时 abandon lock_busy", async () => {
  const h = harness();
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async () => { throw new Error("吉客云已有任务正在执行：另一工作流持有 Chromium 所有权锁"); },
  });
  assert.deepEqual(result, { outcome: "abandoned", reason: "lock_busy" });
  const abandonEvents = h.events.filter((event): event is ReportAbandonEvent => event.kind === "abandon");
  assert.equal(abandonEvents.length, 1);
  assert.equal(abandonEvents[0]?.reason, "lock_busy");
  assert.equal(h.events.some((event) => event.kind === "final"), false); // No final report at all when abandoning.
});

test("京东客服自动导入：AttemptNotCurrent 立即停止且不再回报", async () => {
  const h = harness();
  await assert.rejects(
    () => runJdCustomerServiceAutoimportTask(task(), {
      root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
      report: h.report,
      heartbeat: async () => { throw new AttemptNotCurrent(); },
      session: async () => { throw new Error("不应到达，heartbeat 应先抛出"); },
    }),
    AttemptNotCurrent,
  );
  assert.equal(h.events.length, 0);
});

test("京东客服自动导入：任务店铺与受控账号不一致时拒绝", async () => {
  const h = harness();
  await assert.rejects(
    runJdCustomerServiceAutoimportTask(task({ accountKey: "jd-chudian-weizhang" }), {
      root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(), // store() is jd-yiyong-director, mismatched accountKey.
      report: h.report, heartbeat: h.heartbeat,
      session: async () => { throw new Error("不应到达"); },
    }),
    /不一致/,
  );
});

// 反审经验 (jd-market 22a08a3d): heartbeat before session/browser start, not
// only inside it -- this attempt's own first heartbeat happens before the
// Chromium lock is ever acquired.
test("京东客服自动导入：session/Chromium 锁获取前先心跳一次", async () => {
  const h = harness();
  let heartbeatBeforeSession = 0;
  await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report,
    heartbeat: async () => { heartbeatBeforeSession += 1; },
    session: async (): Promise<SessionResult> => {
      assert.ok(heartbeatBeforeSession >= 1, "heartbeat must have run at least once before the session starts");
      return { importedDays: [] };
    },
  });
});

// --- Real export function's preparatory steps (not a fully stubbed download) ---
// Spins up a tiny local HTTP server that answers the CDP `/json/list` probe
// `launchDedicatedChrome` makes before ever trying to spawn a real process --
// a non-empty/ok response there means "something already owns this port",
// so launchDedicatedChrome returns null and exportCustomerServicePair's own
// real guard (`DEDICATED_BROWSER_ALREADY_IN_USE_MANUAL_ACTION`) fires. This
// exercises exportCustomerServicePair's real preparatory code path (registry-
// shaped store object, the launch attempt, the ownsBrowser check, the
// reject/finally/close bookkeeping) without any Playwright/Chromium involved.
test("京东客服自动导入：exportCustomerServicePair 真实抢占检查（端口已被占用）在导出阶段前即拒绝", async () => {
  const server = createServer((_request, response) => {
    response.writeHead(200, { "content-type": "application/json" });
    response.end("[]");
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  const port = typeof address === "object" && address ? address.port : 0;
  try {
    const steps: string[] = [];
    await assert.rejects(
      exportCustomerServicePair({
        root: process.cwd(),
        store: store({ browser: { ...store().browser, debugPort: port } }),
        storeKey: "jd-yiyong-director",
        period: { scheduledDate: "2026-12-05", startDate: "2026-11-06", endDate: "2026-12-04" },
        downloadDirectory: path.join(process.cwd(), ".tmp-never-created"),
        onStep: (step) => { steps.push(step); },
        onCheckpoint: async () => undefined,
        revealVerifyWindowOnManualVerification: false,
      }),
      /DEDICATED_BROWSER_ALREADY_IN_USE_MANUAL_ACTION/,
    );
    // Never reached open_customer_service_page/export_* -- the launch guard
    // rejects before any step callback fires.
    assert.deepEqual(steps, []);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

// --- Split+import stage using a realistic pair of files (synthetic but real JD formats) ---
const separator = "/*****************以下为一通会话************************************/\n";
function sessionWorkbook(rows: Array<[string, string, string, number | string]>) {
  const book = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(book, XLSX.utils.aoa_to_sheet([
    ["咨询时间", "顾客", "cid", "新平均响应时间(S)"], ...rows,
  ]), "会话");
  return new Uint8Array(XLSX.write(book, { type: "array", bookType: "xlsx" }));
}

const sha256 = (bytes: Uint8Array) => createHash("sha256").update(bytes).digest("hex");

// A minimal but real-shaped fake of the two endpoints
// importCustomerServiceDay/verifyCustomerServiceBatch actually call --
// echoes back a batch whose counts are independently re-derived from the
// posted multipart form's own file bytes (not a fixed fixture), so
// importCustomerServiceDay's own count-matching assertions
// (lib/jd/customer-service-import.ts's assertBatch) are genuinely
// exercised rather than trivially satisfied.
function fakeImportApi() {
  const importedBatches = new Map<string, { conversationCount: number; shopName: string }>();
  return (async (input: string | URL | Request, init?: RequestInit) => {
    const url = new URL(String(input));
    if (url.pathname === "/api/customer-service/import") {
      const form = init!.body as FormData;
      const shopName = form.get("shopName") as string;
      const sessionFile = form.get("sessionFile") as File;
      const chatFile = form.get("chatFile") as File;
      const sessionFileBytes = new Uint8Array(await sessionFile.arrayBuffer());
      const chatFileBytes = new Uint8Array(await chatFile.arrayBuffer());
      const combined = new Uint8Array(sessionFileBytes.length + chatFileBytes.length);
      combined.set(sessionFileBytes); combined.set(chatFileBytes, sessionFileBytes.length);
      const fileHash = sha256(combined);
      const batchId = `cs_${fileHash}`;
      const chatText = new TextDecoder().decode(chatFileBytes);
      const conversationCount = (chatText.match(/以下为一通会话/g) ?? []).length;
      importedBatches.set(batchId, { conversationCount, shopName });
      return Response.json({
        ok: true, status: "imported",
        batch: {
          id: batchId, fileHash, shopName, status: "completed", completedAt: new Date().toISOString(),
          conversationCount, matchedCount: conversationCount, sessionOnlyCount: 0, chatOnlyCount: 0, ambiguousCount: 0,
          warningTotalCount: 0,
        },
      }, { status: 201 });
    }
    if (url.pathname === "/api/customer-service/import-history") {
      const items = [...importedBatches.entries()].map(([id, value]) => ({
        id, fileHash: id.slice(3), shopName: value.shopName, status: "completed",
        completedAt: new Date().toISOString(), conversationCount: value.conversationCount, matchedCount: value.conversationCount,
        sessionOnlyCount: 0, chatOnlyCount: 0, ambiguousCount: 0, warningTotalCount: 0,
      }));
      return Response.json({ items, pagination: { page: 1, pageSize: 100, total: items.length, returned: items.length, truncated: false } });
    }
    throw new Error(`unexpected fetch ${url}`);
  }) as typeof fetch;
}

test("京东客服自动导入：真实格式的会话+聊天记录对经拆天、导入、回查全部成功", async () => {
  const root = await mkdtemp(path.join(tmpdir(), "jd-cs-autoimport-runner-"));
  try {
    const period = { scheduledDate: "2026-10-06", startDate: "2026-09-06", endDate: "2026-10-05" };
    const sourceBytes = sessionWorkbook([
      ["2026-09-06 10:00:00", "synthetic01", "first", "-"],
      ["2026-10-05 23:00:00", "synthetic02", "last", 0],
    ]);
    const chatBytes = new TextEncoder().encode(
      separator + "synthetic01 2026-09-06 10:00:00\n测试消息1\n"
      + separator + "synthetic02 2026-10-05 23:00:00\n测试消息2\n",
    );
    await writeFile(path.join(root, "list.xlsx"), sourceBytes);
    await writeFile(path.join(root, "messages.log"), chatBytes);

    const request = fakeImportApi();
    const importedDays: Array<{ date: string; status: string; conversationCount: number }> = [];
    const result = await importCustomerServiceDailyPair({
      storeKey: "jd-yiyong-director", period, downloadDirectory: root, baseUrl: "http://localhost:3000", request,
      sessionCheckpoint: { view: "list", phase: "downloaded", sourceCount: 2, savedPath: path.join(root, "list.xlsx"),
        sha256: sha256(sourceBytes), sizeBytes: sourceBytes.byteLength },
      chatCheckpoint: { view: "messages", phase: "downloaded", sourceCount: 2, savedPath: path.join(root, "messages.log"),
        sha256: sha256(chatBytes), sizeBytes: chatBytes.byteLength },
      onDayImported: async (proof) => { importedDays.push({ date: proof.date, status: proof.status, conversationCount: proof.conversationCount }); },
    });
    // Two distinct calendar days (2026-09-06 and 2026-10-05), one conversation each.
    assert.deepEqual(result.daily.files.map((file) => file.date), ["2026-09-06", "2026-10-05"]);
    assert.equal(importedDays.length, 2);
    assert.ok(importedDays.every((day) => day.status === "imported" && day.conversationCount === 1));
    assert.equal(result.proofs.length, 2);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("京东客服自动导入：确认框条数与文件不符时，只有列表总数与文件完全一致才导入，并记录各方条数", async () => {
  const period = { scheduledDate: "2026-10-06", startDate: "2026-09-06", endDate: "2026-10-05" };
  const sourceBytes = sessionWorkbook([
    ["2026-09-06 10:00:00", "synthetic01", "first", "-"],
    ["2026-10-05 23:00:00", "synthetic02", "last", 0],
  ]);
  const chatBytes = new TextEncoder().encode(
    separator + "synthetic01 2026-09-06 10:00:00\n测试消息1\n"
    + separator + "synthetic02 2026-10-05 23:00:00\n测试消息2\n",
  );
  const run = async (counts: { list: number; messages: number; listTotal?: number }) => {
    const root = await mkdtemp(path.join(tmpdir(), "jd-cs-count-evidence-"));
    try {
      await writeFile(path.join(root, "list.xlsx"), sourceBytes);
      await writeFile(path.join(root, "messages.log"), chatBytes);
      const days: string[] = [];
      const failure = await importCustomerServiceDailyPair({
        storeKey: "jd-yiyong-director", period, downloadDirectory: root, baseUrl: "http://localhost:3000", request: fakeImportApi(),
        sessionCheckpoint: { view: "list", phase: "downloaded", sourceCount: counts.list, listTotal: counts.listTotal,
          savedPath: path.join(root, "list.xlsx"), sha256: sha256(sourceBytes), sizeBytes: sourceBytes.byteLength },
        chatCheckpoint: { view: "messages", phase: "downloaded", sourceCount: counts.messages,
          savedPath: path.join(root, "messages.log"), sha256: sha256(chatBytes), sizeBytes: chatBytes.byteLength },
        onDayImported: async (proof) => { days.push(proof.date); },
      }).then(() => undefined, (error: unknown) => (error as JdCustomerServiceWorkflowError).code);
      const evidence = await readFile(path.join(root, "count-evidence.json"), "utf8").then(JSON.parse, () => undefined);
      if (evidence) delete evidence.observedAt;
      return { failure, days: days.length, evidence };
    } finally { await rm(root, { recursive: true, force: true }); }
  };

  // Counts agree: unchanged, nothing recorded, even if the list total is off.
  assert.deepEqual(await run({ list: 2, messages: 2, listTotal: 3 }), { failure: undefined, days: 2, evidence: undefined });
  assert.deepEqual(await run({ list: 3, messages: 3, listTotal: 2 }), { failure: undefined, days: 2, evidence: {
    version: 1, outcome: "accepted_by_list_total", listPromptCount: 3, messagesPromptCount: 3, listTotal: 2, fileSessionCount: 2 } });
  assert.deepEqual(await run({ list: 3, messages: 3, listTotal: 3 }), { failure: "SOURCE_FILE_EVIDENCE_MISMATCH_MANUAL_ACTION", days: 0, evidence: {
    version: 1, outcome: "rejected", listPromptCount: 3, messagesPromptCount: 3, listTotal: 3, fileSessionCount: 2 } });
  assert.deepEqual(await run({ list: 3, messages: 3 }), { failure: "SOURCE_FILE_EVIDENCE_MISMATCH_MANUAL_ACTION", days: 0, evidence: {
    version: 1, outcome: "rejected", listPromptCount: 3, messagesPromptCount: 3, fileSessionCount: 2 } });
  assert.deepEqual(await run({ list: 2, messages: 3, listTotal: 2 }), { failure: "PAIRED_EXPORT_EVIDENCE_MISMATCH_MANUAL_ACTION", days: 0, evidence: {
    version: 1, outcome: "rejected", listPromptCount: 2, messagesPromptCount: 3, listTotal: 2 } });
});

test("京东客服自动导入：窗口内有零会话日（少于30个日文件）且无失败时仍回报 imported", async () => {
  const h = harness();
  const importedDays = Array.from({ length: 29 }, (_, i) => ({
    date: `2026-11-${String(i + 1).padStart(2, "0")}`, status: "imported" as const, batchId: `batch-${i}`, conversationCount: 1,
  }));
  const result = await runJdCustomerServiceAutoimportTask(task(), {
    root: process.cwd(), now: new Date("2026-12-05T03:00:00+08:00"), store: store(),
    report: h.report, heartbeat: h.heartbeat,
    session: async (): Promise<SessionResult> => ({ importedDays }),
  });
  assert.equal(result.outcome, "finished");
  const sourceEvents = h.events.filter((event): event is ReportSourceEvent => event.kind === "source");
  assert.equal(sourceEvents[0]?.status, "imported");
  assert.equal(sourceEvents[0]?.failedDateCount, 0);
});
