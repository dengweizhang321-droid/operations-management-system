import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { build } from "esbuild";
import { chromium, type Page } from "playwright-core";

const chrome = process.env.CHROME_PATH ?? "C:/Program Files/Google/Chrome/Application/chrome.exe";
const CUT = "志高切肉机旗舰店", EQUIPMENT = "志高商用设备旗舰店", OTHER = "志高商用厨电旗舰店";

declare global {
  interface Window {
    adviceFixture: { access: "ok" | "denied" | "refused" | "network"; advice: "ok" | "fail"; requests: string[] };
    renderAdvice: (platform: string, shops: string[], account?: string) => void;
  }
}

const item = (kind: string, name: string, extra: Record<string, unknown> = {}) => ({
  kind, spuId: name, productName: name, reason: `${name}的原因`, spendCents: 406_800, roi: 3.1, orders: 9,
  recentSpendCents: 93_500, stockText: "正常", ...extra,
});
const report = (shopName: string) => ({
  shopName, state: "done", notes: [], unassigned: { note: shopName === EQUIPMENT ? "有 12,130 元（54%）京东没有分到具体商品，没法判断。" : "" },
  window: { start: "2026-11-14", end: "2026-12-13" }, total: { spendCents: 3_390_500, roi: 11.6 },
  nextDayDates: shopName === CUT ? 29 : 28,
  breakeven: { low: 7.2, high: 9.9, months: ["2026-09", "2026-10", "2026-11"] },
  items: shopName === CUT ? [item("reduce", "切菜机"), item("stock_hold", "绞切机", { stockText: "可用 12 台，够卖 6 天" }),
    item("add", "切片机", { roi: 13.8 }), item("unclear", "灌肠机")] : [],
  unclearCount: shopName === CUT ? 1 : 0,
});

test("weekly advice block: permission, shop selection, expand, retry and account change", {
  skip: !existsSync(chrome), timeout: 90_000,
}, async () => {
  const bundle = await build({ stdin: { contents: `
    import { createRoot } from 'react-dom/client';
    import WeeklyPromotionAdvice from './app/netshop/promotion/WeeklyPromotionAdvice';
    const root=createRoot(document.getElementById('root'));
    window.renderAdvice=(platform,shops,account='a')=>root.render(<div className="promotion-insights promotion-integrated">
      <WeeklyPromotionAdvice key={account} platform={platform} shopKeys={shops.map(name=>platform+'\\u001f'+name)}/></div>);`,
    loader: "tsx", resolveDir: fileURLToPath(new URL("../", import.meta.url)) },
    bundle: true, write: false, format: "iife", platform: "browser", jsx: "automatic",
    loader: { ".css": "empty" }, define: { "process.env.NODE_ENV": '"test"' },
  });
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  try {
    const page: Page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
    await page.goto("https://advice-fixture.invalid/");
    for (const file of ["../app/globals.css", "../app/netshop/promotion/promotion.css",
      "../app/netshop/promotion/integrated-promotion.css", "../app/netshop/promotion/weekly-promotion-advice.css"]) {
      await page.addStyleTag({ content: await readFile(new URL(file, import.meta.url), "utf8") });
    }
    await page.evaluate(([reports, shops, other]) => {
      const state = { access: "ok" as Window["adviceFixture"]["access"], advice: "ok" as "ok" | "fail", requests: [] as string[] };
      Object.assign(window, { adviceFixture: state });
      window.fetch = async input => {
        const url = new URL(String(input), "https://advice-fixture.invalid/");
        state.requests.push(url.pathname.endsWith("access") ? "access" : url.searchParams.getAll("shopName").join(","));
        if (url.pathname.endsWith("access")) {
          if (state.access === "network") throw new TypeError("合成网络断开");
          if (state.access === "denied") return Response.json({ error: "无权限" }, { status: 403 });
          if (state.access === "refused") return Response.json({ allowed: false, shops: [] });
          return Response.json({ allowed: true, shops, otherShops: other });
        }
        if (state.advice === "fail") return Response.json({ error: "合成失败" }, { status: 503 });
        const wanted = url.searchParams.getAll("shopName");
        return Response.json({ peakNote: "这 30 天含双 12，ROI 会比平时高。", stockDate: "2026-12-28", stockUsable: true,
          shops: reports.filter(row => wanted.includes(row.shopName)) });
      };
    }, [[report(CUT), report(EQUIPMENT)], [CUT, EQUIPMENT], [OTHER, "志高商用洗碗机旗舰店"]] as const);
    await page.addScriptTag({ content: bundle.outputFiles[0].text });

    const root = page.locator("#root");
    const text = () => root.innerText();
    const requests = () => page.evaluate(() => window.adviceFixture.requests.slice());
    const render = (platform: string, shops: string[], account = "a") =>
      page.evaluate(([platform, shops, account]) => window.renderAdvice(platform as string, shops as string[], account as string), [platform, shops, account]);
    const button = (name: string) => page.getByRole("button", { name, exact: true });

    // 没有成本权限：整块不出现，不留标题。
    for (const [mode, account] of [["denied", "d1"], ["refused", "d2"]] as const) {
      await page.evaluate(mode => { window.adviceFixture.access = mode; window.adviceFixture.requests = []; }, mode);
      await render("京东", [], account);
      await page.waitForFunction(() => window.adviceFixture.requests.length === 1);
      await page.waitForTimeout(50);
      assert.equal((await text()).trim(), "", mode);
    }

    await page.evaluate(() => { window.adviceFixture.access = "network"; });
    await render("京东", [], "n");
    await page.getByText("推广建议暂时读不到").waitFor();
    assert.doesNotMatch(await text(), /\d/);
    await page.evaluate(() => { window.adviceFixture.access = "ok"; window.adviceFixture.requests = []; });
    await button("重试").click();

    // 收起时只有说明和按钮，不读建议。
    await button("查看本周建议").waitFor();
    assert.match(await text(), /看切肉机店和设备店哪些商品的推广在亏/);
    assert.match(await text(), /另外 2 家店没有京准通数据，没有建议。/);
    assert.deepEqual(await requests(), ["access"]);

    await page.evaluate(() => { window.adviceFixture.advice = "fail"; });
    await button("查看本周建议").click();
    await page.getByText("本周推广建议没算出来").waitFor();
    await page.evaluate(() => { window.adviceFixture.advice = "ok"; window.adviceFixture.requests = []; });
    await button("重试").click();
    await page.getByRole("heading", { name: CUT }).waitFor();
    assert.deepEqual(await requests(), [`${CUT},${EQUIPMENT}`]);
    let body = await text();
    for (const expected of ["财报数据：9–11 月财报的全店平均", "仓库数据：广东仓监控，12 月 28 日", "固定看 11 月 14 日–12 月 13 日",
      "ROI 到 7.2 才保本，算上管理等费用要到 9.9", "建议减（1 个，30 天共花 4,068 元）", "先别加（1 个）", "可以考虑加（1 个）",
      "可用 12 台，够卖 6 天", "这周没有要调整的。", "有 12,130 元（54%）", "每家店分开算，不加总。", "这 30 天含双 12"]) {
      assert.ok(body.includes(expected), expected);
    }
    assert.ok(body.includes(`这里看的是 11 月 14 日–12 月 13 日，${CUT} 29 天、${EQUIPMENT} 28 天的数据是第二天取的，之后补上的成交没算进来，ROI 可能偏低。`), body);
    assert.ok(!/成熟|算全/.test(body), body);
    assert.ok(!body.includes("灌肠机"));
    await button("还有 1 个看不准，展开看").click();
    assert.ok((await text()).includes("灌肠机"));
    if (process.env.ADVICE_SCREENSHOT) await page.screenshot({ path: process.env.ADVICE_SCREENSHOT, fullPage: true });

    // 只选一家有数据的店：只显示它，不重读。
    await render("京东", [EQUIPMENT], "n");
    await page.getByRole("heading", { name: CUT }).waitFor({ state: "detached" });
    body = await text();
    assert.ok(body.includes(EQUIPMENT) && !body.includes("切菜机") && !body.includes("不加总"));
    assert.match(body, /看这家店哪些商品的推广在亏/);
    assert.equal((await requests()).length, 1);

    // 多选且部分没有数据。
    await render("京东", [CUT, OTHER], "n");
    await page.getByRole("heading", { name: CUT }).waitFor();
    assert.match(await text(), new RegExp(`看${CUT}哪些商品[\\s\\S]*${OTHER}没有京准通数据，没有建议。`));

    // 换到没数据的店、天猫：没有按钮；回来是收起状态，不自动重算。
    await render("京东", [OTHER], "n");
    await page.getByText("这家店没有京准通数据，没有推广建议。").waitFor();
    assert.equal(await root.getByRole("button").count(), 0);
    await render("天猫", ["天猫店"], "n");
    await page.getByText("目前只做京东的切肉机店和设备店").waitFor();
    assert.equal(await root.getByRole("button").count(), 0);
    await render("京东", [], "n");
    await button("查看本周建议").waitFor();
    assert.ok(!(await text()).includes("切菜机"));
    assert.equal((await requests()).length, 1);

    // 换账号：已读到的结果清掉，重新问权限。
    await button("查看本周建议").click();
    await page.getByRole("heading", { name: CUT }).waitFor();
    await page.evaluate(() => { window.adviceFixture.access = "refused"; });
    await render("京东", [], "other-account");
    await page.getByRole("heading", { name: CUT }).waitFor({ state: "detached" });
    await page.waitForTimeout(50);
    assert.equal((await text()).trim(), "");
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test("weekly advice sits under the filter bar of the real promotion page, in both layouts", {
  skip: !existsSync(chrome), timeout: 90_000,
}, async () => {
  // 渲染真实的推广分析页。页面自己的数据读取一律失败，模块仍要出现。
  const bundle = await build({ stdin: { contents: `
    import { createRoot } from 'react-dom/client';
    import PromotionInsightsView from './app/netshop/promotion/PromotionInsightsView';
    import { NetshopLayoutBoundary } from './app/netshop/shared/integrated-layout';
    import { defaultShopLocationContext } from './app/shell/shop-context';
    const nothing=()=>undefined;
    createRoot(document.getElementById('root')).render(<NetshopLayoutBoundary view="promotion">
      <PromotionInsightsView startDate="2026-12-01" endDate="2026-12-07" periodKind="custom"
        context={{...defaultShopLocationContext,platforms:['京东'],dimension:'sku',section:'product'}}
        currentUser={{email:'a@example.invalid',displayName:'合成管理员',role:'admin',roleLabel:'合成管理员',scopeRestricted:false}}
        onContextChange={nothing} onModuleViewChange={nothing} onDrill={nothing} onReturn={nothing}
        onApplyPeriod={nothing} onNavigate={nothing}/></NetshopLayoutBoundary>);`,
    loader: "tsx", resolveDir: fileURLToPath(new URL("../", import.meta.url)) },
    bundle: true, write: false, outdir: "out", format: "iife", platform: "browser", jsx: "automatic",
    tsconfig: fileURLToPath(new URL("../tsconfig.json", import.meta.url)),
    define: { "process.env.NODE_ENV": '"test"' }, logLevel: "silent",
  });
  const script = bundle.outputFiles.find(file => file.path.endsWith(".js"))!.text;
  const styles = bundle.outputFiles.find(file => file.path.endsWith(".css"))!.text;
  // 颜色变量和模块按钮依赖的几条全局规则原样取来；整份全局样式要经过 Tailwind，这里不装。
  const tokens = await readFile(new URL("../app/styles/tokens.css", import.meta.url), "utf8");
  const globals = (await readFile(new URL("../app/globals.css", import.meta.url), "utf8")).split("\n")
    .filter(line => /^\.(primary-button|secondary-button|row-action|panel)\b.*\{.*\}\s*$/.test(line)).join("\n");
  const browser = await chromium.launch({ executablePath: chrome, headless: true });
  try {
    for (const layout of ["integrated", "classic"] as const) {
      const page: Page = await browser.newPage({ viewport: { width: 1280, height: 900 } });
      const errors: string[] = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.route("**/*", route => route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }));
      await page.goto("https://advice-fixture.invalid/");
      await page.addStyleTag({ content: `${tokens}\n${globals}\n${styles}` });
      await page.evaluate(([shops, classic]) => {
        if (classic) localStorage.setItem("teruisi.netshop.integrated-layout.v1", JSON.stringify({ promotion: false }));
        else localStorage.clear();
        window.fetch = async input => String(input).includes("jzt-advice/access")
          ? Response.json({ allowed: true, shops, otherShops: [] })
          : Response.json({ error: "合成读取失败" }, { status: 503 });
      }, [[CUT, EQUIPMENT], layout === "classic"] as const);
      await page.addScriptTag({ content: script });

      const button = page.getByRole("button", { name: "查看本周建议", exact: true });
      await button.waitFor();
      const filter = layout === "integrated" ? ".nr-context-bar" : '[aria-label="推广经营范围筛选"]';
      await page.locator(filter).waitFor();
      // 紧跟在筛选栏后面。
      assert.equal(await page.locator(filter).evaluate(node => node.nextElementSibling?.classList.contains("weekly-advice")), true, layout);
      assert.equal(await page.locator(".weekly-advice").count(), 1, layout);
      // 主按钮保持绿底白字，不被新版页面的按钮样式盖掉。
      assert.deepEqual(await button.evaluate(node => [getComputedStyle(node).color, getComputedStyle(node).backgroundColor]),
        ["rgb(255, 255, 255)", "rgb(57, 97, 73)"], layout);
      if (process.env.ADVICE_SCREENSHOT) {
        await page.screenshot({ path: process.env.ADVICE_SCREENSHOT.replace(/\.png$/, `-${layout}.png`), fullPage: true });
      }
      assert.deepEqual(errors, [], layout);
      await page.close();
    }
  } finally {
    await browser.close();
  }
});
