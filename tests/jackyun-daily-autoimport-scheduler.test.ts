import assert from "node:assert/strict";
import test from "node:test";

import { CHAIN_ROUTES } from "../tools/autoimport/scheduler";
import { jackyunDailyAutoimportRoute } from "../tools/autoimport/jackyun-daily-runner";

test("CHAIN_ROUTES: jackyun_daily dispatches to /jackyun/autoimport-run under the shared legacy jd slot, 50-minute timeout, no dedicated slot", () => {
  const route = CHAIN_ROUTES.jackyun_daily;
  assert.ok(route);
  // "jackyun", not a free choice: every /jackyun/-prefixed route resolves to
  // workflow "jackyun" via isolatedRequestIdentity regardless of caller
  // intent (tools/tmall-isolated-helper.ts) -- this must match that exactly.
  assert.equal(route?.workflowKey, "jackyun");
  assert.equal(route?.route, jackyunDailyAutoimportRoute);
  assert.equal(route?.route, "/jackyun/autoimport-run");
  const options = route?.runOptions?.({
    logicalRunId: "11111111-1111-1111-1111-111111111111", attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jackyun-daily", chain: "jackyun_daily", accountKey: "jackyun-main", planDate: "2026-12-06",
    sources: ["products", "inventory", "inventory_age", "sales", "combos"], completedSources: [], browserGroup: "jackyun",
  });
  // No `slot` -- unlike tmall_daily, jackyun_daily keeps running under the
  // one shared `legacy` pool slot every jd_* chain also uses (方案.md
  // jackyun-daily-task-queue-20261206 §4 "进 legacy 槽").
  assert.equal(options?.slot, undefined);
  assert.equal(options?.timeoutMs, 50 * 60_000);
});

test("CHAIN_ROUTES: jackyun_daily buildHeaders carries every field the runner's header parser requires, comma-joined", () => {
  const route = CHAIN_ROUTES.jackyun_daily!;
  const headers = route.buildHeaders({
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jackyun-daily",
    chain: "jackyun_daily",
    accountKey: "jackyun-main",
    planDate: "2026-12-06",
    sources: ["products", "inventory", "inventory_age", "sales", "combos"],
    completedSources: [],
    browserGroup: "jackyun",
  });
  assert.ok(headers);
  assert.equal(headers?.["x-teruisi-autoimport-logical-run-id"], "11111111-1111-1111-1111-111111111111");
  assert.equal(headers?.["x-teruisi-autoimport-attempt-id"], "22222222-2222-2222-2222-222222222222");
  assert.equal(headers?.["x-teruisi-autoimport-rule-key"], "jackyun-daily");
  assert.equal(headers?.["x-teruisi-autoimport-chain"], "jackyun_daily");
  assert.equal(headers?.["x-teruisi-autoimport-account-key"], "jackyun-main");
  assert.equal(headers?.["x-teruisi-autoimport-plan-date"], "2026-12-06");
  assert.equal(headers?.["x-teruisi-autoimport-sources"], "products,inventory,inventory_age,sales,combos");
  assert.equal(headers?.["x-teruisi-autoimport-completed-sources"], "");
});

test("CHAIN_ROUTES: jackyun_daily buildHeaders joins only the still-pending sources and the already-completed ones separately", () => {
  const route = CHAIN_ROUTES.jackyun_daily!;
  const headers = route.buildHeaders({
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jackyun-daily",
    chain: "jackyun_daily",
    accountKey: "jackyun-main",
    planDate: "2026-12-06",
    sources: ["sales"],
    completedSources: ["products", "inventory", "inventory_age", "combos"],
    browserGroup: "jackyun",
  });
  assert.equal(headers?.["x-teruisi-autoimport-sources"], "sales");
  assert.equal(headers?.["x-teruisi-autoimport-completed-sources"], "products,inventory,inventory_age,combos");
});

test("CHAIN_ROUTES: jd_logistics, jd_promotion, jd_market, jd_customer_service, jd_products and tmall_daily routes are unchanged by adding jackyun_daily", () => {
  assert.equal(CHAIN_ROUTES.jd_logistics?.workflowKey, "jd-logistics");
  assert.equal(CHAIN_ROUTES.jd_logistics?.route, "/jd-logistics/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_promotion?.workflowKey, "jd-promotion");
  assert.equal(CHAIN_ROUTES.jd_promotion?.route, "/jd-promotion/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_market?.workflowKey, "jd-market");
  assert.equal(CHAIN_ROUTES.jd_market?.route, "/jd-market/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_customer_service?.workflowKey, "jd");
  assert.equal(CHAIN_ROUTES.jd_customer_service?.route, "/jd/customer-service/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_products?.workflowKey, "jd-products");
  assert.equal(CHAIN_ROUTES.jd_products?.route, "/jd-products/autoimport-run");
  assert.equal(CHAIN_ROUTES.tmall_daily?.workflowKey, "tmall");
  assert.equal(CHAIN_ROUTES.tmall_daily?.route, "/tmall/autoimport-run");
});
