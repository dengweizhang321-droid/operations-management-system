import { DatabaseSync } from "node:sqlite";
import { lstatSync, realpathSync } from "node:fs";
import path from "node:path";
import { homedir } from "node:os";
import { assertRetryContextIdentity, decodeN8nRetryContext } from "./n8n-retry-context";
import { n8nEvidenceTime } from "./n8n-preflight-decode";
import { computeFailureStreak, failureFingerprint, retryFailureStreakProtocol, retryFailureStreakThreshold, type FailureStreakRow } from "./n8n-retry-failure-streak";
import { hourlyRetrySameFailureExemptWorkflowIds } from "../../tools/n8n-hourly-retry-policy.mjs";

function openN8nMetadata() {
  const databasePath = path.join(homedir(), ".n8n", "database.sqlite");
  let currentPath = databasePath;
  while (true) {
    const info = lstatSync(currentPath);
    if (info.isSymbolicLink() || realpathSync(currentPath).toLowerCase() !== path.resolve(currentPath).toLowerCase()
      || (currentPath === databasePath ? !info.isFile() || info.nlink !== 1 : !info.isDirectory())) throw new Error("n8n 元数据路径身份异常。");
    const parent = path.dirname(currentPath); if (parent === currentPath) break; currentPath = parent;
  }
  return new DatabaseSync(databasePath, { readOnly: true });
}

/** Native operational metadata only. Never infer a Pi run from the latest run. */
export function readPiBusinessN8nGate(executionId: string, depth = 0): { actionId: string; dispatchToken: string; executionId: string } | null {
  if (!/^[1-9]\d{0,19}$/.test(executionId) || depth > 4) throw Error("pi_n8n_binding_invalid");
  const db = openN8nMetadata();
  try {
    db.exec("PRAGMA query_only=ON; PRAGMA busy_timeout=1000; BEGIN");
    const row = db.prepare("SELECT workflowId,mode,status,deletedAt FROM execution_entity WHERE id=?").get(executionId);
    if (!row || row.deletedAt !== null) throw Error("pi_n8n_execution_unavailable");
    if (!["M4xY8kQ2vR6sT9pC", "TmallLiliDaily2026", "TmallTuofengDaily2026", "TmallCuizhiwangDaily2026", "TmallMasituDaily2026", "TmallYiyongDaily2026"].includes(String(row.workflowId)) || row.mode !== "webhook") return null;
    const data = db.prepare('SELECT data FROM execution_data WHERE executionId=? AND length(data)<=1048576').get(executionId)?.data;
    if (typeof data !== "string") throw Error("pi_n8n_metadata_not_ready");
    const values: unknown = JSON.parse(data);
    if (!Array.isArray(values) || values.length < 1 || values.length > 10000) throw Error("pi_n8n_metadata_invalid");
    const ref = (value: unknown): unknown => typeof value === "string" && /^\d+$/.test(value) ? values[Number(value)] : value;
    const object = (value: unknown) => { const item = ref(value); if (!item || typeof item !== "object" || Array.isArray(item)) throw Error("pi_n8n_metadata_invalid"); return item as Record<string, unknown>; };
    const array = (value: unknown) => { const item = ref(value); if (!Array.isArray(item) || item.length > 128) throw Error("pi_n8n_metadata_invalid"); return item; };
    const run = object(object(object(values[0]).resultData).runData);
    const body = (name: string) => {
      if (!(name in run)) return null;
      const attempts = array(run[name]); if (attempts.length !== 1) throw Error("pi_n8n_entry_ambiguous");
      const output = object(attempts[0]); const lanes = array(object(output.data).main);
      const items = array(lanes[0]); if (items.length !== 1) throw Error("pi_n8n_entry_ambiguous");
      return object(object(items[0]).json).body;
    };
    const entry = body("Pi业务执行入口");
    if (entry !== null) {
      const marker = object(object(entry).piBusiness);
      const actionId = ref(marker.actionId), dispatchToken = ref(marker.dispatchToken);
      if (typeof actionId !== "string" || !/^pi-action-[A-Za-z0-9_-]{1,120}$/.test(actionId) || typeof dispatchToken !== "string" || !dispatchToken || dispatchToken.length > 200) throw Error("pi_n8n_marker_invalid");
      return { actionId, dispatchToken, executionId };
    }
    const retry = body("失败后每小时安全重试入口");
    if (retry !== null) {
      const originalId = ref(object(retry).originalExecutionId);
      if (typeof originalId === "string" && originalId !== executionId && /^[1-9]\d{0,19}$/.test(originalId)) {
        const original = readPiBusinessN8nGate(originalId, depth + 1);
        if (original) throw Error("pi_n8n_descendant_requires_new_user_action");
      }
    }
    return null;
  } finally { db.close(); }
}

export function readN8nRetryContext(workflowId: string, executionId: string, retryExecutionId?: string) {
  assertRetryContextIdentity(workflowId, executionId);
  const db = openN8nMetadata();
  try {
    db.exec("PRAGMA query_only=ON; PRAGMA busy_timeout=3000; BEGIN");
    const row = db.prepare("SELECT id,workflowId,status,mode,startedAt,stoppedAt,retrySuccessId,deletedAt FROM execution_entity WHERE id=? AND workflowId=?").get(executionId, workflowId);
    if (!row) throw new Error("retry_context_missing_manual_action");
    if (retryExecutionId !== undefined) {
      if (!/^[1-9]\d{0,19}$/.test(retryExecutionId) || BigInt(retryExecutionId) <= BigInt(executionId)) throw new Error("retry_dispatch_owner_manual_action");
      const owner = db.prepare("SELECT workflowId,status,mode,startedAt,deletedAt FROM execution_entity WHERE id=?").get(retryExecutionId);
      if (!owner || owner.workflowId !== "TeruisiHourlyRetry2026" || owner.status !== "running" || owner.mode !== "error" || owner.deletedAt !== null
        || n8nEvidenceTime(owner.startedAt) < n8nEvidenceTime(row.stoppedAt)) throw new Error("retry_dispatch_owner_manual_action");
    }
    const data = db.prepare("SELECT data FROM execution_data WHERE executionId=? AND length(data)<=1048576").get(executionId)?.data;
    if (typeof data !== "string") throw new Error("retry_context_missing_manual_action");
    return decodeN8nRetryContext(row, data);
  } finally { db.close(); }
}

/** Fingerprint of one stored failed execution; null when unreadable (conservative: ends the streak). */
function failureFingerprintOf(db: DatabaseSync, workflowId: string, executionId: string): string | null {
  try {
    const raw = db.prepare("SELECT data FROM execution_data WHERE executionId=? AND length(data)<=1048576").get(Number(executionId))?.data;
    if (typeof raw !== "string") return null;
    const values: unknown = JSON.parse(raw);
    if (!Array.isArray(values) || !values.length || values.length > 10000) return null;
    const ref = (v: unknown): unknown => typeof v === "string" && /^\d+$/.test(v) ? values[Number(v)] : v;
    const obj = (v: unknown): Record<string, unknown> | null => { const x = ref(v); return x && typeof x === "object" && !Array.isArray(x) ? x as Record<string, unknown> : null; };
    const result = obj(obj(values[0])?.resultData);
    const error = obj(result?.error);
    if (!result || !error) return null;
    const text = (v: unknown) => { const x = ref(v); return typeof x === "string" ? x : ""; };
    return failureFingerprint({ workflowId, lastNodeExecuted: text(result.lastNodeExecuted), message: text(error.message), description: text(error.description) });
  } catch { return null; }
}

/** Reads execution metadata from an opened n8n database; fingerprints are read lazily. */
export function queryN8nFailureStreak(db: DatabaseSync, workflowId: string, failedExecutionId: string, threshold: number = retryFailureStreakThreshold) {
  const rows = db.prepare("SELECT id,status,mode FROM execution_entity WHERE workflowId=? AND id<=? AND deletedAt IS NULL ORDER BY id DESC LIMIT 200")
    .all(workflowId, Number(failedExecutionId)) as Array<{ id: number | bigint | string; status: unknown; mode: unknown }>;
  // A newer success (any mode) means the failure is already superseded; a streak alert would be false.
  const newerSuccess = db.prepare("SELECT 1 AS found FROM execution_entity WHERE workflowId=? AND id>? AND deletedAt IS NULL AND status='success' LIMIT 1")
    .get(workflowId, Number(failedExecutionId)) !== undefined;
  const lazy: FailureStreakRow[] = rows.map(row => ({ id: String(row.id), status: String(row.status), mode: String(row.mode), fingerprint: null }));
  const fingerprints = new Map<string, string | null>();
  // Getter-backed fingerprints: the pure scan reads stored data only for rows it actually reaches.
  const needs = (row: FailureStreakRow) => ["error", "crashed"].includes(row.status) && ["trigger", "webhook"].includes(row.mode);
  const filled = lazy.map(row => Object.defineProperty({ ...row }, "fingerprint", { enumerable: true, get() {
    if (!needs(row)) return null;
    if (!fingerprints.has(row.id)) fingerprints.set(row.id, failureFingerprintOf(db, workflowId, row.id));
    return fingerprints.get(row.id)!;
  } }));
  const computed = computeFailureStreak(filled, failedExecutionId, threshold);
  const result = newerSuccess ? { ...computed, consecutive: 0, stop: false } : computed;
  return { version: retryFailureStreakProtocol, workflowId, failedExecutionId, threshold, ...result };
}

export function readN8nFailureStreak(workflowId: string, failedExecutionId: string) {
  assertRetryContextIdentity(workflowId, failedExecutionId);
  if (hourlyRetrySameFailureExemptWorkflowIds.includes(workflowId)) throw new Error("retry_failure_streak_exempt_workflow");
  const db = openN8nMetadata();
  try {
    db.exec("PRAGMA query_only=ON; PRAGMA busy_timeout=3000; BEGIN");
    return queryN8nFailureStreak(db, workflowId, failedExecutionId);
  } finally { db.close(); }
}
