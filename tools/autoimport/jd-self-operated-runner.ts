import path from "node:path";
import { isJdChromiumRunLockBusyError } from "../../lib/jd/chromium-run-lock";
import { isJdInteractiveBrowserFailure } from "../../lib/jd/browser-mode";
import { runJdSelfOperatedExport, type JdSelfOperatedExportOptions, type JdSelfOperatedExportResult } from "../jd-self-operated-export";
import { jdLoginGateReason } from "../jd-saved-login";
import { failureCode } from "./failure-reason";
import { withNeedsHumanAlert } from "./needs-human-alert";

export const jdSelfOperatedAutoimportRoute = "/jd-self-operated/autoimport-run";
export const jdSelfOperatedAutoimportTaskHeader = "x-teruisi-jd-self-operated-task";

export function jdSelfOperatedHelperRequestError(
  stage: string,
  busy: boolean,
  route: string,
  executionId: string | null,
  owner: string | null,
) {
  if (!executionId || !/^[A-Za-z0-9._:-]{1,128}$/.test(executionId)) return { error: "missing_or_invalid_execution_id" };
  if (!owner) return { error: "execution_not_claimed" };
  if (owner !== executionId) return { error: "execution_mismatch" };
  if (busy) return { error: "pipeline_busy" };
  if (route === jdSelfOperatedAutoimportRoute && stage === "ready") return null;
  return { error: "jd_self_operated_stage_mismatch" };
}

export type JdSelfOperatedAutoimportTask = {
  logicalRunId: string;
  attemptId: string;
  ruleKey: string;
  chain: "jd_self_operated";
  accountKey: string;
  browserGroup: string;
  planDate: string;
  sources: ["supply_chain_inventory"];
  completedSources: string[];
};

export type JdSelfOperatedReportEvent =
  | {
    kind: "source";
    source: "supply_chain_inventory";
    status: "imported" | "duplicate" | "failed";
    stage: string;
    errorClass?: string;
    batchId?: string;
    rowCount?: number;
    rawFileSha256?: string;
  }
  | {
    kind: "final";
    outcome: "finished" | "failed" | "needs_human";
    errorClass?: string;
    verify?: unknown;
  }
  | {
    kind: "abandon";
    reason: "lock_busy";
  };

class Superseded extends Error {}

export function parseJdSelfOperatedTaskHeader(header: unknown, executionId: string): JdSelfOperatedAutoimportTask | null {
  if (typeof header !== "string" || !header.trim()) return null;
  let task: Record<string, unknown>;
  try {
    task = JSON.parse(Buffer.from(header, "base64url").toString("utf8")) as Record<string, unknown>;
  } catch {
    return null;
  }
  if (
    !task
    || typeof task !== "object"
    || task.chain !== "jd_self_operated"
    || typeof task.ruleKey !== "string" || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(task.ruleKey)
    || typeof task.accountKey !== "string" || !/^[a-z0-9][a-z0-9-]{0,63}$/.test(task.accountKey)
    || typeof task.browserGroup !== "string" || !/^[a-z][a-z0-9_-]{0,63}$/.test(task.browserGroup)
    || typeof task.planDate !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(task.planDate)
    || typeof task.logicalRunId !== "string" || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.logicalRunId)
    || typeof task.attemptId !== "string" || !/^[A-Za-z0-9._:-]{1,96}$/.test(task.attemptId)
    || JSON.stringify(task.sources) !== '["supply_chain_inventory"]'
    || (task.completedSources !== undefined && (!Array.isArray(task.completedSources) || task.completedSources.length > 0))
    || executionId !== `autoimport-${task.logicalRunId}-${task.attemptId}`
  ) {
    return null;
  }
  return {
    logicalRunId: task.logicalRunId,
    attemptId: task.attemptId,
    ruleKey: task.ruleKey,
    chain: "jd_self_operated",
    accountKey: task.accountKey,
    browserGroup: task.browserGroup,
    planDate: task.planDate,
    sources: ["supply_chain_inventory"],
    completedSources: [],
  };
}

export function classifyJdSelfOperatedError(error: unknown): { needsHuman: boolean; errorClass: string } {
  const loginReason = jdLoginGateReason(error);
  if (loginReason === "credential_rejected") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CREDENTIAL_REJECTED" };
  }
  if (loginReason === "temporarily_locked") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_LOCKED" };
  }
  if (loginReason === "post_submit_unconfirmed") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_SUBMISSION_UNKNOWN" };
  }
  if (loginReason === "challenge_present") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_CHALLENGE_MANUAL_ACTION" };
  }
  if (loginReason === "session_absent" || loginReason === "login_form_missing" || loginReason === "login_control_unusable" || loginReason === "surface_pending") {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_MANUAL_ACTION" };
  }
  const message = error instanceof Error ? error.message : String(error);
  if (/JD_SELF_OPERATED_IDENTITY_MISMATCH|JD_SELF_OPERATED_DOWNLOAD_SUPPLIER_MISMATCH/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_IDENTITY_MISMATCH" };
  }
  if (/JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_EXPORT_MANIFEST_MISMATCH" };
  }
  if (/JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR/.test(message)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_EXPORT_TASK_UNCLEAR" };
  }
  if (isJdInteractiveBrowserFailure(error)) {
    return { needsHuman: true, errorClass: "JD_SELF_OPERATED_LOGIN_MANUAL_ACTION" };
  }
  return { needsHuman: false, errorClass: failureCode("JD_SELF_OPERATED", "RUN", error) };
}

export type JdSelfOperatedRunnerDependencies = {
  baseUrl?: string;
  request?: typeof fetch;
  exporter?: (options: JdSelfOperatedExportOptions) => Promise<JdSelfOperatedExportResult>;
  reportOverride?: (event: JdSelfOperatedReportEvent) => Promise<void>;
  heartbeatOverride?: () => Promise<void>;
};

export async function runJdSelfOperatedAutoimportTask(
  header: unknown,
  root: string,
  executionId: string,
  deps: JdSelfOperatedRunnerDependencies = {},
) {
  const task = parseJdSelfOperatedTaskHeader(header, executionId);
  if (!task) throw new Error("INVALID_JD_SELF_OPERATED_TASK");

  const identity = { logicalRunId: task.logicalRunId, attemptId: task.attemptId };
  const baseUrl = (deps.baseUrl ?? process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000").replace(/\/$/, "");
  const fetcher = deps.request ?? fetch;

  async function post(endpoint: "heartbeat" | "report", event?: JdSelfOperatedReportEvent) {
    const response = await fetcher(`${baseUrl}/api/workflow/autoimport/${endpoint}`, {
      method: "POST",
      redirect: "manual",
      signal: AbortSignal.timeout(30_000),
      headers: { accept: "application/json", "content-type": "application/json", origin: baseUrl },
      body: JSON.stringify({ ...identity, ...event }),
    });
    if (response.status === 409) {
      const body = await response.json().catch(() => null) as { upstreamCode?: unknown } | null;
      if (body?.upstreamCode === "attempt_not_current") throw new Superseded();
    }
    if (!response.ok) throw new Error(`JD_SELF_OPERATED_QUEUE_CALL_FAILED_${response.status}`);
  }

  const heartbeat = deps.heartbeatOverride ?? (() => post("heartbeat"));
  const baseReport = deps.reportOverride ?? ((event: JdSelfOperatedReportEvent) => post("report", event));
  const report = deps.reportOverride
    ? baseReport
    : withNeedsHumanAlert<JdSelfOperatedReportEvent>(task, baseReport, {});

  try {
    await heartbeat();
    const artifactDir = path.join(root, "outputs", "autoimport", "jd-self-operated", task.logicalRunId);
    let result: JdSelfOperatedExportResult;
    try {
      result = await (deps.exporter ?? runJdSelfOperatedExport)({
        root,
        accountKey: task.accountKey,
        planDate: task.planDate,
        artifactDir,
        baseUrl,
        autoImport: true,
        interactiveLogin: false,
        visibleRecovery: false,
        request: deps.request,
        onProgress: heartbeat,
      });
    } catch (error) {
      if (error instanceof Superseded) throw error;
      if (isJdChromiumRunLockBusyError(error)) {
        await report({ kind: "abandon", reason: "lock_busy" });
        return { outcome: "abandoned" as const, reason: "lock_busy" as const };
      }
      const classified = classifyJdSelfOperatedError(error);
      await report({
        kind: "source",
        source: "supply_chain_inventory",
        status: "failed",
        stage: "export_or_import",
        errorClass: classified.errorClass,
      });
      await report({
        kind: "final",
        outcome: classified.needsHuman ? "needs_human" : "failed",
        errorClass: classified.errorClass,
      });
      return {
        outcome: classified.needsHuman ? ("needs_human" as const) : ("failed" as const),
        errorClass: classified.errorClass,
      };
    }

    if (!result.verified || !result.importReceipt) {
      const errorClass = "JD_SELF_OPERATED_RUN_IMPORT_FAILED";
      await report({ kind: "source", source: "supply_chain_inventory", status: "failed", stage: "verify", errorClass });
      await report({ kind: "final", outcome: "failed", errorClass });
      return { outcome: "failed" as const, errorClass };
    }

    await report({
      kind: "source",
      source: "supply_chain_inventory",
      status: result.importReceipt.status,
      stage: "verified",
      batchId: result.importReceipt.batchId,
      rowCount: result.importReceipt.rowCount,
      rawFileSha256: result.rawFileSha256,
    });
    await report({
      kind: "final",
      outcome: "finished",
      verify: {
        batchId: result.importReceipt.batchId,
        businessDate: result.businessDate,
        granularity: result.granularity,
        rowCount: result.rowCount,
        warehouseCount: result.warehouseCount,
        nationalMismatches: result.nationalMismatches,
      },
    });
    return { outcome: "finished" as const, batchId: result.importReceipt.batchId, businessDate: result.businessDate };
  } catch (error) {
    if (error instanceof Superseded) return { outcome: "abandoned_attempt_not_current" as const };
    throw error;
  }
}
