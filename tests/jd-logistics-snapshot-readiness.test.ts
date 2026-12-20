import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test from "node:test";
import { chromium, type Page } from "playwright-core";
import { assertLogisticsFullScope, confirmLogisticsSourceReadiness, confirmRealtimeInventoryCount, describeScopeChange, settleLogisticsScope, type RealtimeCountRecord } from "../tools/jd-logistics-export";
import type { JdLogisticsExportOptions } from "../lib/jd/logistics-policy";

const chrome = process.env.CHROME_PATH ?? "C:/Program Files/Google/Chrome/Application/chrome.exe";
const scope = { sourceKind: "inventory_snapshot", businessUnitCode: "EBU4418046540089", rangeStart: "2026-10-16", rangeEnd: "2026-10-17" } as JdLogisticsExportOptions;
const controls = [{ label: "仓库状态", values: ["全部"], checked: false }, { label: "SKU", values: [""], checked: false }];
const form = '<div class="el-form-item"><label class="el-form-item__label">仓库状态</label><input value="全部"></div><div class="el-form-item"><label class="el-form-item__label">SKU</label><input value=""></div>';

test("snapshot exports ignore the rendered list count while retaining complete scope and other-source readiness", { skip: !existsSync(chrome), timeout: 15000 }, async t => {
  const browser = await chromium.launch({ executablePath: chrome, headless: true, args: ["--disable-background-networking"] });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  await context.route("**/*", route => route.abort());
  const page = await context.newPage();
  let waits = 0;
  const clock = { waitForTimeout: async () => { waits++; } } as unknown as Page;
  const hash = assertLogisticsFullScope(controls, scope);

  await t.test("a late default 600 count does not block the all-warehouse 900 export", async () => {
    await page.setContent(form + '<div id="count">共900条</div>');
    // Reproduce the stale response changing only the list, after scope setup.
    await page.locator("#count").evaluate(element => { element.textContent = "共600条"; });
    await confirmLogisticsSourceReadiness(clock, page, scope, 900, hash);
    assert.equal(await page.locator("#count").innerText(), "共600条");
    assert.equal(waits, 0);
  });
  await t.test("missing pagination is not a snapshot export prerequisite", async () => {
    await page.setContent(form);
    await confirmLogisticsSourceReadiness(clock, page, scope, 900, hash);
    assert.equal(waits, 0);
  });
  await t.test("retained SKU and warehouse subset still refuse export", async () => {
    for (const selector of [".el-form-item:nth-child(1) input", ".el-form-item:nth-child(2) input"]) {
      await page.setContent(form + "共600条");
      await page.locator(selector).fill("subset");
      await assert.rejects(confirmLogisticsSourceReadiness(clock, page, scope, 900, hash), /PARTIAL_SCOPE_FILTER/);
    }
  });
  await t.test("even an otherwise valid changed scope fingerprint refuses export", async () => {
    await page.setContent(form + '<div class="el-form-item"><label class="el-form-item__label">商品品类</label><input value=""></div>');
    await assert.rejects(confirmLogisticsSourceReadiness(clock, page, scope, 900, hash), /SOURCE_SCOPE_CHANGED/);
  });
  await t.test("other sources still require two matching counts and reject stale counts", async () => {
    for (const sourceKind of ["realtime_inventory", "flow", "shop_products"] as const) {
      const options = { ...scope, sourceKind };
      const activeControls = sourceKind === "shop_products" ? [...controls, { label: "商品状态", values: ["启用"], checked: false }] : controls;
      const activeForm = form + (sourceKind === "shop_products" ? '<div class="el-form-item"><label class="el-form-item__label">商品状态</label><input value="启用"></div>' : "");
      const activeHash = assertLogisticsFullScope(activeControls, options);
      await page.setContent(activeForm + "共600条"); waits = 0;
      await assert.rejects(confirmLogisticsSourceReadiness(clock, page, options, 900, activeHash), /SOURCE_COUNT_UNSTABLE/);
      assert.equal(waits, 60);
      await page.setContent(activeForm + "共900条"); waits = 0;
      await confirmLogisticsSourceReadiness(clock, page, options, 900, activeHash);
      assert.equal(waits, 1);
    }
  });
  await t.test("slow Vue count render settling within 15s (60 polls) succeeds instead of false unstable error", async () => {
    const options = { ...scope, sourceKind: "realtime_inventory" as const };
    const activeHash = assertLogisticsFullScope(controls, options);
    await page.setContent(form + '<div id="count">共600条</div>');
    let ticks = 0;
    const delayedClock = {
      waitForTimeout: async () => {
        ticks++;
        if (ticks === 35) await page.locator("#count").evaluate(el => { el.textContent = "共900条"; });
      },
    } as unknown as Page;
    await confirmLogisticsSourceReadiness(delayedClock, page, options, 900, activeHash);
    assert.equal(ticks, 36);
  });
});

test("realtime inventory queries once more on a count mismatch, then leaves the gate to the downloaded file", { skip: !existsSync(chrome), timeout: 30000 }, async t => {
  const browser = await chromium.launch({ executablePath: chrome, headless: true, args: ["--disable-background-networking"] });
  t.after(() => browser.close());
  const context = await browser.newContext({ serviceWorkers: "block" });
  await context.route("**/*", route => route.abort());
  const page = await context.newPage();
  const clock = { waitForTimeout: async () => undefined } as unknown as Page;
  const options = { ...scope, sourceKind: "realtime_inventory" as const };
  const before = { hash: assertLogisticsFullScope(controls, options), controls };
  const evidence = (total: number) => ({ requestHash: "hash", total, observedAt: "2026-12-13T01:33:00.000Z" });
  const run = async (shown: string, onRequery: () => Promise<ReturnType<typeof evidence>>, scopeForm = form) => {
    await page.setContent(`${scopeForm}<div id="count">${shown}</div>`);
    const records: RealtimeCountRecord[] = []; let requeries = 0, rescopes = 0;
    const result = confirmRealtimeInventoryCount({ page: clock, surface: page, options, scope: before, first: evidence(435),
      rescope: async () => { rescopes++; return settleLogisticsScope(page, options, async () => undefined); },
      requery: async () => { requeries++; return onRequery(); }, record: async value => { records.push(structuredClone(value)); } });
    return { result, records, requeries: () => requeries, rescopes: () => rescopes };
  };
  const show = (text: string) => page.locator("#count").evaluate((element, value) => { element.textContent = value; }, text);

  await t.test("a matching count neither queries again nor writes a record", async () => {
    const { result, records, requeries } = await run("共435条", async () => evidence(1));
    assert.equal((await result).evidence.total, 435); assert.equal(requeries(), 0); assert.deepEqual(records, []);
  });
  await t.test("a count that settles after the second query uses the second total", async () => {
    const { result, records, requeries } = await run("共30条", async () => { await show("共436条"); return evidence(436); });
    assert.equal((await result).evidence.total, 436); assert.equal(requeries(), 1);
    assert.deepEqual(records.map(value => value.outcome), ["requerying", "matched_after_requery"]);
    assert.deepEqual(records[1].checks.map(({ apiTotal, displayed }) => ({ apiTotal, displayed })), [{ apiTotal: 435, displayed: [30] }]);
  });
  await t.test("a persistent mismatch proceeds after exactly one more query and records both sides", async () => {
    const { result, records, requeries } = await run("共30条 共40条", async () => { await show(""); return evidence(436); });
    assert.equal((await result).evidence.total, 436); assert.equal(requeries(), 1);
    assert.equal(records[1].outcome, "download_row_count_gate");
    assert.deepEqual(records[1].checks.map(({ apiTotal, displayed }) => ({ apiTotal, displayed })),
      [{ apiTotal: 435, displayed: [30, 40] }, { apiTotal: 436, displayed: [] }]);
  });
  await t.test("a failed second query or a changed filter still stops before export", async () => {
    const failed = await run("共30条", async () => { throw new Error("JD_LOGISTICS_JH_FRESH_QUERY_UNPROVEN"); });
    await assert.rejects(failed.result, /JH_FRESH_QUERY_UNPROVEN/);
    assert.deepEqual(failed.records.map(value => value.outcome), ["requerying"]);
    const filtered = await run("共30条", async () => { await page.locator(".el-form-item:nth-child(2) input").fill("subset"); return evidence(435); });
    await assert.rejects(filtered.result, /PARTIAL_SCOPE_FILTER/);
    const changed = await run("共30条", async () => {
      await page.locator("#count").evaluate(element => element.insertAdjacentHTML("beforebegin", '<div class="el-form-item"><label class="el-form-item__label">商品品类</label><input value=""></div>'));
      return evidence(435);
    });
    await assert.rejects(changed.result, /SOURCE_SCOPE_CHANGED/);
    assert.equal(changed.records.at(-1)!.outcome, "scope_changed_again");
  });
  await t.test("a form that filled in late is set and queried again once, and names what changed", async () => {
    const late = form + '<div class="el-form-item"><label class="el-form-item__label">事业部</label><input value="EBU4418046540089"></div>';
    const { result, records, requeries, rescopes } = await run("共435条", async () => evidence(435), late); // 2026-12-20 22:10
    const confirmed = await result;
    assert.notEqual(confirmed.scopeHash, before.hash); assert.deepEqual([requeries(), rescopes()], [1, 1]);
    assert.deepEqual(records.map(value => value.outcome), ["requerying", "matched_after_requery"]);
    assert.deepEqual(records[0].checks[0].scopeChanges, [{ label: "事业部", before: "没有这一项", after: "有值" }]);
    assert.equal(JSON.stringify(records).includes("EBU4418046540089"), false);
    const narrowed = await run("共435条", async () => evidence(435), form.replace('value=""', 'value="subset"'));
    await assert.rejects(narrowed.result, /PARTIAL_SCOPE_FILTER/); assert.equal(narrowed.requeries(), 0);
  });
  await t.test("the scope compared with later is one read twice in a row", async () => {
    await page.setContent(form); let waits = 0;
    const settled = await settleLogisticsScope(page, options, async () => {
      if (++waits === 1) await page.locator(".el-form-item:nth-child(2) input").fill("全部");
    });
    assert.deepEqual([waits, settled.controls[1].values], [2, ["全部"]]);
    let flip = false;
    await assert.rejects(settleLogisticsScope(page, options, async () => { flip = !flip; await page.locator(".el-form-item:nth-child(2) input").fill(flip ? "" : "全部"); }), /SOURCE_SCOPE_CHANGED/);
    assert.deepEqual(describeScopeChange(controls, controls.map(item => ({ ...item, values: ["全部"] }))), [{ label: "SKU", before: "空", after: "全部" }]);
  });
  await t.test("other sources cannot use this path", async () => {
    await assert.rejects(confirmRealtimeInventoryCount({ page: clock, surface: page, options: { ...options, sourceKind: "flow" }, scope: before, rescope: async () => before,
      first: evidence(435), requery: async () => evidence(435), record: async () => undefined }), /JH_SOURCE_INVALID/);
  });
});
