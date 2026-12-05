import assert from "node:assert/strict";
import test from "node:test";

import { CHAIN_ROUTES } from "../tools/autoimport/scheduler";
import { jdCustomerServiceAutoimportRoute } from "../tools/autoimport/jd-customer-service-runner";
import { customerServiceStoreHeader } from "../lib/jd/customer-service-stores";

test("CHAIN_ROUTES: jd_customer_service dispatches to its own autoimport-run route under the shared jd helper workflow slot", () => {
  const route = CHAIN_ROUTES.jd_customer_service;
  assert.ok(route);
  // Unlike jd_market/jd_promotion/jd_logistics, jd_customer_service shares
  // the "jd" helper workflow slot with the legacy /jd/customer-service/
  // plan|run|verify routes (isolatedRequestIdentity maps every "/jd/" prefix
  // to workflow "jd") -- it does not get its own slot.
  assert.equal(route?.workflowKey, "jd");
  assert.equal(route?.route, jdCustomerServiceAutoimportRoute);
  assert.equal(route?.route, "/jd/customer-service/autoimport-run");
});

test("CHAIN_ROUTES: jd_customer_service buildHeaders carries every field the runner's header parser requires, plus the customer-service store header", () => {
  const route = CHAIN_ROUTES.jd_customer_service!;
  const headers = route.buildHeaders({
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-cs-equipment-daily",
    chain: "jd_customer_service",
    accountKey: "jd-yiyong-director",
    planDate: "2026-12-05",
    sources: ["rolling_window"],
    completedSources: [],
    browserGroup: "jd",
  });
  assert.ok(headers);
  assert.equal(headers?.["x-teruisi-autoimport-logical-run-id"], "11111111-1111-1111-1111-111111111111");
  assert.equal(headers?.["x-teruisi-autoimport-attempt-id"], "22222222-2222-2222-2222-222222222222");
  assert.equal(headers?.["x-teruisi-autoimport-rule-key"], "jd-cs-equipment-daily");
  assert.equal(headers?.["x-teruisi-autoimport-chain"], "jd_customer_service");
  assert.equal(headers?.["x-teruisi-autoimport-account-key"], "jd-yiyong-director");
  assert.equal(headers?.["x-teruisi-autoimport-plan-date"], "2026-12-05");
  assert.equal(headers?.["x-teruisi-autoimport-sources"], "rolling_window");
  assert.equal(headers?.["x-teruisi-autoimport-completed-sources"], "");
  // The worker's own /coordination/claim handler (tools/tmall-sycm-cookie-
  // pipeline.ts) reads this header off a real n8n /jd/customer-service/plan
  // call to set claimedJdCustomerServiceStoreKey; the scheduler's internal
  // claim must carry the exact same header so that worker-side state is set
  // identically for an autoimport-dispatched claim.
  assert.equal(headers?.[customerServiceStoreHeader], "jd-yiyong-director");
});

test("CHAIN_ROUTES: jd_logistics, jd_promotion and jd_market routes are unchanged by adding jd_customer_service", () => {
  assert.equal(CHAIN_ROUTES.jd_logistics?.workflowKey, "jd-logistics");
  assert.equal(CHAIN_ROUTES.jd_logistics?.route, "/jd-logistics/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_promotion?.workflowKey, "jd-promotion");
  assert.equal(CHAIN_ROUTES.jd_promotion?.route, "/jd-promotion/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_market?.workflowKey, "jd-market");
  assert.equal(CHAIN_ROUTES.jd_market?.route, "/jd-market/autoimport-run");
});
