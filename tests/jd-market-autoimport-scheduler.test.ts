import assert from "node:assert/strict";
import test from "node:test";

import { CHAIN_ROUTES } from "../tools/autoimport/scheduler";
import { jdMarketAutoimportRoute } from "../tools/autoimport/jd-market-runner";

test("CHAIN_ROUTES: jd_market dispatches to its own autoimport-run route under the jd-market helper workflow slot", () => {
  const route = CHAIN_ROUTES.jd_market;
  assert.ok(route);
  assert.equal(route?.workflowKey, "jd-market");
  assert.equal(route?.route, jdMarketAutoimportRoute);
  assert.equal(route?.route, "/jd-market/autoimport-run");
});

test("CHAIN_ROUTES: jd_market buildHeaders carries every field the runner's header parser requires, comma-joined", () => {
  const route = CHAIN_ROUTES.jd_market!;
  const headers = route.buildHeaders({
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-market-ranking-daily",
    chain: "jd_market",
    accountKey: "jd-cuizhiwang-dengweizhang",
    planDate: "2026-12-04",
    sources: ["commercial_water_purifier", "commercial_cooking_machine"],
    completedSources: ["commercial_meat_cutter"],
    browserGroup: "jd",
  });
  assert.ok(headers);
  assert.equal(headers?.["x-teruisi-autoimport-logical-run-id"], "11111111-1111-1111-1111-111111111111");
  assert.equal(headers?.["x-teruisi-autoimport-attempt-id"], "22222222-2222-2222-2222-222222222222");
  assert.equal(headers?.["x-teruisi-autoimport-rule-key"], "jd-market-ranking-daily");
  assert.equal(headers?.["x-teruisi-autoimport-chain"], "jd_market");
  assert.equal(headers?.["x-teruisi-autoimport-account-key"], "jd-cuizhiwang-dengweizhang");
  assert.equal(headers?.["x-teruisi-autoimport-plan-date"], "2026-12-04");
  assert.equal(headers?.["x-teruisi-autoimport-sources"], "commercial_water_purifier,commercial_cooking_machine");
  assert.equal(headers?.["x-teruisi-autoimport-completed-sources"], "commercial_meat_cutter");
});

test("CHAIN_ROUTES: jd_logistics and jd_promotion routes are unchanged by adding jd_market", () => {
  assert.equal(CHAIN_ROUTES.jd_logistics?.workflowKey, "jd-logistics");
  assert.equal(CHAIN_ROUTES.jd_logistics?.route, "/jd-logistics/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_promotion?.workflowKey, "jd-promotion");
  assert.equal(CHAIN_ROUTES.jd_promotion?.route, "/jd-promotion/autoimport-run");
});
