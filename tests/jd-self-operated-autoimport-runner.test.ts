import assert from "node:assert/strict";
import test from "node:test";
import {
  classifyJdSelfOperatedError,
  jdSelfOperatedAutoimportRoute,
  jdSelfOperatedHelperRequestError,
  parseJdSelfOperatedTaskHeader,
  runJdSelfOperatedAutoimportTask,
  type JdSelfOperatedReportEvent,
} from "../tools/autoimport/jd-self-operated-runner";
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

test("error classifier separates needs_human login/identity gates from retryable errors", () => {
  assert.deepEqual(
    classifyJdSelfOperatedError(new JdLoginGateError("waiting_login：凭据被拒", "credential_rejected")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED" },
  );
  assert.deepEqual(
    classifyJdSelfOperatedError(new JdLoginGateError("waiting_login：验证码", "challenge_present")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION" },
  );
  assert.deepEqual(
    classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_IDENTITY_MISMATCH: 页头不一致")),
    { needsHuman: true, errorClass: "JD_SELF_OPERATED_IDENTITY_MISMATCH" },
  );
  const transient = classifyJdSelfOperatedError(new Error("fetch failed: ECONNRESET"));
  assert.equal(transient.needsHuman, false);
  assert.equal(transient.errorClass, "JD_SELF_OPERATED_RUN_NETWORK_FAILED");
  const pageTimeout = classifyJdSelfOperatedError(new Error("JD_SELF_OPERATED_PAGE_TIMEOUT: 商智页面加载超时，页头账号区域尚未渲染完成"));
  assert.equal(pageTimeout.needsHuman, false);
  assert.equal(pageTimeout.errorClass, "JD_SELF_OPERATED_PAGE_TIMEOUT");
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
      fileName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时-abc.xlsx",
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
        fileName: "全部纵版-20261217-全部-全部-配送中心-纵版-实时-abc.xlsx",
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
