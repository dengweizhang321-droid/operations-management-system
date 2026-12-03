import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { isModuleViewKey, type ModuleKey } from "../app/shell/navigation-catalog";
import { serializeShellLocation } from "../app/shell/navigation-contract";
import { defaultShopLocationContext } from "../app/shell/shop-context";
import { netshopOutletKey } from "../lib/netshop/query-contract";

const source = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

test("every BI cockpit cross-module action explicitly binds a legal sub-view", async () => {
  const bi = await source("../app/bi-cockpit-view.tsx");

  // Every action(...) call must pass an explicit view argument (no implicit fallback to defaultView).
  const calls = [...bi.matchAll(/\baction\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*(?:,\s*"([^"]+)")?/g)];
  assert.ok(calls.length >= 10, `expected at least 10 BI sub-view actions, got ${calls.length}`);

  for (const [, mod, label, view] of calls) {
    assert.ok(view, `BI action "${label}" -> module "${mod}" must explicitly specify a sub-view`);
    assert.equal(
      isModuleViewKey(mod as ModuleKey, view),
      true,
      `BI action "${label}" targets invalid view "${view}" on module "${mod}"`,
    );
  }

  // Key sub-section targets verified against business semantics:
  assert.match(bi, /action\("sales",\s*"查看店铺经营",\s*"channel",\s*\{\s*salesChannelDimension:\s*"shop"\s*\}\)/);
  assert.match(bi, /action\("sales",\s*"查看品类分析",\s*"category"\)/);
  assert.match(bi, /action\("sales",\s*"目标进度情况",\s*"targets"/);
  assert.match(bi, /action\("workflow",\s*"进入新品上架",\s*"launch"/);
  assert.match(bi, /action\("workflow",\s*"进入工作计划",\s*"plan"/);
  assert.match(bi, /action\("inventory",\s*"库龄分析",\s*"age"/);
  assert.match(bi, /action\("inventory",\s*"滞销清理",\s*"stale"/);
  assert.match(bi, /action\("inventory",\s*"进入广东仓监控",\s*"guangdong"\)/);
  assert.match(bi, /action\("shop",\s*"进入店铺分析",\s*"analysis"/);
  assert.match(bi, /action\("shop",\s*"商品表现",\s*"products"/);
  assert.match(bi, /action\("shop",\s*"推广分析",\s*"promotion"/);
});

test("BI section outline anchors match all eight cockpit cards 1-to-1", async () => {
  const bi = await source("../app/bi-cockpit-view.tsx");
  const expectedIds = [
    "bi-sec-goals",
    "bi-sec-ops",
    "bi-sec-sales",
    "bi-sec-shops",
    "bi-sec-categories",
    "bi-sec-inventory",
    "bi-sec-guangdong",
    "bi-sec-flow",
  ];
  for (const id of expectedIds) {
    assert.match(bi, new RegExp(`\\{\\s*id:\\s*"${id}"`), `outline missing ${id}`);
    assert.match(bi, new RegExp(`<Card\\s+id="${id}"`), `Card missing id="${id}"`);
  }
});

test("shell navigation carries BI shop scope and sales channel dimension intent cleanly", async () => {
  const [page, sales] = await Promise.all([
    source("../app/page.tsx"),
    source("../app/sales-module-view.tsx"),
  ]);

  assert.match(page, /salesChannelDimension\?: "shop" \| "channel" \| "platform"/);
  assert.match(page, /setSalesChannelIntent/);
  assert.match(sales, /channelDimensionIntent/);

  const shopUrl = serializeShellLocation(
    {
      module: "shop",
      view: "analysis",
      period: { kind: "current_month" },
      shop: {
        ...defaultShopLocationContext,
        platforms: ["京东"],
        outlets: [netshopOutletKey("京东", "志高京东自营旗舰店")],
      },
    },
    "/",
  );
  assert.match(shopUrl, /^\/*\?module=shop&shopPlatform=%E4%BA%AC%E4%B8%9C&shopOutlet=/);
});
