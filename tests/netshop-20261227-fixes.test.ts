import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { getModuleEntryView, getModuleSubNavItems } from "../app/shell/navigation-catalog";
import { netshopViews } from "../app/netshop/shared/navigation";
import { validatePanoramaQuery } from "../app/netshop/panorama/contract";
import { decodePromotionInsightsForQuery } from "../lib/netshop/promotion-insights-decode";

test("shop module defaults entry and subnav order to 网店总览 (outlets) while keeping existing URL contract", () => {
  assert.equal(getModuleEntryView("shop"), "outlets");
  assert.deepEqual(netshopViews, ["outlets", "analysis", "platforms", "products", "promotion"]);
  assert.deepEqual(
    getModuleSubNavItems("shop").map((item) => [item.view, item.label]),
    [
      ["outlets", "网店总览"],
      ["analysis", "店铺分析"],
      ["platforms", "平台对比"],
      ["products", "商品表现"],
      ["promotion", "推广分析"],
    ],
  );
});

test("store panorama query validator accepts purePlatform=0|1 and rejects unknown values", () => {
  const base = {
    platform: "京东",
    outlet: "京东\u001f志高切肉机旗舰店",
    dimension: "spu",
    startDate: "2026-12-01",
    endDate: "2026-12-25",
    periodKind: "custom",
  };
  assert.equal(validatePanoramaQuery(new URLSearchParams({ ...base, purePlatform: "1" })).tableScope.grain, "day");
  assert.equal(validatePanoramaQuery(new URLSearchParams({ ...base, purePlatform: "0" })).tableScope.grain, "day");
  assert.throws(() => validatePanoramaQuery(new URLSearchParams({ ...base, purePlatform: "invalid" })));
});

test("Tmall promotion decoder accepts tmall_gross_amount/tmall_gross_transactions fallback and rejects it on JD", async () => {
  const raw = JSON.parse(
    await readFile("tests/fixtures/netshop-m6-home/final-signed-916/signed-a-spu-list-response.json", "utf8"),
  );
  const query = new URLSearchParams({
    platform: "天猫",
    outlet: "天猫\u001f合成平台店00",
    dimension: "spu",
    startDate: "2026-09-01",
    endDate: "2026-09-07",
    periodKind: "custom",
    page: String(raw.sections.pagination.page),
    pageSize: String(raw.sections.pagination.pageSize),
  });
  const owningRev = raw.context.sourceRevisions[0].revision as string;
  // Original net attribution decodes cleanly
  assert.equal(
    decodePromotionInsightsForQuery(raw, query, owningRev).sections.attribution.amountDefinition,
    "tmall_net_amount",
  );
  // Gross attribution fallback decodes cleanly on Tmall
  const grossPayload = structuredClone(raw);
  grossPayload.sections.attribution.amountDefinition = "tmall_gross_amount";
  grossPayload.sections.attribution.orderDefinition = "tmall_gross_transactions";
  const decodedGross = decodePromotionInsightsForQuery(grossPayload, query, owningRev);
  assert.equal(decodedGross.sections.attribution.amountDefinition, "tmall_gross_amount");
  assert.equal(decodedGross.sections.attribution.orderDefinition, "tmall_gross_transactions");

  // Unknown attribution enum still fails closed
  const forged = structuredClone(raw);
  forged.sections.attribution.amountDefinition = "forged_amount";
  assert.throws(() => decodePromotionInsightsForQuery(forged, query, owningRev));
});
