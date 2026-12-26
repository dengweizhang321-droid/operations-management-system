import assert from "node:assert/strict";
import fs from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import path from "node:path";
import test from "node:test";

const root = path.resolve(import.meta.dirname, "..");

function loadResolveArrivalEditDate() {
  const source = fs.readFileSync(path.join(root, "app/inventory-plan-arrivals.tsx"), "utf8");
  const match = source.match(/export function resolveArrivalEditDate[\s\S]*?\n\}\n/);
  assert.ok(match, "resolveArrivalEditDate not found");
  const js = stripTypeScriptTypes(match[0].replace(/^export /, ""));
  return new Function(`${js}; return resolveArrivalEditDate;`)() as (params: {
    orderDate: string;
    coveredThrough: string | null;
    lastManualThrough: string | null;
    receivedQuantity: number | null;
    quantityInput: string;
    typed: boolean;
    picked: string | null;
  }) => { through: string; needsDate: boolean; missingReason: "raised" | "no_default" | null };
}

test("T6 resolveArrivalEditDate behavior and UI copy", () => {
  const resolveArrivalEditDate = loadResolveArrivalEditDate();
  const base = {
    orderDate: "2026-12-01",
    coveredThrough: "2026-12-20",
    lastManualThrough: null,
    receivedQuantity: 300,
    quantityInput: "300",
    typed: false,
    picked: null,
  };
  assert.deepEqual(resolveArrivalEditDate(base), { through: "2026-12-20", needsDate: false, missingReason: null });
  assert.deepEqual(resolveArrivalEditDate({ ...base, quantityInput: "200", typed: true }), { through: "2026-12-20", needsDate: false, missingReason: null });
  assert.deepEqual(resolveArrivalEditDate({ ...base, quantityInput: "400", typed: true }), { through: "", needsDate: true, missingReason: "raised" });
  assert.deepEqual(resolveArrivalEditDate({ ...base, quantityInput: "450", typed: true, picked: "2026-12-21" }), { through: "2026-12-21", needsDate: false, missingReason: null });
  assert.deepEqual(resolveArrivalEditDate({ ...base, quantityInput: "100", typed: true, picked: "2026-12-21" }), { through: "2026-12-21", needsDate: false, missingReason: null });
  assert.deepEqual(resolveArrivalEditDate({ ...base, lastManualThrough: "2026-12-21", receivedQuantity: 450, quantityInput: "450", typed: false, picked: null }), { through: "2026-12-21", needsDate: false, missingReason: null });
  assert.deepEqual(resolveArrivalEditDate({ ...base, lastManualThrough: "2026-12-21", receivedQuantity: 450, quantityInput: "480", typed: true, picked: null }), { through: "", needsDate: true, missingReason: "raised" });
  assert.deepEqual(resolveArrivalEditDate({ ...base, coveredThrough: null, quantityInput: "100", typed: false }), { through: "", needsDate: true, missingReason: "no_default" });
  assert.deepEqual(resolveArrivalEditDate({ ...base, receivedQuantity: 0, quantityInput: "", typed: true }), { through: "2026-12-20", needsDate: false, missingReason: null });

  const source = fs.readFileSync(path.join(root, "app/inventory-plan-arrivals.tsx"), "utf8");
  assert.match(source, /今天到的选今天，以前到的选到货那天；分几次到的，选最后一次。/);
  assert.match(source, /填的数比系统认到的多，请选这批货是哪天到的。/);
  assert.match(source, /请选这批货的到货日期。/);
  assert.match(source, /如果是刚才填错了，选原来那天（/);
  assert.match(source, /货到了不用急着填，仓库入库后系统会自己记。/);
  assert.doesNotMatch(source, /按今天算：今天到的货已经算在这个数里/);
  assert.match(source, /抵 \$\{monthDay\(through\)\} 填的数/);
  assert.match(source, /setPicked\(null\)/);
});

test("14.2 page-data-tools keeps only 4 unseenArrival fields and stays below 40k chars for 20 full rows", () => {
  const pageDataTools = fs.readFileSync(path.join(root, "lib/ai/page-data-tools.ts"), "utf8");
  const match = pageDataTools.match(/boundedRecords\(result\.items,\s*pageInput\.pageSize,\s*(\[[^\]]+\])/);
  assert.ok(match, "guangdong boundedRecords whitelist not found");
  const whitelist = JSON.parse(match[1]) as string[];
  for (const required of [
    "unseenArrivalQuantity",
    "unseenArrivalStatus",
    "unseenArrivalPlainNote",
    "unseenArrivalGroupNote",
  ]) {
    assert.ok(whitelist.includes(required), `page-data-tools missing ${required}`);
  }
  assert.ok(!whitelist.includes("unseenArrivalShortNote"), "unused unseenArrivalShortNote must be removed");
  assert.ok(!whitelist.includes("unseenArrivalFullNote"), "unused unseenArrivalFullNote must be removed");

  // Realistic full 20 rows where every whitelisted field is populated (including unseen arrival notes)
  const rows = Array.from({ length: 20 }, (_, i) =>
    Object.fromEntries(whitelist.map((key) => {
      if (key.includes("Quantity") || key.includes("Days")) return [key, 999];
      if (key === "replenished" || key === "replenishmentReleased") return [key, false];
      if (key === "unseenArrivalPlainNote") return [key, "12-20 填了到货 300 件，过了 3 天库存仍没加上，已不算在途，先核对再补货"];
      if (key === "unseenArrivalGroupNote") return [key, "12-20 填了 300 件，可用还是 100，先核对再补货"];
      if (key === "riskReason" || key === "replenishmentRemainingReason") return [key, "销售周转不超过生产周期；库存快照待更新"];
      if (key === "productCode") return [key, `ZG-DEMO-${String(i).padStart(2, "0")}`];
      if (key === "productName") return [key, `志高商用不锈钢切肉机标准款 ${i}`];
      if (key === "unseenArrivalStatus") return [key, "overdue"];
      return [key, `值${i}`];
    })),
  );
  const serialized = JSON.stringify({ page: "inventory.guangdong", items: rows });
  assert.ok(serialized.length < 40_000, `expected < 40000 chars, got ${serialized.length}`);
});

test("14.2 frontend surfaces display unseen arrival notices without touching suggestionNote", () => {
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
  assert.ok(invView.includes("unseenArrival: item.unseenArrival ?? null"));

  const aiCard = fs.readFileSync(path.join(root, "app/ai-pi-business-actions.tsx"), "utf8");
  assert.ok(aiCard.includes("unseenArrivalNote"));
  assert.ok(aiCard.includes("到货未入库提醒"));

  const planArrivals = fs.readFileSync(path.join(root, "lib/inventory/plan-arrivals.ts"), "utf8");
  assert.ok(planArrivals.includes('"manual_offset"'));
});
