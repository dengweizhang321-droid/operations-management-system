import assert from "node:assert/strict";
import test from "node:test";

import { jdszReadyDates } from "../tools/jdsz-shop-insights-export";
import { jdCsManagerImportPlan } from "../tools/jd-cs-manager-export";

test("商智 validEndDay 之后的日期不取；请求里没有 validEndDay 时保持全部日期", () => {
  const body = { filters: { validEndDay: { value: "2026-12-20", operator: "eq" } } };
  assert.deepEqual(jdszReadyDates(["2026-12-19", "2026-12-20", "2026-12-21"], body), ["2026-12-19", "2026-12-20"]);
  assert.deepEqual(jdszReadyDates(["2026-12-21"], body), []);
  assert.deepEqual(jdszReadyDates(["2026-12-21"], {}), ["2026-12-21"]);
  assert.deepEqual(jdszReadyDates(["2026-12-21"], null), ["2026-12-21"]);
});

test("客服管家先导入两张订单表，接待数据（覆盖判断依据）最后导入", () => {
  const plan = jdCsManagerImportPlan("店", "2026-12-20_2026-12-20", { promotedRows: [], recommendedRows: [], receptionRows: [] });
  assert.deepEqual(plan.map((step) => step.source), ["jd_cs_promoted_orders", "jd_cs_recommended_orders", "jd_cs_reception"]);
  assert.deepEqual(plan.map((step) => step.skipWhenEmpty), [true, true, false]);
});
