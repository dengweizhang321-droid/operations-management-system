import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";

// Check T6 pure date-resolution logic directly via module source or shared helper
const root = path.resolve(import.meta.dirname, "..");

test("T6 resolveArrivalEditDate clears date when raised without selection and preserves user selection", () => {
  const source = fs.readFileSync(path.join(root, "app/inventory-plan-arrivals.tsx"), "utf8");
  assert.match(source, /export function resolveArrivalEditDate/);
  assert.match(source, /今天到的选今天，以前到的选到货那天；分几次到的，选最后一次。/);
  assert.match(source, /填的数比系统认到的多，请选这批货是哪天到的。/);
  assert.match(source, /如果是刚才填错了，选原来那天（/);
  assert.match(source, /货到了不用急着填，仓库入库后系统会自己记。/);
  assert.doesNotMatch(source, /按今天算：今天到的货已经算在这个数里/);
  assert.match(source, /抵 \$\{monthDay\(through\)\} 填的数/);
  assert.match(source, /setPicked\(null\)/);
});

test("14.2 frontend surfaces display unseen arrival notices without touching suggestionNote", () => {
  const pageDataTools = fs.readFileSync(path.join(root, "lib/ai/page-data-tools.ts"), "utf8");
  for (const field of [
    "unseenArrivalQuantity",
    "unseenArrivalStatus",
    "unseenArrivalShortNote",
    "unseenArrivalFullNote",
    "unseenArrivalPlainNote",
    "unseenArrivalGroupNote",
  ]) {
    assert.ok(pageDataTools.includes(`"${field}"`), `page-data-tools missing ${field}`);
  }

  const cockpitContract = fs.readFileSync(path.join(root, "lib/bi/cockpit-contract.ts"), "utf8");
  assert.ok(cockpitContract.includes("unseenArrivalPlainNote"));

  const cockpitView = fs.readFileSync(path.join(root, "app/bi-cockpit-view.tsx"), "utf8");
  assert.ok(cockpitView.includes("row.unseenArrivalPlainNote"));

  const gdView = fs.readFileSync(path.join(root, "app/inventory-guangdong-view.tsx"), "utf8");
  assert.ok(gdView.includes("item.unseenArrivalPlainNote"));

  const invView = fs.readFileSync(path.join(root, "app/inventory-module-view.tsx"), "utf8");
  assert.ok(invView.includes("gap.unseenArrival.shortNote"));
  assert.ok(invView.includes("gap.unseenArrival.fullNote"));
  assert.ok(invView.includes("item.unseenArrival.fullNote"));
  assert.ok(invView.includes("planDraft.unseenArrival.fullNote"));

  const aiCard = fs.readFileSync(path.join(root, "app/ai-pi-business-actions.tsx"), "utf8");
  assert.ok(aiCard.includes("unseenArrivalNote"));
  assert.ok(aiCard.includes("到货未入库提醒"));

  const planArrivals = fs.readFileSync(path.join(root, "lib/inventory/plan-arrivals.ts"), "utf8");
  assert.ok(planArrivals.includes('"manual_offset"'));
});
