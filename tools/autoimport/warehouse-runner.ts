import { warehouseDay } from "../../lib/tmall-warehouse/policy";
import { planTmallWarehouse, runTmallWarehouse, verifyTmallWarehouse } from "../tmall-warehouse-n8n-pipeline";
import { withNeedsHumanAlert } from "./needs-human-alert";

type Event = {
  kind: "source" | "final"; outcome?: "finished" | "needs_human"; errorClass?: string;
  source?: "warehouse_inventory"; status?: "duplicate" | "imported"; stage?: string;
  batchId?: string; rowCount?: number;
};

class Superseded extends Error {}

export async function runWarehouseTask(header: unknown, root: string, executionId: string) {
  const task = typeof header === "string" && JSON.parse(Buffer.from(header, "base64url").toString("utf8"));
  if (!task || task.chain !== "tmall_warehouse" || task.ruleKey !== "tmall-warehouse-daily"
      || task.accountKey !== "tmall-warehouse" || task.browserGroup !== "warehouse"
      || task.scope !== "daily" || JSON.stringify(task.sources) !== '["warehouse_inventory"]' || task.completedSources?.length
      || typeof task.logicalRunId !== "string" || typeof task.attemptId !== "string"
      || executionId !== "autoimport-" + task.logicalRunId + "-" + task.attemptId) {
    throw new Error("INVALID_WAREHOUSE_TASK");
  }

  const identity = { logicalRunId: task.logicalRunId, attemptId: task.attemptId };
  const base = process.env.OPERATIONS_SYSTEM_URL ?? "http://localhost:3000";
  async function post(path: "heartbeat" | "report", event?: Event) {
    const response = await fetch(base + "/api/workflow/autoimport/" + path, {
      method: "POST", redirect: "manual", signal: AbortSignal.timeout(30_000),
      headers: { accept: "application/json", "content-type": "application/json", origin: base },
      body: JSON.stringify({ ...identity, ...event }),
    });
    if (response.status === 409 && (await response.json().catch(() => null))?.upstreamCode === "attempt_not_current") {
      throw new Superseded();
    }
    if (!response.ok) throw new Error("WAREHOUSE_QUEUE_CALL_FAILED");
  }
  const report = withNeedsHumanAlert<Event>(task, event => post("report", event), {});
  const assertCurrent = async () => {
    await post("heartbeat");
    if (task.planDate !== warehouseDay(new Date())) throw new Error("WAREHOUSE_CURRENT_DAY_ONLY");
  };
  const options = { root, executionId, assertCurrent };
  try {
    let receipt;
    try {
      await assertCurrent();
      const plan = await planTmallWarehouse(options);
      if (plan.snapshotDate !== task.planDate) throw new Error("WAREHOUSE_DAY_CHANGED");
      await runTmallWarehouse(plan, options);
      receipt = await verifyTmallWarehouse(plan, options);
      if (receipt.stage !== "completed" || !receipt.batchId) throw new Error("WAREHOUSE_RECEIPT_MISSING");
    } catch (error) {
      if (error instanceof Superseded) throw error;
      await report({ kind: "final", outcome: "needs_human", errorClass: "TMALL_WAREHOUSE_MANUAL_ACTION" });
      return { outcome: "needs_human" };
    }
    await report({ kind: "source", source: "warehouse_inventory", stage: "verified",
      status: receipt.status === "duplicate" ? "duplicate" : "imported",
      batchId: receipt.batchId, rowCount: receipt.rowCount });
    await report({ kind: "final", outcome: "finished" });
    return { outcome: "finished" };
  } catch (error) {
    if (error instanceof Superseded) return { outcome: "abandoned_attempt_not_current" };
    throw error;
  }
}
