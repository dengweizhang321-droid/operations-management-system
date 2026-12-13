import assert from "node:assert/strict";
import test from "node:test";

import { CHAIN_ROUTES } from "../tools/autoimport/scheduler";
import { jdProductsAutoimportRoute, parseJdProductsAutoimportTaskHeaders } from "../tools/autoimport/jd-products-runner";
import { parseTmallDailyAutoimportTaskHeaders } from "../tools/autoimport/tmall-daily-runner";

test("CHAIN_ROUTES: jd_products dispatches to its own autoimport-run route under its own jd-products helper workflow slot", () => {
  const route = CHAIN_ROUTES.jd_products;
  assert.ok(route);
  // Unlike jd_customer_service (shares the "jd" slot), jd_products gets its
  // own slot -- the legacy /jd/plan|run|verify route already runs the exact
  // same business (jd_product_master + SKU/SPU daily) through that slot, so
  // the two chains must not collide while both exist side by side.
  assert.equal(route?.workflowKey, "jd-products");
  assert.equal(route?.route, jdProductsAutoimportRoute);
  assert.equal(route?.route, "/jd-products/autoimport-run");
});

test("CHAIN_ROUTES: jd_products buildHeaders carries every field the runner's header parser requires, comma-joined", () => {
  const route = CHAIN_ROUTES.jd_products!;
  const headers = route.buildHeaders({
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-products-equipment-daily",
    chain: "jd_products",
    accountKey: "jd-yiyong-director",
    planDate: "2026-12-05",
    sources: ["product_master", "sku_daily", "spu_daily"],
    completedSources: [],
    browserGroup: "jd",
  });
  assert.ok(headers);
  assert.equal(headers?.["x-teruisi-autoimport-logical-run-id"], "11111111-1111-1111-1111-111111111111");
  assert.equal(headers?.["x-teruisi-autoimport-attempt-id"], "22222222-2222-2222-2222-222222222222");
  assert.equal(headers?.["x-teruisi-autoimport-rule-key"], "jd-products-equipment-daily");
  assert.equal(headers?.["x-teruisi-autoimport-chain"], "jd_products");
  assert.equal(headers?.["x-teruisi-autoimport-account-key"], "jd-yiyong-director");
  assert.equal(headers?.["x-teruisi-autoimport-plan-date"], "2026-12-05");
  assert.equal(headers?.["x-teruisi-autoimport-sources"], "product_master,sku_daily,spu_daily");
  assert.equal(headers?.["x-teruisi-autoimport-completed-sources"], "");
});

test("CHAIN_ROUTES: jd_products buildHeaders joins only the still-pending sources and the already-completed ones separately", () => {
  const route = CHAIN_ROUTES.jd_products!;
  const headers = route.buildHeaders({
    logicalRunId: "11111111-1111-1111-1111-111111111111",
    attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-products-equipment-daily",
    chain: "jd_products",
    accountKey: "jd-yiyong-director",
    planDate: "2026-12-05",
    sources: ["sku_daily"],
    completedSources: ["product_master", "spu_daily"],
    browserGroup: "jd",
  });
  assert.equal(headers?.["x-teruisi-autoimport-sources"], "sku_daily");
  assert.equal(headers?.["x-teruisi-autoimport-completed-sources"], "product_master,spu_daily");
});

test("CHAIN_ROUTES: jd_logistics, jd_promotion, jd_market and jd_customer_service routes are unchanged by adding jd_products", () => {
  assert.equal(CHAIN_ROUTES.jd_logistics?.workflowKey, "jd-logistics");
  assert.equal(CHAIN_ROUTES.jd_logistics?.route, "/jd-logistics/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_promotion?.workflowKey, "jd-promotion");
  assert.equal(CHAIN_ROUTES.jd_promotion?.route, "/jd-promotion/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_market?.workflowKey, "jd-market");
  assert.equal(CHAIN_ROUTES.jd_market?.route, "/jd-market/autoimport-run");
  assert.equal(CHAIN_ROUTES.jd_customer_service?.workflowKey, "jd");
  assert.equal(CHAIN_ROUTES.jd_customer_service?.route, "/jd/customer-service/autoimport-run");
});

test("CHAIN_ROUTES: only jd_products and tmall_daily forward the task scope, and the runner's parser accepts it", () => {
  const base = {
    logicalRunId: "11111111-1111-1111-1111-111111111111", attemptId: "22222222-2222-2222-2222-222222222222",
    ruleKey: "jd-products-equipment-daily", chain: "jd_products", accountKey: "jd-yiyong-director", planDate: "2026-12-05",
    sources: ["sku_daily"], completedSources: [], browserGroup: "jd",
  };
  const headers = CHAIN_ROUTES.jd_products!.buildHeaders({ ...base, scope: "history" });
  assert.equal(parseJdProductsAutoimportTaskHeaders(headers!)?.scope, "history");
  assert.equal(parseJdProductsAutoimportTaskHeaders(CHAIN_ROUTES.jd_products!.buildHeaders(base)!)?.scope, "daily");
  const tmall = CHAIN_ROUTES.tmall_daily!.buildHeaders({ ...base, chain: "tmall_daily", accountKey: "tmall-yijiu", sources: ["product_daily"], scope: "history" });
  assert.equal(parseTmallDailyAutoimportTaskHeaders(tmall!)?.scope, "history");
});
