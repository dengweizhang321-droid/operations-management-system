import assert from "node:assert/strict";
import test from "node:test";

import { refreshPlanArrivals } from "../lib/inventory/plan-arrivals";

const principal = { email: "admin@example.invalid", displayName: "Admin", role: "admin", scope: null } as never;

test("refreshPlanArrivals follows the cursor", async () => {
  const sent: unknown[] = [];
  const cursors = ["P-2", null];
  await refreshPlanArrivals(principal, {
    requestJson: (async (_principal: unknown, input: { payload?: unknown }) => {
      sent.push(input.payload);
      return { status: 200, data: { nextCursor: cursors.shift() }, replayed: false, revision: "" };
    }) as never,
  });
  assert.deepEqual(sent, [
    { action: "recalculate", scope: "all" },
    { action: "recalculate", scope: "all", cursor: "P-2" },
  ]);
});

test("refreshPlanArrivals never fails the import that called it", async () => {
  const warn = console.warn;
  console.warn = () => undefined;
  try {
    await refreshPlanArrivals(principal, {
      requestJson: (async () => { throw new Error("库存正在导入"); }) as never,
    });
  } finally {
    console.warn = warn;
  }
});
