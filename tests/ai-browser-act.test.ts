// AI browser operations (contract docs/ai-browser-act-20261224 §2): the grading rules, then
// act/perform on the real service with a headless Chrome. Loopback fixtures only.
import assert from "node:assert/strict";
import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { createHmac } from "node:crypto";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer, request as httpRequest, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { chromium } from "playwright-core";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SCRIPT = path.join(ROOT, "tools/mac/ai_browser_bridge.mjs");
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const SECRET = "test-secret-".padEnd(48, "x");
const PROPOSAL_MS = 6000;
const loadPolicy = () => import(pathToFileURL(path.join(ROOT, "tools/mac/ai_browser_policy.mjs")).href);
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/* eslint-disable @typescript-eslint/no-explicit-any */
const plain = {
  tag: "button", type: "button", role: "button", explicitRole: "", label: "", names: [] as string[], text: "", field: false, labelProxy: false,
  sensitive: false, file: false, formSensitive: false, widget: false, nested: false, href: null as string | null, download: false, target: "",
  expanded: false, pager: false, search: false, hasForm: false, submit: false, formPost: false, formOtherText: false,
  pageUrl: "https://shop.example.com/list", topUrl: "https://shop.example.com/list",
};
const button = (text: string, more: object = {}) => ({ ...plain, text, label: text, names: text ? [text] : [], ...more });
const anchor = (text: string, href: string, more: object = {}) => button(text, { tag: "a", type: "", role: "link", href: new URL(href, plain.pageUrl).href, ...more });
const box = (more: object = {}) => ({ ...plain, tag: "input", type: "text", role: "textbox", field: true, label: "搜索商品", names: ["搜索商品"], search: true, ...more });

describe("AI browser grading", () => {
  const click = { action: "click" };
  async function grades(rows: [string, object | null, object, string][]) {
    const { classifyStep } = await loadPolicy();
    for (const [name, facts, step, tier] of rows) assert.equal(classifyStep(facts, step).tier, tier, `${name}: ${JSON.stringify(facts).slice(0, 300)}`);
  }

  it("forbids money, promotion, account and sign-in words in every spelling", async () => {
    const words = ["付款", "立即支付", "充 值", "提\u200b现", "转账", "汇款", "打款", "还款", "投放", "出价", "预算", "开启推广", "修改密码", "重置支付密码",
      "设置登录密码", "找回密码", "注销账号", "解绑", "绑定手机", "绑定银行卡", "实名认证", "登录", "登 陆", "获取验证码", "发送短信验证码",
      "Pay", "PAY NOW", "Ｐａｙ", "P a y", "p.a.y", "PayNow", "Checkout", "Check  out", "Top up", "top-up", "Withdraw", "Transfer", "Payment",
      "Change password", "Reset your password", "Sign in", "SignIn", "Log in", "login", "Send code", "Place bid", "Budget", "Delete account"];
    await grades(words.map((word) => [word, button(word), click, "forbid"]));
    await grades([
      ["any one name is enough", button("继续", { names: ["继续", "立即付款"] }), click, "forbid"],
      ["a container with the word", button("订单 支付", { nested: true, tag: "div", role: "generic" }), click, "forbid"],
      ["a field", box({ label: "出价", names: ["出价"], search: false }), { action: "fill", value: "1" }, "forbid"],
      ["a script link is not a link", anchor("付款", "https://shop.example.com/list#"), click, "forbid"],
      ["a short payment link", anchor("去付款", "/cashier"), click, "forbid"],
      ["a promotion link", anchor("开启推广", "/ads"), click, "forbid"],
      ["a tab with a money word", button("支付", { explicitRole: "tab", role: "tab" }), click, "forbid"],
      ["a same-page payment link", anchor("付款", "#pay"), click, "forbid"],
      ["a link wearing a button role", anchor("付款", "/go", { explicitRole: "button", role: "button" }), click, "forbid"],
      ["Enter would press a payment button", box({ search: false, hasForm: true, enterNames: ["立即支付"] }), { action: "press", value: "Enter" }, "forbid"],
      ["whole words only", button("Payload designer"), click, "confirm"],
    ]);
  });

  it("forbids sensitive fields, sign-in pages and captchas", async () => {
    await grades([
      ["password", box({ sensitive: true }), { action: "fill", value: "x" }, "forbid"],
      ["file", button("选择文件", { file: true }), click, "forbid"],
      ["password form", button("下一步", { formSensitive: true }), click, "forbid"],
      ["login page", button("下一页", { pageUrl: "https://passport.example.com/x" }), click, "forbid"],
      ["login top page", button("下一页", { topUrl: "https://example.com/login" }), click, "forbid"],
      ["captcha", button("下一页", { widget: true }), click, "forbid"],
      ["escape in a password form", box({ formSensitive: true }), { action: "press", value: "Escape" }, "forbid"],
    ]);
  });

  it("asks for confirm words, unknowns and anything outside the allowlist", async () => {
    const words = ["提交", "保 存", "确认", "确定", "发送", "发布", "删除", "移除", "清空", "取消订单", "下单", "购买", "加入购物车", "退款", "退货", "收货", "评价",
      "关注", "订阅", "退出", "注销", "同意", "授权", "申请", "上传", "下载", "导入", "导出", "上架", "下架", "修改", "编辑", "添加", "新建",
      "Submit", "Save", "OK", "Send", "Delete", "D e l e t e", "Ｓａｖｅ", "Add to cart", "Buy now", "Place order", "Log out", "Sign out", "Upload", "Edit"];
    await grades(words.map((word) => [word, button(word, { expanded: true }), click, "confirm"]));
    await grades([
      ["no facts", null, click, "confirm"],
      ["empty facts", {}, click, "confirm"],
      ["unknown nesting", button("下一页", { nested: undefined }), click, "confirm"],
      ["unknown sensitivity", button("下一页", { sensitive: undefined }), click, "confirm"],
      ["icon button", button(""), click, "confirm"],
      ["icon button with aria-label", button("", { label: "搜索", names: ["搜索"] }), click, "confirm"],
      ["icon toggle without any name", button("", { expanded: true }), click, "confirm"],
      ["ordinary button", button("好的呀"), click, "confirm"],
      ["nested", button("下一页", { nested: true }), click, "confirm"],
      ["nested link", anchor("详情", "/item", { nested: true }), click, "confirm"],
      ["a link with a confirm word", anchor("删除", "/item?del=1"), click, "confirm"],
      ...["点赞", "收藏", "投票", "签到", "领取", "拉黑", "举报", "加好友", "接受", "拒绝", "开通", "启用", "停用", "禁用", "生成", "创建", "回复", "评论", "预约", "报名",
        "加入", "绑定", "兑换", "抢购", "结算", "Like", "Favorite", "Favourite", "Vote", "Claim", "Block", "Report", "Reject", "Decline", "Enable", "Disable",
        "Generate", "Reply", "Comment", "Book", "Join", "Register", "Redeem"].flatMap((word): [string, object, object, string][] => [
        [`button ${word}`, button(word, { expanded: true }), click, "confirm"], [`link ${word}`, anchor(word, "/x"), click, "confirm"]]),
      ...["/logout", "/user/sign-out", "/item/del?id=1", "/a/delete.do", "/x?action=remove", "/x?cancel=1", "/unsubscribe", "/app/exit", "/quit.html"]
        .map((href): [string, object, object, string] => [href, anchor("这是一条足够长的新闻标题文字内容", href), click, "confirm"]),
      ["a tab being filled by submit", button("商品评价", { explicitRole: "tab", role: "tab", submit: true }), click, "confirm"],
      ["download link", anchor("报表", "/a.csv", { download: true }), click, "confirm"],
      ["mail link", anchor("联系", "mailto:a@b.cn"), click, "confirm"],
      ["bare hash", anchor("详情", "#"), click, "confirm"],
      ["self link", anchor("详情", ""), click, "confirm"],
      ["ordinary field", box({ search: false, label: "商品名" }), { action: "fill", value: "x" }, "confirm"],
      ["select", box({ tag: "select" , search: false }), { action: "select", value: "a" }, "confirm"],
      ["check", box({ type: "checkbox", search: false }), { action: "check", value: "on" }, "confirm"],
      ["enter outside search", box({ search: false }), { action: "press", value: "Enter" }, "confirm"],
      ["submit button reading next", button("下一页", { submit: true }), click, "confirm"],
      ["submit button that expands", button("筛选", { expanded: true, submit: true }), click, "confirm"],
      ["label", button("下一页", { tag: "label", labelProxy: true }), click, "confirm"],
      ["digits outside a pager", button("2"), click, "confirm"],
      ["almost a pager word", button("下一页订单"), click, "confirm"],
    ]);
  });

  it("runs only the allowlist directly", async () => {
    const { classifyStep } = await loadPolicy();
    const words = ["上一页", "下一页", "上页", "下页", "首页", "末页", "尾页", "更多", "查看更多", "加载 更多", "展开", "展开全部", "收起",
      "Next", "Previous", "Prev", "Show more", "Load More", "show less", "Ｎｅｘｔ"];
    await grades(words.map((word) => [word, button(word), click, "direct"]));
    await grades([
      ["pager digits", button("12", { pager: true }), click, "direct"],
      ["five digits", button("12345", { pager: true }), click, "confirm"],
      ["tab", button("评分", { role: "tab" }), click, "direct"],
      ["summary", button("说明", { tag: "summary" }), click, "direct"],
      ["expander", button("筛选", { expanded: true }), click, "direct"],
      ["hash link", anchor("详情", "#detail"), click, "direct"],
      ["a headline", anchor("关于发布2026年补贴资金支付申请指南的通知", "/news/1"), click, "direct"],
      ["an English headline", anchor("How to delete and pay your bills", "/how-to-delete-files"), click, "direct"],
      ["review tab", button("商品评价", { explicitRole: "tab", role: "tab" }), click, "direct"],
      ["download tab", button("下载", { explicitRole: "tab", role: "tab" }), click, "direct"],
      ["escape", box(), { action: "press", value: "Escape" }, "direct"],
      ["search fill", box(), { action: "fill", value: "滤芯" }, "direct"],
      ["search enter", box(), { action: "press", value: "Enter" }, "direct"],
      ["long search", box(), { action: "fill", value: "x".repeat(201) }, "confirm"],
      ["POST search", box({ hasForm: true, formPost: true }), { action: "press", value: "Enter" }, "confirm"],
      ["search with other fields", box({ hasForm: true, formOtherText: true }), { action: "fill", value: "a" }, "confirm"],
      ["search button", button("搜 索", { submit: true, hasForm: true }), click, "direct"],
      ["baidu", button("百度一下"), click, "direct"],
      ["POST search button", button("查询", { submit: true, hasForm: true, formPost: true }), click, "confirm"],
      ["search button among fields", button("Search", { hasForm: true, formOtherText: true }), click, "confirm"],
      ["more than the word", button("搜索并保存"), click, "confirm"],
    ]);
    assert.equal(classifyStep(anchor("请登录", "https://passport.example.com/"), click).goto, true);
    assert.equal(classifyStep(anchor("Sign in", "/account"), click).tier, "direct");
    assert.equal(classifyStep(anchor("删除", "/x", { target: "_blank" }), click).goto, true);
    assert.equal(classifyStep(anchor("删除", "/x"), click).goto, true, "a plain link is never clicked");
    assert.deepEqual(classifyStep(anchor("点赞", "#like"), click), { tier: "confirm", goto: true });
    assert.equal(classifyStep(anchor("详情", "#"), click).goto, false);
    assert.equal(classifyStep(anchor("详情", "#d", { explicitRole: "tab", role: "tab" }), click).goto, false);
  });

  it("accepts only well-formed steps", async () => {
    const { parseSteps } = await loadPolicy();
    assert.equal(parseSteps([{ action: "fill", ref: "f1e5", value: "a\nb" }, { action: "click", ref: "e2" }]).length, 2);
    for (const steps of [[], null, Array(21).fill({ action: "fill", ref: "e1", value: "" }), [{ action: "drag", ref: "e1" }],
      [{ action: "click", ref: "e1", force: true }], [{ action: "click", ref: "e1", value: "x" }], [{ action: "click", ref: "css=a" }],
      [{ action: "click", ref: "e1" }, { action: "fill", ref: "e2", value: "" }], [{ action: "press", ref: "e1", value: "Delete" }],
      [{ action: "check", ref: "e1", value: "yes" }], [{ action: "fill", ref: "e1", value: "a\tb" }],
      [{ action: "fill", ref: "e1", value: "x".repeat(2001) }], [{ action: "fill", ref: "e1" }]]) {
      assert.throws(() => parseSteps(steps), { code: "invalid_request" }, JSON.stringify(steps)?.slice(0, 80));
    }
  });
});

async function listen(server: Server) {
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  return (server.address() as AddressInfo).port;
}
async function freePort() {
  const probe = createServer();
  const port = await listen(probe);
  await new Promise((resolve) => probe.close(resolve));
  return port;
}

const PAGES: Record<string, string> = {
  "/search": `<form action=/results><input type=search name=q aria-label=搜索><button>搜索</button></form>
    <a href=/linked onclick="document.title='CLICKED';return false">看详情</a>
    <a href=/linked target=_blank>新窗口详情</a><a href="http://passport.shop.jd.com/x">后台</a><a href="#part">本页</a>
    <button role=tab onclick="this.textContent='评分已选'">评分</button>
    <nav><button onclick="location.href='/results?page=2'">2</button></nav>
    <button onclick="document.body.append('已加载')">加载更多</button>`,
  "/form": `<form method=post action=/save><table><tr><td>商品甲 <label>备注<input name=memo></label>
    <select name=t aria-label=类型><option>普通</option><option> 加急 件</option><option>重复</option><option>重复</option></select>
    <label><input type=checkbox name=c>含税</label><textarea name=d aria-label=说明></textarea></td></tr></table><button>提交</button></form>`,
  "/away": `<form method=post action="https://elsewhere.example.invalid/in"><input aria-label=留言 name=m><button>发送</button></form>`,
  "/jump": `<form method=post action=/to-seller><button>保存</button></form>`,
  "/links": `<a href=/linked onclick="return false">关于发布2026年第一批补贴资金支付申请指南的通知</a><a href=/cashier>去付款</a>
    <a href="/item/del?id=1" onclick="document.title='CLICKED';return false">删除</a>
    <a href="#seen" onclick="window.hits=1">看看</a><a href="#like" onclick="window.hits=1">点赞</a>
    <div role=tab onclick="this.textContent='评价已切换'">商品评价</div>`,
  "/boxes": `<input placeholder="搜索或发消息"><textarea placeholder=搜索内容></textarea><input id=chatSearch aria-label=对话><input id=task-search aria-label=任务>`,
  "/counter": `<div role=dialog><h2 id=h>编辑(0)</h2><ul><li><input aria-label=备注 oninput="n.textContent=this.value.length+'/100';hint.textContent='格式正确';h.textContent='编辑(1)'">
    <span id=n>0/100</span><span id=hint>必填</span><button onclick="document.title='SENT'">保存</button></li></ul></div>`,
  "/slow": `<form method=post action=/hang><button>保存</button></form>`,
  "/reset": `<form method=post action=/drop><button>保存</button></form>`,
  "/live": `<input aria-label=数量 oninput="document.querySelector('button').textContent='确认支付'"><button>确认</button>`,
  "/rename": `<input aria-label=数量 oninput="document.querySelector('button').textContent='保存 1 项'"><button onclick="document.title='SENT'">保存</button>`,
  "/things": `<div id=wrap tabindex=0><button>内层</button>外层</div><button id=a onclick="alert('hi '+1);confirm('sure?');document.title='DONE'">确认</button>
    <button id=p onclick="window.open('/linked')">发布</button><input type=file aria-label=附件>
    <label>上传凭证<input type=file></label><button id=gone>删除</button><button id=cover>移除</button>
    <input aria-label=备忘 value=""><div id=shadow></div><button aria-expanded=false>更多筛选</button>
    <script>shadow.attachShadow({mode:"open"}).innerHTML="<button><span>立即付款</span></button>"</script>`,
  "/secret": `<form><input type=password value=TOPSECRET9><input name=user aria-label=账号><button>下一步</button></form>
    <input type=password value=PAGESECRET7><button>删除 PAGESECRET7</button>`,
  "/frame": `<iframe src=/inner width=400 height=200></iframe>`,
  "/inner": `<button onclick="this.textContent='框内已点'">下一页</button><button>删除本行</button>`,
};

describe("AI browser operations (headless Chrome)", { skip: !existsSync(CHROME) && "Google Chrome is not installed", timeout: 90_000 }, () => {
  let dir = "", port = 0, cdpPort = 0, origin = "", service: ChildProcess, output = "";
  let site: Server;
  const posts: string[] = [];
  const referers: string[] = [];

  function call(command: string, params: object = {}, holder = "talk-a", operationId = "op-a"): Promise<{ status: number; body: any }> {
    const body = JSON.stringify({ command, params, holder, operationId });
    const ts = Math.floor(Date.now() / 1000);
    const headers = { "x-teruisi-timestamp": String(ts), "x-teruisi-signature": createHmac("sha256", SECRET).update(`${ts}\n${body}`).digest("hex") };
    return new Promise((resolve, reject) => {
      const outgoing = httpRequest({ host: "127.0.0.1", port, path: "/v1/browser", method: "POST", headers }, (response) => {
        let text = "";
        response.on("data", (chunk) => { text += chunk; });
        response.on("end", () => resolve({ status: response.statusCode ?? 0, body: JSON.parse(text) }));
      });
      outgoing.on("error", reject);
      outgoing.end(body);
    });
  }
  let operation = 0;
  async function ok(command: string, params: object = {}) {
    const reply = await call(command, params, "talk-a", `op-${operation}`);
    assert.equal(reply.status, 200, `${command}: ${JSON.stringify(reply.body).slice(0, 600)}`);
    return reply.body.result;
  }
  async function refused(code: string, command: string, params: object = {}) {
    const reply = await call(command, params, "talk-a", `op-${operation}`);
    assert.equal(reply.body.error?.code, code, `${command}: ${JSON.stringify(reply.body).slice(0, 600)}`);
    return reply.body.error;
  }
  async function startService() {
    service = spawn(process.execPath, [SCRIPT], { stdio: ["ignore", "pipe", "pipe"], env: {
      PATH: process.env.PATH ?? "", HOME: process.env.HOME ?? "",
      TERUISI_AI_BROWSER_PORT: String(port), TERUISI_AI_BROWSER_SECRET: SECRET, TERUISI_AI_BROWSER_DATA_DIR: path.join(dir, "data"),
      TERUISI_AI_BROWSER_STATE: path.join(dir, "state.json"), TERUISI_AI_BROWSER_CDP_PORT: String(cdpPort), TERUISI_AI_BROWSER_HEADLESS: "1",
      TERUISI_AI_BROWSER_TEST_ALLOW_ORIGIN: origin, TERUISI_AI_BROWSER_TEST_TIMEOUT_MS: "8000",
      TERUISI_AI_BROWSER_TEST_PROPOSAL_MS: String(PROPOSAL_MS),
      TERUISI_AI_BROWSER_TEST_MOCK_KEYCHAIN: "1", // a throwaway profile under dir
    } as unknown as NodeJS.ProcessEnv });
    service.stdout?.on("data", (chunk) => { output += chunk; });
    service.stderr?.on("data", (chunk) => { output += chunk; });
    for (let i = 0; i < 80; i += 1) {
      if ((await call("status").catch(() => null))?.status === 200) return;
      await sleep(100);
    }
    throw new Error(`service did not start: ${output}`);
  }
  const stopService = async () => {
    if (!service || service.exitCode !== null || service.signalCode !== null) return;
    const gone = new Promise((resolve) => service.once("exit", resolve));
    service.kill("SIGTERM");
    await Promise.race([gone, sleep(9000).then(() => service.kill("SIGKILL"))]);
  };
  /** Runs an expression in the AI tab from a second CDP client. */
  async function inPage(expression: string): Promise<any> {
    const browser = await chromium.connectOverCDP(`http://127.0.0.1:${cdpPort}`);
    try {
      const page = browser.contexts()[0].pages().find((p) => p.url().startsWith(origin))!;
      return await page.evaluate(expression);
    } finally { await browser.close(); }
  }

  /** A fresh tab on a fixture, with `ref(role, name)` into its snapshot. */
  async function open(page: string) {
    operation += 1;
    await ok("release");
    const result = await ok("open", { url: `${origin}${page}` });
    const ref = (role: string, name = "") => {
      const line = result.text.split("\n").find((l: string) => new RegExp(`^\\s*- '?${role}\\b`).test(l) && (!name || l.includes(`"${name}"`)));
      const found = line && /\[ref=((?:f\d+)?e\d+)\]/.exec(line);
      assert.ok(found, `${role} ${name} in\n${result.text}`);
      return found[1];
    };
    return { tabId: result.tabId as string, ref, text: result.text as string };
  }
  const act = (tabId: string, ...steps: object[]) => ok("act", { tabId, steps });
  const confirmed = (proposal: any) => ({ proposalId: proposal.proposalId, fingerprint: proposal.fingerprint });
  async function propose(tabId: string, ...steps: object[]) {
    const result = await act(tabId, ...steps);
    assert.equal(result.performed, false, JSON.stringify(result).slice(0, 400));
    return result.proposal;
  }

  before(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ai-browser-act-"));
    site = createServer((request, response) => {
      const url = new URL(request.url ?? "/", "http://x");
      const html = (body: string) => { response.writeHead(200, { "content-type": "text/html; charset=utf-8" }); response.end(`<!doctype html><meta charset=utf-8><title>${url.pathname}</title>${body}`); };
      let data = "";
      request.on("data", (chunk) => { data += chunk; });
      request.on("end", () => {
        if (request.method === "POST") posts.push(`${url.pathname} ${decodeURIComponent(data)}`);
        if (url.pathname === "/linked") referers.push(request.headers.referer ?? "");
        if (url.pathname === "/hang") return;
        if (url.pathname === "/drop") return void request.socket.destroy();
        if (url.pathname === "/to-seller") { response.writeHead(302, { location: "http://passport.shop.jd.com/never" }); return void response.end(); }
        html(PAGES[url.pathname] ?? `<p>page ${url.pathname}${url.search} ${data.length ? "received" : ""}</p>`);
      });
    });
    origin = `http://127.0.0.1:${await listen(site)}`;
    port = await freePort();
    cdpPort = await freePort();
    await startService();
    await ok("set_enabled", { enabled: true });
  });

  after(async () => {
    await stopService();
    for (const line of execFileSync("/bin/ps", ["-axww", "-o", "pid=,command="]).toString().split("\n")) {
      if (dir && line.includes(`--user-data-dir=${path.join(dir, "data")} `)) { try { process.kill(Number(line.trim().split(" ")[0]), "SIGKILL"); } catch { /* gone */ } }
    }
    site.closeAllConnections();
    site.close();
    await sleep(300);
    if (dir) await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
  });

  it("searches, follows plain links by address, switches tabs and pages directly", async () => {
    let page = await open("/search");
    const searched = await act(page.tabId, { action: "fill", ref: page.ref("searchbox"), value: "滤芯" }, { action: "press", ref: page.ref("searchbox"), value: "Enter" });
    assert.equal(searched.performed, true);
    assert.ok(searched.page.url.includes("/results?q=") && searched.page.text.includes("page /results"), JSON.stringify(searched));
    assert.deepEqual([searched.dialogs, searched.popupBlocked], [[], false]);
    page = await open("/search");
    assert.ok((await act(page.tabId, { action: "click", ref: page.ref("button", "搜索") })).page.url.includes("/results"));

    for (const name of ["看详情", "新窗口详情"]) {
      page = await open("/search");
      referers.length = 0;
      const moved = await act(page.tabId, { action: "click", ref: page.ref("link", name) });
      assert.equal(moved.page.title, "/linked", "goto, so the onclick that would have stayed never ran");
      assert.deepEqual([moved.page.tabId, referers], [page.tabId, [`${origin}/search`]]);
    }
    page = await open("/search");
    const tab = await act(page.tabId, { action: "click", ref: page.ref("tab", "评分") });
    assert.ok(tab.performed && tab.page.text.includes("评分已选"), JSON.stringify(tab));
    const more = await act(page.tabId, { action: "click", ref: /button "加载更多" \[ref=(e\d+)\]/.exec(tab.page.text)![1] });
    assert.ok(more.page.text.includes("已加载"));
    page = await open("/search");
    assert.ok((await act(page.tabId, { action: "click", ref: page.ref("link", "本页") })).page.url.endsWith("#part"));
    page = await open("/search");
    assert.ok((await act(page.tabId, { action: "click", ref: page.ref("button", "2") })).page.url.includes("page=2"));
    page = await open("/search");
    await refused("browser_url_blocked", "act", { tabId: page.tabId, steps: [{ action: "click", ref: page.ref("link", "后台") }] });
  });

  it("navigates links without running their scripts, and grades them by what they say", async () => {
    let page = await open("/links");
    const headline = await act(page.tabId, { action: "click", ref: page.ref("link", "关于发布2026年第一批补贴资金支付申请指南的通知") });
    assert.equal(headline.page.title, "/linked");
    page = await open("/links");
    const error = await refused("browser_action_forbidden", "act", { tabId: page.tabId, steps: [{ action: "click", ref: page.ref("link", "去付款") }] });
    assert.equal(error.host, "127.0.0.1");
    const removal = await propose(page.tabId, { action: "click", ref: page.ref("link", "删除") });
    const removed = await ok("perform", confirmed(removal));
    assert.deepEqual([removed.page.url, removed.page.title], [`${origin}/item/del?id=1`, "/item/del"]);
    page = await open("/links");
    const seen = await act(page.tabId, { action: "click", ref: page.ref("link", "看看") });
    assert.ok(seen.performed && seen.page.url.endsWith("#seen"), JSON.stringify(seen));
    assert.equal(await inPage("window.hits ?? 0"), 0);
    page = await open("/links");
    const liked = await ok("perform", confirmed(await propose(page.tabId, { action: "click", ref: page.ref("link", "点赞") })));
    assert.ok(liked.page.url.endsWith("#like"));
    assert.equal(await inPage("window.hits ?? 0"), 0);
    page = await open("/links");
    const tab = await act(page.tabId, { action: "click", ref: page.ref("tab", "商品评价") });
    assert.ok(tab.performed && tab.page.text.includes("评价已切换"), JSON.stringify(tab));
  });

  it("does not take a chat or multi-line box for a search box", async () => {
    const page = await open("/boxes");
    const refs = [...page.text.matchAll(/textbox[^\n]*?\[ref=(e\d+)\]/g)].map((match) => match[1]);
    assert.equal(refs.length, 4, page.text);
    for (const ref of refs.slice(0, 3)) await propose(page.tabId, { action: "press", ref, value: "Enter" });
    assert.equal((await act(page.tabId, { action: "press", ref: refs[3], value: "Enter" })).performed, true);
  });

  it("finishes its own card when filling moves a counter or a hint", async () => {
    const page = await open("/counter");
    const card = await propose(page.tabId, { action: "fill", ref: page.ref("textbox", "备注"), value: "abc" }, { action: "click", ref: page.ref("button", "保存") });
    const done = await ok("perform", confirmed(card));
    assert.equal(done.page.title, "SENT");
    assert.ok(done.page.text.includes("3/100"), done.page.text);
  });

  it("can be made to ask, never to skip asking", async () => {
    const page = await open("/search");
    const asked = await ok("act", { tabId: page.tabId, requireConfirmation: true, steps: [{ action: "fill", ref: page.ref("searchbox"), value: "13800000000" }] });
    assert.equal(asked.performed, false);
    assert.equal(asked.proposal.steps[0].value, "13800000000");
    await refused("invalid_request", "act", { tabId: page.tabId, direct: true, steps: [{ action: "click", ref: "e1" }] });
    await refused("browser_element_changed", "act", { tabId: page.tabId, steps: [{ action: "click", ref: "e999" }] });
  });

  it("shows a filled form on a card and runs it exactly once", async () => {
    const page = await open("/form");
    const steps = [{ action: "fill", ref: page.ref("textbox", "备注"), value: "周五送" }, { action: "select", ref: page.ref("combobox"), value: "加急 件" },
      { action: "check", ref: page.ref("checkbox"), value: "on" }, { action: "fill", ref: page.ref("textbox", "说明"), value: "两\n行" },
      { action: "click", ref: page.ref("button", "提交") }];
    await refused("invalid_request", "act", { tabId: page.tabId, steps: [{ action: "select", ref: page.ref("combobox"), value: "重复" }] });
    await refused("invalid_request", "act", { tabId: page.tabId, steps: [{ action: "fill", ref: page.ref("textbox", "备注"), value: "a\nb" }] });
    posts.length = 0;
    const card = await propose(page.tabId, ...steps);
    assert.deepEqual(posts, []);
    assert.equal(await inPage("document.querySelector('[name=memo]').value"), "", "nothing is filled before confirmation");
    assert.match(card.fingerprint, /^[0-9a-f]{64}$/);
    assert.deepEqual([card.host, card.formHost, card.title], [new URL(origin).host, null, "/form"]);
    assert.ok(Date.parse(card.expiresAt) > Date.now());
    assert.deepEqual(card.steps.map((s: any) => [s.action, s.name, s.value]), [["fill", "备注", "周五送"], ["select", "类型", "加急 件"],
      ["check", "含税", "on"], ["fill", "说明", "两\n行"], ["click", "提交", ""]]);
    assert.ok(card.steps[0].context.includes("商品甲"), JSON.stringify(card.steps));
    for (const step of card.steps) assert.ok(step.box.width > 0 && step.box.x < card.screenshot.width, JSON.stringify(step));
    assert.ok(card.screenshot.dataBase64.length > 100);

    const both = await Promise.all([call("perform", confirmed(card), "talk-a", "op-x"), call("perform", confirmed(card), "talk-a", "op-x")]);
    assert.deepEqual(both.map((r) => r.status).sort(), [200, 410], JSON.stringify(both.map((r) => r.body.error)));
    const done = both.find((r) => r.status === 200)!.body.result;
    assert.ok(done.performed && done.page.text.includes("received") && done.note === "", JSON.stringify(done));
    assert.equal(posts.length, 1);
    const sent: string = posts[0];
    for (const part of ["周五送", "t=加急+件", "c=on", "d=两"]) assert.ok(sent.includes(part), sent);
    await refused("browser_proposal_expired", "perform", confirmed(card));
  });

  it("does not run a card after the page, the element, the address or the time changed", async () => {
    const changes = ["document.querySelector('button').textContent='全部删除'", "document.querySelector('button').remove()",
      "history.pushState(0,'','/elsewhere')", "document.querySelector('form').action='/other'",
      "document.querySelector('td').prepend('乙 ')", "document.querySelector('button').style.display='none'"];
    for (const change of changes) {
      const page = await open("/form");
      const card = await propose(page.tabId, { action: "fill", ref: page.ref("textbox", "备注"), value: "x" }, { action: "click", ref: page.ref("button", "提交") });
      posts.length = 0;
      await inPage(change);
      const reply = await call("perform", confirmed(card), "talk-a", `op-${operation}`);
      assert.equal(reply.body.error?.code, "browser_element_changed", `${change}: ${JSON.stringify(reply.body).slice(0, 300)}`);
      await refused("browser_proposal_expired", "perform", confirmed(card));
      assert.deepEqual(posts, [], change);
    }
    let page = await open("/form");
    const step = () => ({ action: "click", ref: page.ref("button", "提交") });
    let card = await propose(page.tabId, step());
    await refused("browser_proposal_expired", "perform", { ...confirmed(card), fingerprint: "0".repeat(64) });
    await refused("browser_proposal_expired", "perform", confirmed(card));
    const first = await propose(page.tabId, step());
    card = await propose(page.tabId, step());
    await refused("browser_proposal_expired", "perform", confirmed(first));
    assert.equal((await call("perform", confirmed(card), "talk-b", "op-b")).body.error.code, "browser_proposal_expired");
    card = await propose(page.tabId, step());
    await ok("tabs", { action: "close", tabId: page.tabId });
    await refused("browser_proposal_expired", "perform", confirmed(card));
    page = await open("/form");
    card = await propose(page.tabId, step());
    await sleep(PROPOSAL_MS + 100);
    await refused("browser_proposal_expired", "perform", confirmed(card));
  });

  it("does not click a button that filling changed", async () => {
    let page = await open("/rename");
    const card = await propose(page.tabId, { action: "fill", ref: page.ref("textbox"), value: "1" }, { action: "click", ref: page.ref("button", "保存") });
    const error = await refused("browser_element_changed", "perform", confirmed(card));
    assert.match(error.message, /已填写 1 项，未执行最后一步/);
    assert.equal(await inPage("document.title"), "/rename");
    page = await open("/live");
    const live = await propose(page.tabId, { action: "fill", ref: page.ref("textbox"), value: "1" }, { action: "click", ref: page.ref("button", "确认") });
    await refused("browser_action_forbidden", "perform", confirmed(live));
  });

  it("refuses what only a person may do, and hides sensitive values", async () => {
    let page = await open("/things");
    for (const name of ["立即付款"]) await refused("browser_action_forbidden", "act", { tabId: page.tabId, steps: [{ action: "click", ref: page.ref("button", name) }] });
    for (const ref of [page.ref("button", "附件"), page.ref("button", "上传凭证")]) {
      await refused("browser_action_forbidden", "act", { tabId: page.tabId, steps: [{ action: "click", ref }] });
    }
    page = await open("/secret");
    await refused("browser_action_forbidden", "act", { tabId: page.tabId, steps: [{ action: "fill", ref: page.ref("textbox", "账号"), value: "u" }] });
    await refused("browser_action_forbidden", "act", { tabId: page.tabId, steps: [{ action: "click", ref: page.ref("button", "下一步") }] });
    const card = await propose(page.tabId, { action: "click", ref: page.ref("button", "删除 [已隐藏]") });
    assert.ok(!JSON.stringify({ ...card, screenshot: null }).includes("PAGESECRET7"), JSON.stringify({ ...card, screenshot: null }));
  });

  it("asks for containers and icon-less cases, and reports dialogs and closed windows", async () => {
    let page = await open("/things");
    const inner = await propose(page.tabId, { action: "click", ref: page.ref("button", "内层") });
    assert.equal(inner.steps[0].name, "内层");
    const open_ = await act(page.tabId, { action: "click", ref: page.ref("button", "更多筛选") });
    assert.equal(open_.performed, true);
    page = await open("/things");
    const dialog = await ok("perform", confirmed(await propose(page.tabId, { action: "click", ref: page.ref("button", "确认") })));
    assert.deepEqual(dialog.dialogs, [{ type: "alert", message: "hi 1" }, { type: "confirm", message: "sure?" }]);
    assert.equal(dialog.page.title, "DONE");
    page = await open("/things");
    const popup = await ok("perform", confirmed(await propose(page.tabId, { action: "click", ref: page.ref("button", "发布") })));
    assert.equal(popup.popupBlocked, true);
    assert.ok(popup.note.includes("新窗口"));
    page = await open("/things");
    const covered = await propose(page.tabId, { action: "click", ref: page.ref("button", "移除") });
    await inPage("document.body.insertAdjacentHTML('beforeend','<div style=\"position:fixed;inset:0\"></div>')");
    await refused("browser_element_changed", "perform", confirmed(covered));
  });

  it("works inside an embedded page", async () => {
    const page = await open("/frame");
    await refused("invalid_request", "act", { tabId: page.tabId, steps: [{ action: "click", ref: page.ref("iframe") }] });
    const ref = page.ref("button", "下一页");
    assert.match(ref, /^f\d+e\d+$/);
    const done = await act(page.tabId, { action: "click", ref });
    assert.ok(done.performed && done.page.text.includes("框内已点"), JSON.stringify(done));
    const again = await open("/frame");
    const card = await propose(again.tabId, { action: "click", ref: again.ref("button", "删除本行") });
    assert.ok(card.steps[0].box.width > 0);
    assert.ok((await ok("perform", confirmed(card))).performed);
  });

  it("names another submit host, and never says 'not done' after the last step", async () => {
    let page = await open("/away");
    const away = await propose(page.tabId, { action: "fill", ref: page.ref("textbox"), value: "hi" }, { action: "click", ref: page.ref("button", "发送") });
    assert.equal(away.formHost, "elsewhere.example.invalid");
    page = await open("/jump");
    const jumped = await ok("perform", confirmed(await propose(page.tabId, { action: "click", ref: page.ref("button", "保存") })));
    assert.deepEqual([jumped.performed, jumped.page], [true, null]);
    assert.ok(jumped.note.includes("不允许"), jumped.note);
    page = await open("/reset");
    posts.length = 0;
    const lost = await call("perform", confirmed(await propose(page.tabId, { action: "click", ref: page.ref("button", "保存") })), "talk-a", `op-${operation}`);
    assert.deepEqual([lost.status, lost.body.error?.code], [504, "browser_result_unknown"], JSON.stringify(lost.body));
    assert.ok(posts.length >= 1);
  });

  it("reports a sent step as performed when the answer is slow or the switch goes off", async () => {
    for (const off of [false, true]) {
      const page = await open("/slow");
      const card = await propose(page.tabId, { action: "click", ref: page.ref("button", "保存") });
      posts.length = 0;
      const running = call("perform", confirmed(card), "talk-a", `op-${operation}`);
      if (off) {
        for (let i = 0; i < 100 && !posts.length; i += 1) await sleep(30);
        await sleep(100);
        await ok("set_enabled", { enabled: false });
      }
      const reply = await running;
      const result = reply.body.result;
      // Either "performed, no page" or "unknown": never a code that means it did not happen.
      if (reply.status === 200) assert.ok(result.performed && result.page === null && result.note, JSON.stringify(reply.body));
      else assert.equal(reply.body.error.code, "browser_result_unknown", JSON.stringify(reply.body));
      assert.equal(posts.length, 1);
      if (off) await ok("set_enabled", { enabled: true });
    }
  });

  it("drops the card when switched off or restarted, and logs no content", async () => {
    let page = await open("/form");
    let card = await propose(page.tabId, { action: "click", ref: page.ref("button", "提交") });
    await ok("set_enabled", { enabled: false });
    await refused("browser_disabled", "perform", confirmed(card));
    await ok("set_enabled", { enabled: true });
    await refused("browser_proposal_expired", "perform", confirmed(card));
    page = await open("/form");
    card = await propose(page.tabId, { action: "click", ref: page.ref("button", "提交") });
    await stopService();
    await startService();
    await refused("browser_proposal_expired", "perform", confirmed(card));
    for (const word of ["周五送", "提交", origin, "talk-a"]) assert.ok(!output.includes(word), word);
  });
});
