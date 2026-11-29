import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { build } from "esbuild";
import { chromium } from "playwright-core";
import { formatSalesOutletFallbackLabel } from "../app/sales-filter-bar";

const chromePath = process.env.CHROME_PATH ?? "C:/Program Files/Google/Chrome/Application/chrome.exe";

test("formatSalesOutletFallbackLabel 格式化复合店铺键，不暴露控制字符", () => {
  assert.equal(formatSalesOutletFallbackLabel("京东\u001f旗舰店"), "京东 · 旗舰店");
  assert.equal(formatSalesOutletFallbackLabel("未分类\u001f线下店"), "线下店");
  assert.equal(formatSalesOutletFallbackLabel("普通文本"), "普通文本");
});

test("销售分析筛选修复：核心区不产生整屏空白、core 不清空下拉选项、点击菜单头不误关、空筛选文案准确且品类页切筛选回第1页", {
  skip: !existsSync(chromePath), timeout: 60_000,
}, async () => {
  const root = fileURLToPath(new URL("../", import.meta.url));
  const [salesBundle, categoryBundle, globalsCss, layoutCss, sharedCss] = await Promise.all([
    build({
      stdin: {
        contents: `import { createRoot } from 'react-dom/client';
          import SalesView from './app/sales-module-view';
          const user = { email: 'tester@example.test', displayName: 'Tester', role: 'admin', scopeRestricted: false };
          createRoot(document.getElementById('root')).render(
            <div className="app-shell"><div className="content"><div className="module-stage">
              <SalesView range="自定义" customStartDate="2026-09-01" customEndDate="2026-09-30"
                currentUser={user} moduleView="overview" onModuleViewChange={() => {}} />
            </div></div></div>
          );`,
        loader: "tsx", resolveDir: root,
      },
      bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
      loader: { ".css": "empty" },
      define: { "process.env.NODE_ENV": '"test"' },
    }),
    build({
      stdin: {
        contents: `import React, { useState } from 'react';
          import { createRoot } from 'react-dom/client';
          import SalesCategoryView from './app/sales-category-view';
          function Harness() {
            const [filters, setFilters] = useState({ platforms: [], outletKeys: [], categories: [], channels: [], productQuery: '' });
            window.__setCategoryFilters = setFilters;
            return <SalesCategoryView identity={{ email: 'tester@example.test', role: 'admin' }}
              startDate="2026-09-01" endDate="2026-09-30" filters={filters} onFiltersChange={setFilters} />;
          }
          createRoot(document.getElementById('root')).render(<Harness />);`,
        loader: "tsx", resolveDir: root,
      },
      bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
      loader: { ".css": "empty" },
      define: { "process.env.NODE_ENV": '"test"' },
    }),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
    readFile(new URL("../app/styles/layout-overhaul.css", import.meta.url), "utf8"),
    readFile(new URL("../app/styles/shared-theme.css", import.meta.url), "utf8"),
  ]);

  const coreFixture = JSON.parse(await readFile(new URL("../docs/performance/sales/fixtures/core.json", import.meta.url), "utf8"));
  const fullFixture = JSON.parse(await readFile(new URL("../docs/performance/sales/fixtures/full.json", import.meta.url), "utf8"));
  const categoryFixture = JSON.parse(await readFile(new URL("../docs/performance/sales/fixtures/category.json", import.meta.url), "utf8"));

  fullFixture.filterOptions = {
    platforms: ["京东", "天猫"],
    shops: [
      { key: "京东\u001f旗舰店", name: "旗舰店", platform: "京东" },
      { key: "天猫\u001f专卖店", name: "专卖店", platform: "天猫" },
    ],
    categories: ["商用净水", "开水器"],
  };
  coreFixture.filterOptions = { platforms: [], shops: [], categories: [] };

  const browser = await chromium.launch({ executablePath: chromePath, headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
    const errors: string[] = [];
    page.on("pageerror", (error) => errors.push(error.message));
    await page.route("**/*", (route) => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
    await page.goto("https://sales-filter-fixture.invalid/?module=sales");
    await page.addStyleTag({ content: `${globalsCss}\n${sharedCss}\n${layoutCss}\nhtml{scroll-behavior:auto}` });
    await page.evaluate(({ coreBase, fullBase }) => {
      const pendingFull: Array<{ url: string; resolve: () => void }> = [];
      let holdNextFull = false;
      let zeroNext = false;
      let revision = "10:4";
      let netSalesOverride: number | null = null;
      Object.assign(window, {
        __pendingFull: pendingFull,
        __setHoldNextFull(value: boolean) { holdNextFull = value; },
        __setZeroNext(value: boolean) { zeroNext = value; },
        __setRevision(nextRevision: string, nextNetSalesCents: number | null) {
          revision = nextRevision;
          netSalesOverride = nextNetSalesCents;
        },
      });
      window.fetch = async (input) => {
        const url = String(input);
        const query = new URL(url, location.href).searchParams;
        const isCore = query.get("view") === "core";
        const body = structuredClone(isCore ? coreBase : fullBase);
        body.filters = {
          ...body.filters,
          platforms: query.getAll("platform"),
          categories: query.getAll("category"),
          outlets: query.getAll("outlet").map((value) => {
            const [platform, shop] = value.split("\u001f");
            return { platform, shop };
          }),
        };
        if (netSalesOverride !== null) {
          body.current = { ...body.current, netSalesCents: netSalesOverride };
        }
        if (zeroNext) {
          body.current = { ...body.current, lineCount: 0, orderCount: 0, grossSalesCents: 0, netSalesCents: 0 };
        }
        const headers = { "content-type": "application/json", "x-sales-data-revision": revision };
        if (!isCore && holdNextFull) {
          holdNextFull = false;
          await new Promise<void>((resolve) => pendingFull.push({ url, resolve }));
        }
        return new Response(JSON.stringify(body), { status: 200, headers });
      };
    }, { coreBase: coreFixture, fullBase: fullFixture });

    await page.addScriptTag({ content: salesBundle.outputFiles[0].text });
    await page.getByText("全部区域已更新", { exact: true }).waitFor();
    await page.getByText("渠道销售构成", { exact: true }).waitFor();

    // 1) Open 平台 dropdown and click menu heading — menu must NOT close; clicking magnifying glass focuses search input.
    await page.getByRole("button", { name: "销售分析平台", exact: true }).click();
    const platformMenu = page.getByRole("listbox", { name: "销售分析平台选项", exact: true });
    await platformMenu.waitFor();
    await platformMenu.locator(".searchable-select-menu-head strong").click();
    assert.equal(await platformMenu.isVisible(), true, "clicking menu header inside filter bar must not close dropdown");
    await platformMenu.locator(".searchable-select-search > span").click();
    assert.equal(
      await platformMenu.getByRole("searchbox", { name: "搜索销售分析平台", exact: true }).evaluate((el) => el === document.activeElement),
      true,
      "clicking search icon must focus search input",
    );

    // 2) Select 京东 and hold full response after core returns empty filterOptions.
    await page.evaluate(() => (window as unknown as { __setHoldNextFull: (v: boolean) => void }).__setHoldNextFull(true));
    await platformMenu.getByRole("option", { name: "京东", exact: true }).click();
    await page.waitForFunction(() => (window as unknown as { __pendingFull: unknown[] }).__pendingFull.length === 1);

    // Core has already returned with empty filterOptions; dropdown options MUST still be intact!
    assert.equal(await platformMenu.getByRole("option", { name: "京东", exact: true }).count(), 1);
    assert.equal(await platformMenu.getByRole("option", { name: "天猫", exact: true }).count(), 1);
    // Detail region must show sync notice while core updated and full is pending.
    await page.getByText("核心指标已更新，趋势与渠道明细正在按新筛选同步，下方暂时显示上次结果。", { exact: true }).waitFor();

    // Close platform menu, open 店铺 menu while full is STILL pending, and select 京东 · 旗舰店.
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "销售分析店铺", exact: true }).click();
    const shopMenu = page.getByRole("listbox", { name: "销售分析店铺选项", exact: true });
    await shopMenu.getByRole("option", { name: "京东 · 旗舰店", exact: true }).waitFor();
    await shopMenu.getByRole("option", { name: "京东 · 旗舰店", exact: true }).click();
    // Trigger label must display formatted shop label, never raw \u001f.
    const shopTriggerText = await page.getByRole("button", { name: "销售分析店铺", exact: true }).innerText();
    assert.ok(shopTriggerText.includes("京东 · 旗舰店"), `unexpected shop trigger text: ${JSON.stringify(shopTriggerText)}`);
    assert.ok(!shopTriggerText.includes("\u001f"), "shop trigger must never expose raw \\u001f separator");

    // Release pending full requests and wait until everything is updated.
    await page.evaluate(() => {
      const pending = (window as unknown as { __pendingFull: Array<{ resolve: () => void }> }).__pendingFull;
      while (pending.length) pending.shift()!.resolve();
    });
    await page.keyboard.press("Escape");
    await page.getByText("全部区域已更新", { exact: true }).waitFor();
    await page.getByText("渠道销售构成", { exact: true }).waitFor();

    // 3) Verify NO giant blank white void between secondary ribbon and split-panels!
    const geometry = await page.evaluate(() => {
      const ribbon = document.querySelector(".sales-secondary-ribbon")?.getBoundingClientRect();
      const panels = document.querySelector(".split-panels")?.getBoundingClientRect();
      const coreWrapper = document.querySelectorAll(".stable-read-content")[0] as HTMLElement | undefined;
      return {
        ribbonBottom: ribbon?.bottom ?? 0,
        panelsTop: panels?.top ?? 0,
        gap: (panels?.top ?? 0) - (ribbon?.bottom ?? 0),
        coreMinHeight: coreWrapper?.style.minHeight ?? "",
        coreHeight: coreWrapper?.getBoundingClientRect().height ?? 0,
      };
    });
    assert.ok(geometry.gap >= 0 && geometry.gap < 80, `unexpected blank gap between KPI ribbon and charts: ${JSON.stringify(geometry)}`);
    assert.ok(geometry.coreHeight < 450, `core StableReadContent ballooned vertically: ${JSON.stringify(geometry)}`);

    // 3b) SWR cache hit + server revision bump (10:4 -> 11:4): when new core returns before full,
    // detail region must stay busy/retained and MUST NOT report ready with stale 10:4 cached charts.
    await page.evaluate(() => {
      const api = window as unknown as {
        __setRevision: (rev: string, netSales: number | null) => void;
        __setHoldNextFull: (v: boolean) => void;
      };
      api.__setRevision("11:4", 999_900_00);
      api.__setHoldNextFull(true);
    });
    await page.getByRole("button", { name: "恢复默认", exact: true }).click();
    await page.waitForFunction(() => (window as unknown as { __pendingFull: unknown[] }).__pendingFull.length === 1);
    const busyDuringRevisionRefresh = await page.evaluate(() => ({
      primaryBusy: document.querySelector(".sales-metrics-primary")?.getAttribute("aria-busy"),
      detailBusy: document.querySelectorAll(".stable-read-content")[1]?.getAttribute("aria-busy"),
      detailRetained: document.querySelectorAll(".stable-read-content")[1]?.getAttribute("data-retained-read"),
    }));
    assert.equal(busyDuringRevisionRefresh.primaryBusy, "true");
    assert.equal(busyDuringRevisionRefresh.detailBusy, "true");
    assert.equal(busyDuringRevisionRefresh.detailRetained, "true");
    await page.evaluate(() => {
      const pending = (window as unknown as { __pendingFull: Array<{ resolve: () => void }> }).__pendingFull;
      while (pending.length) pending.shift()!.resolve();
    });
    await page.getByText("全部区域已更新", { exact: true }).waitFor();

    // 4) Verify empty-state guidance when filter produces 0 rows and no residual blank detail wrapper.
    await page.evaluate(() => (window as unknown as { __setZeroNext: (v: boolean) => void }).__setZeroNext(true));
    await page.getByRole("button", { name: "销售分析品类", exact: true }).click();
    await page.getByRole("listbox", { name: "销售分析品类选项", exact: true }).getByRole("option", { name: "开水器", exact: true }).click();
    await page.getByText("自定义暂无销售数据", { exact: true }).waitFor();
    const emptyNote = await page.locator(".sales-data-state p").innerText();
    assert.match(emptyNote, /当前筛选条件/);
    assert.doesNotMatch(emptyNote, /请先在“数据导入”/);
    assert.equal(await page.locator(".stable-read-content").count(), 1, "empty state should not keep a tall blank detail StableReadContent");

    // 5) Verify SalesCategoryView resets page to 1 when shared filters change from page 2,
    //    and preserves salesPage=2 on browser popstate restoring filters + page simultaneously.
    await page.goto("https://sales-filter-fixture.invalid/?module=sales&view=category&salesPage=2");
    await page.evaluate((fixture) => {
      const requestedPages: string[] = [];
      Object.assign(window, { __categoryPages: requestedPages });
      window.fetch = async (input) => {
        const query = new URL(String(input), location.href).searchParams;
        const pageNumber = Number(query.get("page") || "1");
        requestedPages.push(String(pageNumber));
        const body = structuredClone(fixture);
        body.details.pagination.page = pageNumber;
        return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
      };
    }, categoryFixture);
    await page.addScriptTag({ content: categoryBundle.outputFiles[0].text });
    await page.waitForFunction(() => (window as unknown as { __categoryPages: string[] }).__categoryPages.length >= 1);
    assert.equal((await page.evaluate(() => (window as unknown as { __categoryPages: string[] }).__categoryPages))[0], "2");

    await page.evaluate(() => {
      (window as unknown as { __setCategoryFilters: (f: unknown) => void }).__setCategoryFilters({
        platforms: ["京东"], outletKeys: [], categories: [], channels: [], productQuery: "",
      });
    });
    await page.waitForFunction(() => (window as unknown as { __categoryPages: string[] }).__categoryPages.length >= 2);
    const pagesAfterFilter = await page.evaluate(() => (window as unknown as { __categoryPages: string[] }).__categoryPages);
    assert.equal(pagesAfterFilter.at(-1), "1", `expected category analysis to reset to page 1 on filter change, got ${JSON.stringify(pagesAfterFilter)}`);
    assert.equal(new URL(page.url()).searchParams.get("salesPage"), null);

    // Simulate popstate simultaneously restoring filters + salesPage=2.
    await page.evaluate(() => {
      window.history.pushState(null, "", "/?module=sales&view=category&salesPage=2");
      (window as unknown as { __setCategoryFilters: (f: unknown) => void }).__setCategoryFilters({
        platforms: [], outletKeys: [], categories: [], channels: [], productQuery: "",
      });
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    await page.waitForFunction(() => (window as unknown as { __categoryPages: string[] }).__categoryPages.length >= 3);
    const pagesAfterPop = await page.evaluate(() => (window as unknown as { __categoryPages: string[] }).__categoryPages);
    assert.equal(pagesAfterPop.at(-1), "2", `popstate must preserve salesPage=2, got ${JSON.stringify(pagesAfterPop)}`);
    assert.equal(new URL(page.url()).searchParams.get("salesPage"), "2");

    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
