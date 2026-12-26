// AI browser service: pure rules, then the real service with a headless Chrome on a throwaway
// data dir. Loopback pages only; nothing here touches another profile or the running stack.
import assert from "node:assert/strict";
import { execFileSync, spawn, type ChildProcess } from "node:child_process";
import { createHash, createHmac } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer, request as httpRequest, type Server } from "node:http";
import { connect, type AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { chromium } from "playwright-core";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SCRIPT = path.join(ROOT, "tools/mac/ai_browser_bridge.mjs");
const POLICY = path.join(ROOT, "tools/mac/ai_browser_policy.mjs");
const CONFIG = path.join(ROOT, "config/ai-browser-policy.json");
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const SECRET = "test-secret-".padEnd(48, "x");
const loadPolicy = () => import(pathToFileURL(POLICY).href);
const blocked: string[] = JSON.parse(readFileSync(CONFIG, "utf8")).blockedDocumentHosts;
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

describe("AI browser rules", () => {
  it("asks Chrome for a mock keychain only in a headless test run", async () => {
    const { testKeychainArguments } = await loadPolicy();
    const asked = { TERUISI_AI_BROWSER_TEST_MOCK_KEYCHAIN: "1" };
    // The real profile holds saved logins that a mock keychain cannot read: nothing by default.
    for (const [env, headless] of [[{}, false], [{}, true], [asked, false], [{ TERUISI_AI_BROWSER_TEST_MOCK_KEYCHAIN: "0" }, true]]) {
      assert.deepEqual(testKeychainArguments(env, headless), [], JSON.stringify([env, headless]));
    }
    assert.deepEqual(testKeychainArguments(asked, true), ["--use-mock-keychain"]);
    assert.doesNotMatch(readFileSync(SCRIPT, "utf8"), /use-mock-keychain/); // no other way in
  });
  it("treats every spelling of an internal address as internal", async () => {
    const { isInternalHost, parseWebUrl } = await loadPolicy();
    const internal = [
      "http://localhost/", "http://LOCALHOST./", "http://a.localhost/", "http://nas.local/", "http://x.lan/", "http://x.internal/",
      "http://x.home.arpa/", "http://x.test/", "http://router/", "http://127.0.0.1/", "http://127.1/", "http://2130706433/",
      "http://0x7f000001/", "http://0177.0.0.1/", "http://127.0.0.1./", "http://0.0.0.0/", "http://10.1.2.3/", "http://100.64.0.1/",
      "http://169.254.169.254/", "http://172.31.0.1/", "http://192.168.1.1/", "http://198.18.0.1/", "http://198.19.255.1/",
      "http://224.0.0.1/", "http://255.255.255.255/", "http://[::1]/", "http://[::]/", "http://[::ffff:127.0.0.1]/",
      "http://[::ffff:192.168.0.1]/", "http://[::127.0.0.1]/", "http://[fe80::1]/", "http://[fd00::1]/", "http://[fc00::1]/",
      "http://[ff02::1]/", "http://[64:ff9b::7f00:1]/", "http://[2002:c0a8:101::1]/", "http://[2001:db8::1]/",
    ];
    for (const raw of internal) assert.equal(isInternalHost(parseWebUrl(raw).hostname), true, raw);
    for (const raw of ["http://www.jd.com/", "https://item.jd.com/1.html", "http://8.8.8.8/", "http://172.32.0.1/",
      "http://[2606:4700::1111]/", "http://[::ffff:8.8.8.8]/", "http://locallan.com/", "http://test.example.com/"]) {
      assert.equal(isInternalHost(parseWebUrl(raw).hostname), false, raw);
    }
  });

  it("accepts only plain http(s) without credentials", async () => {
    const { parseWebUrl } = await loadPolicy();
    for (const raw of ["ftp://example.com/", "file:///etc/hosts", "javascript:alert(1)", "data:text/html,x", "chrome://settings",
      "http://user:pw@example.com/", "https://user@example.com/", "not a url", "", 7]) {
      assert.equal(parseWebUrl(raw), null, String(raw));
    }
  });

  it("accepts the proxy's virtual DNS range only as a lookup result", async () => {
    const { hasInternalAddress } = await loadPolicy();
    assert.equal(hasInternalAddress([{ address: "198.18.0.7" }]), false);
    assert.equal(hasInternalAddress([{ address: "93.184.216.34" }, { address: "10.0.0.1" }]), true);
    assert.equal(hasInternalAddress([{ address: "::1" }]), true);
  });

  it("judges IPv4-translated addresses by the embedded IPv4 address", async () => {
    const { hasInternalAddress, isInternalHost } = await loadPolicy();
    assert.equal(hasInternalAddress([{ address: "198.18.4.231" }, { address: "::ffff:0:c612:4e7" }]), false);
    for (const address of ["::ffff:0:7f00:1", "::ffff:0:c0a8:101", "::ffff:0:a00:1"]) {
      assert.equal(hasInternalAddress([{ address }]), true, address);
      assert.equal(hasInternalAddress([{ address: "198.18.4.231" }, { address }]), true, address);
    }
    for (const url of ["http://[::ffff:0:c612:4e7]/", "http://[::ffff:0:127.0.0.1]/"]) {
      assert.equal(isInternalHost(new URL(url).hostname), true, url);
    }
  });

  it("blocks back-ends by suffix and leaves public pages and lookalikes open", async () => {
    const { isBlockedDocumentHost } = await loadPolicy();
    for (const host of ["shop.jd.com", "passport.shop.jd.com", "PASSPORT.JDL.COM.", "myseller.taobao.com", "one.alimama.com",
      "web.jackyun.com", "jackyun.com", "www.alipay.com", "mybank.icbc.com.cn", "cashier.jd.com"]) {
      assert.equal(isBlockedDocumentHost(host, blocked), true, host);
    }
    for (const host of ["item.jd.com", "www.jd.com", "mall.jd.com", "detail.tmall.com", "www.taobao.com", "item.taobao.com",
      "evil-jd.com", "notshop.jd.com", "eshop.jd.com.example.com", "notjackyun.com", "jackyun.com.example.net"]) {
      assert.equal(isBlockedDocumentHost(host, blocked), false, host);
    }
  });

  it("masks secret parameter names and leaves ordinary ones, plain and encoded", async () => {
    const { redactQuery } = await loadPolicy();
    const secret = ["authorization", "auth", "authToken", "auth_code", "oauth_token", "key", "apiKey", "api_key", "apikey", "accessKey",
      "AccessKeyId", "appkey", "secret", "client_secret", "sign", "signature", "sid", "session", "sessionid", "JSESSIONID", "PHPSESSID",
      "token", "access_token", "_tb_token_", "ticket", "code", "verifyCode", "password", "pwd"];
    const harmless = ["keyword", "keywords", "keyWord", "author", "authorId", "author_id", "authority", "design", "monkey", "turkey",
      "inside", "resid", "signin", "q", "id", "skuId", "page"];
    for (const [name, masked] of [...secret.map((n) => [n, true]), ...harmless.map((n) => [n, false])] as [string, boolean][]) {
      for (const [before, expected] of [
        [`/s?${name}=VALUE&z=1`, `/s?${name}=***&z=1`],
        [`/s#${name}=VALUE`, `/s#${name}=***`],
        [`/s?r=%2Fb%3F${name}%3DVALUE%26z%3D1`, `/s?r=%2Fb%3F${name}%3D***%26z%3D1`],
        [`/s?r=/b?${name}=VALUE`, `/s?r=/b?${name}=***`],
      ]) assert.equal(redactQuery(before), masked ? expected : before, before);
    }
  });

  it("leaves buyer sign-in pages open and recognisable, and seller ones blocked", async () => {
    const { isBlockedDocumentHost, isLoginAddress } = await loadPolicy();
    for (const host of ["passport.jd.com", "plogin.m.jd.com", "login.taobao.com", "havanalogin.taobao.com", "login.tmall.com"]) {
      assert.equal(isBlockedDocumentHost(host, blocked), false, host);
      assert.equal(isLoginAddress(`https://${host}/x`), true, host);
    }
    for (const host of ["passport.shop.jd.com", "loginmyseller.taobao.com", "passport.jdl.com", "pass.alimama.com"]) {
      assert.equal(isBlockedDocumentHost(host, blocked), true, host);
    }
    assert.equal(isLoginAddress("https://item.jd.com/100.html"), false);
  });

  it("looks every host up once, and does not wait for or refuse on a slow or failed lookup", async () => {
    const { createResolver, createUrlGate } = await loadPolicy();
    const calls: string[] = [];
    let finishSlow: (value: unknown) => void = () => {};
    const resolvesInternal = createResolver({ waitMs: 50, lookup: (host: string) => {
      calls.push(host);
      if (host === "slow.example.com") return new Promise((resolve) => { finishSlow = resolve; });
      if (host === "broken.example.com") return Promise.reject(new Error("no"));
      return Promise.resolve([{ address: host === "rebind.example.com" ? "192.168.1.1" : "198.18.0.9" }]);
    } });
    const gate = createUrlGate({ blockedHosts: blocked, resolvesInternal });
    // A subresource (no document flag) to a public name that resolves inward is refused.
    assert.equal(await gate("https://rebind.example.com/img.png"), false);
    assert.equal(await gate("wss://rebind.example.com/s"), false);
    assert.deepEqual(await Promise.all([1, 2, 3].map(() => gate("https://cdn.example.com/a.js"))), [true, true, true]);
    assert.equal(await gate("https://broken.example.com/"), true);
    assert.deepEqual(await Promise.all([1, 2].map(() => gate("https://slow.example.com/"))), [true, true]);
    const started = Date.now();
    assert.equal(await gate("https://slow.example.com/"), true);
    assert.ok(Date.now() - started < 40, "a lookup already known to be slow is not waited for again");
    finishSlow([{ address: "10.0.0.1" }]);
    await sleep(5);
    assert.equal(await gate("https://slow.example.com/"), false);
    assert.deepEqual(calls, ["rebind.example.com", "cdn.example.com", "broken.example.com", "slow.example.com"]);
  });

  it("redacts secret query values, including fragments and encoded ones", async () => {
    const { redactQuery } = await loadPolicy();
    const out = redactQuery("/a?access_token=AAA&q=keep#sessionId=BBB x?sign=CCC&apiKey=DDD&r=%2Fb%3Fticket%3DEEE%26n%3D1");
    for (const secret of ["AAA", "BBB", "CCC", "DDD", "EEE"]) assert.ok(!out.includes(secret), out);
    assert.ok(out.includes("q=keep") && out.includes("n%3D1"), out);
  });

  it("takes only a plain public DNS name as a host to show", async () => {
    const { parsePublicHost } = await loadPolicy();
    assert.equal(parsePublicHost("Item.JD.com"), "item.jd.com");
    assert.equal(parsePublicHost("xn--fiqs8s.example.cn"), "xn--fiqs8s.example.cn");
    for (const raw of ["", "jd", "jd.com.", "jd.com:443", "jd.com/path", "a@jd.com", "https://jd.com", "jd.com?x=1", "jd.com#x",
      "a b.com", "%6ad.com", "中国.cn", "127.0.0.1", "127.1", "0x7f.0.0.1", "8.8.8.8", "[::1]", "localhost", "a.localhost",
      "nas.local", "x.internal", "x.home.arpa", "x.test", "x.lan", "-a.com", `${"a".repeat(64)}.com`, 7, null, ["jd.com"]]) {
      assert.equal(parsePublicHost(raw), null, String(raw));
    }
  });

  it("releases an idle occupant, refuses a second one and limits steps", async () => {
    const { Occupancy } = await loadPolicy();
    let now = 0;
    const occupancy = new Occupancy({ now: () => now, idleMs: 600_000, stepLimit: 2 });
    occupancy.acquire("a", "op1");
    assert.throws(() => occupancy.acquire("b", "op2"), (error: { code: string; extra: unknown }) => {
      assert.equal(error.code, "browser_busy");
      assert.deepEqual(error.extra, { holder: "a", operationId: "op1" });
      return true;
    });
    now = 599_999;
    assert.equal(occupancy.expire(), null);
    now = 600_000;
    assert.equal(occupancy.expire(), "a");
    occupancy.acquire("b", "op2");
    assert.equal(occupancy.release("a"), false);
    assert.equal(occupancy.release("b"), true);
    occupancy.countStep("op3");
    occupancy.countStep("op3");
    assert.throws(() => occupancy.countStep("op3"), { code: "browser_step_limit" });
    occupancy.countStep("op4");
  });

  it("matches only its own Chrome main process, argument for argument", async () => {
    const { isOwnBrowserCommand } = await loadPolicy();
    const dir = "/Users/u/Library/Application Support/TeruisiMac/ai-browser";
    const line = (data: string, port: string, extra = "") => `${CHROME} --remote-debugging-port=${port} --user-data-dir=${data}${extra} --no-first-run`;
    assert.equal(isOwnBrowserCommand(line(dir, "9450"), dir, 9450), true);
    assert.equal(isOwnBrowserCommand(line(dir, "94501"), dir, 9450), false);
    assert.equal(isOwnBrowserCommand(line(`${dir}-copy`, "9450"), dir, 9450), false);
    assert.equal(isOwnBrowserCommand(line(`${dir}/x`, "9450"), dir, 9450), false);
    assert.equal(isOwnBrowserCommand(line(dir, "9450", " extra"), dir, 9450), false);
    assert.equal(isOwnBrowserCommand(line(dir, "9450", " --type=renderer"), dir, 9450), false);
    assert.equal(isOwnBrowserCommand(`/bin/sh -c ${line(dir, "9450")}`, dir, 9450), false);
  });

  it("keeps IPv6 resolver patterns from matching ordinary host:port names", async () => {
    const { hostResolverRules } = await loadPolicy();
    const patterns: string[] = hostResolverRules().split(", ").map((rule: string) => rule.split(" ")[1]);
    const matches = (value: string) => patterns.some((p) => new RegExp(`^${p.replace(/[.[\]]/g, "\\$&").replaceAll("*", ".*")}$`).test(value));
    for (const value of ["fcbarcelona.com:443", "fd.example.com:80", "www.jd.com:443", "example.com"]) assert.equal(matches(value), false, value);
    for (const value of ["::1", "fe80::1", "fd00::2", "::ffff:7f00:1", "127.0.0.1", "nas.local"]) assert.equal(matches(value), true, value);
  });

  it("hides inputs that cannot be checked and repeated secret values", async () => {
    const { maskSnapshot } = await loadPolicy();
    const masked = maskSnapshot([
      "- generic [ref=e1]:",
      '  - textbox "a" [ref=e2]: topsecret',
      '  - textbox "no ref": "998877"',
      '  - combobox "card" [ref=e3]:',
      '    - option "07" [selected]',
      "  - text: copy topsecret",
      '  - textbox "plain" [ref=e4]: shown',
    ].join("\n"), { hiddenRefs: new Set(["e2", "e3"]), secrets: ["topsecret"] });
    for (const value of ["topsecret", "998877", "07"]) assert.ok(!masked.includes(value), masked);
    assert.ok(masked.includes("shown"));
  });
});

type Reply = { status: number; body: { ok?: boolean; result?: any; error?: any; codeDigest?: string; pid?: number } }; // eslint-disable-line @typescript-eslint/no-explicit-any

async function listen(server: Server, host: string) {
  await new Promise<void>((resolve) => server.listen(0, host, resolve));
  return (server.address() as AddressInfo).port;
}
async function freePort() {
  const probe = createServer();
  const port = await listen(probe, "127.0.0.1");
  await new Promise((resolve) => probe.close(resolve));
  return port;
}
const listenerPids = (port: number): number[] => {
  try {
    return execFileSync("/usr/sbin/lsof", ["-nP", "-t", `-iTCP:${port}`, "-sTCP:LISTEN"]).toString().split(/\s+/).filter(Boolean).map(Number);
  } catch { return []; }
};

describe("AI browser service (headless Chrome)", { skip: !existsSync(CHROME) && "Google Chrome is not installed", timeout: 90_000 }, () => {
  let dir = "", port = 0, cdpPort = 0, service: ChildProcess, output = "";
  let origin = "", internalPort = 0, internalHits = 0;
  const servers: Server[] = [];
  const hung: { destroy(): void }[] = [];

  const environment = (extra: Record<string, string> = {}) => ({
    PATH: process.env.PATH ?? "", HOME: process.env.HOME ?? "",
    TERUISI_AI_BROWSER_PORT: String(port), TERUISI_AI_BROWSER_SECRET: SECRET,
    TERUISI_AI_BROWSER_DATA_DIR: path.join(dir, "data"), TERUISI_AI_BROWSER_STATE: path.join(dir, "run/state.json"),
    TERUISI_AI_BROWSER_CDP_PORT: String(cdpPort), TERUISI_AI_BROWSER_HEADLESS: "1",
    TERUISI_AI_BROWSER_TEST_MOCK_KEYCHAIN: "1", // a throwaway profile under dir
    TERUISI_AI_BROWSER_TEST_ALLOW_ORIGIN: origin, TERUISI_AI_BROWSER_TEST_TIMEOUT_MS: "8000", ...extra,
  });

  function raw(method: string, urlPath: string, body: string, headers: Record<string, string>): Promise<Reply> {
    return new Promise((resolve, reject) => {
      const outgoing = httpRequest({ host: "127.0.0.1", port, path: urlPath, method, headers }, (response) => {
        let text = "";
        response.on("data", (chunk) => { text += chunk; });
        response.on("end", () => {
          try { resolve({ status: response.statusCode ?? 0, body: JSON.parse(text) }); } catch { reject(new Error(`bad reply ${response.statusCode}: ${text.slice(0, 80)} port=${port} cdp=${cdpPort} ${output}`)); }
        });
      });
      outgoing.on("error", reject);
      outgoing.end(body);
    });
  }
  function signed(body: string, ts = Math.floor(Date.now() / 1000), secret = SECRET) {
    return { "x-teruisi-timestamp": String(ts), "x-teruisi-signature": createHmac("sha256", secret).update(`${ts}\n${body}`).digest("hex") };
  }
  function call(command: string, params: object = {}, holder = "talk-a", operationId = "op-a") {
    const body = JSON.stringify({ command, params, holder, operationId });
    return raw("POST", "/v1/browser", body, signed(body));
  }
  async function ok(command: string, params: object = {}, holder?: string, operationId?: string) {
    const reply = await call(command, params, holder, operationId);
    assert.equal(reply.status, 200, `${command}: ${JSON.stringify(reply.body)}`);
    return reply.body.result;
  }
  async function refused(code: string, command: string, params: object = {}, holder?: string, operationId?: string) {
    const reply = await call(command, params, holder, operationId);
    assert.equal(reply.body.error?.code, code, `${command}: ${JSON.stringify(reply.body).slice(0, 600)}`);
    return reply.body.error;
  }

  async function startService() {
    service = spawn(process.execPath, [SCRIPT], { env: environment() as unknown as NodeJS.ProcessEnv, stdio: ["ignore", "pipe", "pipe"] });
    service.stdout?.on("data", (chunk) => { output += chunk; });
    service.stderr?.on("data", (chunk) => { output += chunk; });
    for (let i = 0; i < 80; i += 1) {
      if (await raw("GET", "/health", "", {}).then(() => true, () => false)) return;
      await sleep(100);
    }
    throw new Error(`service did not start: ${output}`);
  }
  const exited = (child: ChildProcess) => (child.exitCode !== null || child.signalCode !== null
    ? Promise.resolve() : new Promise((resolve) => child.once("exit", resolve)));
  /** Chrome processes started for this run's temporary data dir, and nothing else. */
  const ownChrome = (): number[] => execFileSync("/bin/ps", ["-axww", "-o", "pid=,command="]).toString().split("\n")
    .filter((line) => dir && line.includes(`--user-data-dir=${path.join(dir, "data")} `) && !line.includes("--type="))
    .map((line) => Number(line.trim().split(" ")[0]));
  /** A second CDP client, to look into the browser from outside the service. */
  async function peek<T>(look: (pages: import("playwright-core").Page[]) => Promise<T>) {
    const browser = await chromium.connectOverCDP(`http://127.0.0.1:${cdpPort}`);
    try { return await look(browser.contexts()[0].pages()); } finally { await browser.close(); }
  }

  const PAGES: Record<string, string> = {
    "/": `<title>Home</title><h1>hello</h1><a href="/x?token=LINKSECRET&q=visible">link</a>`,
    "/secrets": `<title>Sign in</title>
      <label>密码<input type=password value="pw-Secret'1\\"x"></label>
      <input aria-label="otp" style="pointer-events:none" value="OTPSECRET1">
      <input autocomplete="one-time-code" value="ONETIME222">
      <input autocomplete="cc-number" value="4111000011112222">
      <select autocomplete="cc-exp-month"><option>EXPMONTH9</option></select>
      <label>校验码<input value="LABELCODE3"></label>
      <div id=host></div><div id=echo></div><div contenteditable id="password-box">EDITSECRET4</div>
      <iframe srcdoc="<input type=password value=INFRAME555>"></iframe>
      <label>商品名<input value="visible-value"></label>
      <script>host.attachShadow({mode:"open"}).innerHTML='<input name=passwd value=SHADOW666>';echo.textContent="echo OTPSECRET1";</script>`,
    "/long": `<title>long</title>${Array.from({ length: 900 }, (_, i) => `<p>line ${i} of a long page with words</p>`).join("")}`,
    "/dialog": `<title>dialog</title><script>alert("a");confirm("b")</script><p>after dialog</p>`,
  };
  const internals = (q: number) => `<title>internals</title><p id=out></p>
    <iframe src="http://localhost:${q}/frame"></iframe><iframe src="http://passport.shop.jd.com/never-requested"></iframe>
    <img src="http://127.0.0.1:${q}/img"><link rel=preconnect href="http://10.255.255.1">
    <script>
    const say = (t) => out.append(t + " ");
    for (const host of ["127.0.0.1", "[::1]", "localhost"]) fetch("http://" + host + ":${q}/fetch", {mode:"no-cors"}).then(() => say("LEAK-fetch"), () => say("fetch-blocked"));
    try { new WebSocket("ws://localhost:${q}/ws"); say("LEAK-ws"); } catch { say("ws-blocked"); }
    const code = "let n=0;for(const u of ['ws://[::1]:${q}/w','ws://localhost:${q}/w']){const s=new WebSocket(u);s.onopen=s.onerror=()=>{if(++n===2)fetch('http://127.0.0.1:${q}/wf',{mode:'no-cors'}).then(()=>postMessage('LEAK-worker'),()=>postMessage('worker-blocked'))}}";
    new Worker(URL.createObjectURL(new Blob([code]))).onmessage = (e) => say(e.data);
    navigator.serviceWorker.register("/sw.js").then(() => navigator.serviceWorker.ready).then((r) => r.active.postMessage(1));
    navigator.serviceWorker.onmessage = (e) => say(e.data);
    </script>`;

  before(async () => {
    dir = await mkdtemp(path.join(tmpdir(), "ai-browser-test-"));
    const internal = createServer((_request, response) => { internalHits += 1; response.end("INTERNAL"); });
    internal.on("upgrade", (_request, socket) => { internalHits += 1; socket.destroy(); });
    internalPort = await listen(internal, "::");
    const site = createServer((request, response) => {
      const url = new URL(request.url ?? "/", "http://x");
      const html = (body: string, headers: Record<string, string> = {}) => {
        response.writeHead(200, { "content-type": "text/html; charset=utf-8", ...headers });
        response.end(`<!doctype html><meta charset=utf-8>${body}`);
      };
      const jump = (location: string) => { response.writeHead(302, { location }); response.end(); };
      if (url.pathname === "/hang") { hung.push(request.socket); return; }
      if (url.pathname === "/jump-internal") return jump(`http://127.0.0.1:${internalPort}/redirected`);
      if (url.pathname === "/jump-seller") return jump("http://passport.shop.jd.com/never-requested");
      if (url.pathname === "/refresh") return html(`<p>first</p><meta http-equiv=refresh content="1;url=http://localhost:${internalPort}/meta">`);
      if (url.pathname === "/download") { response.writeHead(200, { "content-disposition": "attachment; filename=a.csv" }); response.end("a,b"); return; }
      if (url.pathname === "/to-signin") return jump("/signin?returnUrl=x");
      if (url.pathname === "/signin") return html("<p>scan to sign in</p>");
      if (url.pathname === "/login") return html("<p>set</p>", { "set-cookie": "who=member; Path=/; HttpOnly" });
      if (url.pathname === "/me") return html(`<p>${request.headers.cookie?.includes("who=member") ? "logged-in" : "anonymous"}</p>`);
      if (url.pathname === "/shot") return html(`<title>shot</title><p>${url.searchParams.get("note")}</p><input type=password value="${url.searchParams.get("p")}"><iframe srcdoc="<input type=password value='${url.searchParams.get("p")}'>"></iframe>`);
      if (url.pathname === "/internals") return html(internals(internalPort));
      if (url.pathname === "/sw.js") {
        response.writeHead(200, { "content-type": "text/javascript" });
        response.end(`onmessage = async (e) => { try { await fetch("http://localhost:${internalPort}/sw", {mode:"no-cors"}); e.source.postMessage("LEAK-sw"); } catch { e.source.postMessage("sw-blocked"); } };`);
        return;
      }
      html(PAGES[url.pathname] ?? "<p>other</p>");
    });
    origin = `http://127.0.0.1:${await listen(site, "127.0.0.1")}`;
    servers.push(site, internal);
    port = await freePort();
    cdpPort = await freePort();
    await startService();
  });

  after(async () => {
    if (service && service.exitCode === null) { service.kill("SIGTERM"); await Promise.race([exited(service), sleep(9000)]); }
    if (service && service.exitCode === null) service.kill("SIGKILL");
    for (const pid of ownChrome()) { try { process.kill(pid, "SIGKILL"); } catch { /* gone */ } }
    for (const socket of hung) socket.destroy();
    for (const server of servers) { server.closeAllConnections(); server.close(); }
    await sleep(300);
    if (dir) await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
  });

  it("answers health with a digest of its code and policy", async () => {
    const { body } = await raw("GET", "/health", "", {});
    const digest = [SCRIPT, POLICY, CONFIG].reduce((hash, file) => hash.update(readFileSync(file)), createHash("sha256")).digest("hex");
    assert.deepEqual(body, { ok: true, pid: service.pid, port, codeDigest: digest });
  });

  it("rejects bad signatures, stale requests, browsers and foreign hosts", async () => {
    const body = JSON.stringify({ command: "status" });
    const good = signed(body);
    for (const headers of [{}, signed(body, undefined, "y".repeat(48)), signed(body, Math.floor(Date.now() / 1000) - 200),
      { ...good, origin: "http://evil.example" }, { ...good, origin: "null" }]) {
      const reply = await raw("POST", "/v1/browser", body, headers as Record<string, string>);
      assert.equal(reply.status, 403, JSON.stringify(headers));
      assert.equal(reply.body.error.code, "invalid_signature");
    }
    assert.equal((await raw("GET", "/health", "", { origin: "http://evil.example" })).status, 403);
    // A foreign Host header (DNS rebinding) is written by hand: Node's client refuses to send one.
    const withHost = (host: string) => new Promise<string>((resolve, reject) => {
      const socket = connect(port, "127.0.0.1", () => socket.write(`GET /health HTTP/1.1\r\nHost: ${host}\r\nConnection: close\r\n\r\n`));
      let text = "";
      socket.on("data", (chunk) => { text += chunk; });
      socket.on("end", () => resolve(text.split(" ")[1]));
      socket.on("error", reject);
    });
    assert.equal(await withHost("evil.example"), "403");
    assert.equal(await withHost(`127.0.0.1:${port + 1}`), "403");
    assert.equal(await withHost(`localhost:${port}`), "200");
    assert.equal((await raw("POST", "/v1/browser", body, signed(body) )).status, 200);
    const large = JSON.stringify({ command: "status", pad: "x".repeat(70_000) });
    assert.equal((await raw("POST", "/v1/browser", large, signed(large))).body.error.code, "invalid_request");
    await refused("invalid_request", "click", {});
  });

  it("does nothing while switched off", async () => {
    assert.deepEqual(await ok("status"), { enabled: false, running: false, busy: false, tabs: 0 });
    for (const command of ["open", "read", "screenshot", "tabs", "show"]) await refused("browser_disabled", command, { url: `${origin}/` });
    assert.equal(ownChrome().length, 0);
    assert.equal((await ok("set_enabled", { enabled: true })).enabled, true);
  });

  it("refuses a bad host to show before any browser starts", async () => {
    for (const host of ["", "jd", "item.jd.com:443", "item.jd.com/x", "u@item.jd.com", null, 7, "127.0.0.1", "localhost", "nas.local", "[::1]"]) {
      await refused("invalid_request", "show", { host });
    }
    assert.equal(ownChrome().length, 0);
  });

  it("shows a host in a tab of the user's own, without waiting and out of the AI's reach", async () => {
    const started = Date.now();
    await ok("show", { host: "Show-Target.invalid" });
    assert.ok(Date.now() - started < 10_000);
    const targets = async () => (await (await fetch(`http://127.0.0.1:${cdpPort}/json/list`)).json()) as { id: string; type: string; url: string }[];
    let shown: { id: string; url: string } | undefined;
    for (let i = 0; i < 40 && !shown; i += 1) {
      await sleep(250);
      shown = (await targets()).find((target) => target.type === "page" && /show-target\.invalid|chromewebdata/.test(target.url));
    }
    assert.ok(shown, JSON.stringify((await targets()).map((target) => [target.type, target.url])));
    assert.deepEqual((await ok("tabs", { action: "list" })).tabs, []);
    await refused("browser_tab_not_found", "read", { tabId: shown.id });
    assert.equal((await ok("status")).tabs, 0);
    await ok("release");
    // Releasing closes only AI tabs; close this one so later tests start clean.
    assert.ok((await targets()).some((target) => target.id === shown.id));
    await fetch(`http://127.0.0.1:${cdpPort}/json/close/${shown.id}`);
  });

  it("opens a page, gives one conversation the browser and redacts queries", async () => {
    const page = await ok("open", { url: `${origin}/?sid=URLSECRET` });
    assert.match(page.tabId, /^tab_[0-9a-f]{24}$/);
    assert.equal(page.title, "Home");
    assert.ok(page.text.includes("hello") && page.text.includes("q=visible"), page.text);
    assert.ok(!JSON.stringify(page).includes("LINKSECRET") && !JSON.stringify(page).includes("URLSECRET"), JSON.stringify(page));
    assert.equal(page.nextOffset, null);
    const busy = await refused("browser_busy", "open", { url: `${origin}/` }, "talk-b", "op-b");
    assert.deepEqual([busy.holder, busy.operationId], ["talk-a", "op-a"]);
    await ok("release", {}, "talk-b", "op-b");
    assert.equal((await ok("status")).busy, true);
    await refused("browser_url_blocked", "open", { url: "http://localhost:1/" });
    await refused("browser_url_blocked", "open", { url: "https://passport.shop.jd.com/" });
    await refused("browser_url_blocked", "open", { url: "file:///etc/hosts" });
    await ok("release");
    assert.deepEqual(await ok("status"), { enabled: true, running: true, busy: false, tabs: 0 });
    await refused("browser_tab_not_found", "read", { tabId: page.tabId }, "talk-b", "op-b");
    await ok("release", {}, "talk-b", "op-b");
  });

  it("refuses downloads", async () => {
    const error = await refused("browser_page_failed", "open", { url: `${origin}/download` });
    assert.match(error.message, /下载/);
    assert.equal((await ok("tabs", { action: "list" })).tabs.length, 0);
  });

  it("never returns sensitive values", async () => {
    const page = await ok("open", { url: `${origin}/secrets` });
    const all = JSON.stringify(page) + JSON.stringify(await ok("read", { tabId: page.tabId })) + JSON.stringify(await ok("tabs", { action: "list" }));
    for (const secret of ["pw-Secret", "OTPSECRET1", "ONETIME222", "4111000011112222", "EXPMONTH9", "LABELCODE3", "EDITSECRET4", "INFRAME555", "SHADOW666"]) {
      assert.ok(!all.includes(secret), `${secret} leaked: ${page.text}`);
    }
    assert.ok(page.text.includes("visible-value"), page.text);
    assert.equal(page.needsLogin, true);
    await ok("tabs", { action: "close", tabId: page.tabId });
  });

  it("masks sensitive fields in screenshots, inside frames too", async () => {
    const shot = async (secret: string, note: string) => {
      const page = await ok("open", { url: `${origin}/shot?p=${secret}&note=${note}` });
      const image = await ok("screenshot", { tabId: page.tabId });
      await ok("tabs", { action: "close", tabId: page.tabId });
      assert.equal(image.mimeType, "image/png");
      assert.ok(image.width > 0 && image.height > 0 && image.dataBase64.length > 100);
      return image.dataBase64;
    };
    const first = await shot("aa", "same");
    assert.equal(await shot("bbbbbbbbbbbbbbbb", "same"), first);
    assert.notEqual(await shot("aa", "different"), first);
  });

  it("pages through a long snapshot without reading the page again", async () => {
    const page = await ok("open", { url: `${origin}/long` });
    assert.ok(page.totalCharacters > 24_000);
    assert.equal(page.nextOffset, page.text.length);
    await peek(async (pages) => { await pages.find((p) => p.url().endsWith("/long"))!.evaluate("document.body.textContent = 'changed'"); });
    let text = page.text;
    for (let offset = page.nextOffset; offset !== null;) {
      const next = await ok("read", { tabId: page.tabId, offset });
      text += next.text;
      offset = next.nextOffset;
    }
    assert.equal(text.length, page.totalCharacters);
    assert.ok(text.includes("line 899"));
    assert.ok((await ok("read", { tabId: page.tabId })).text.includes("changed"));
    await refused("invalid_request", "read", { tabId: page.tabId, offset: 5, action: "reload" });
    for (const action of ["scroll_down", "scroll_up", "bottom", "top", "reload"]) await ok("read", { tabId: page.tabId, action });
    await refused("invalid_request", "read", { tabId: page.tabId, action: "back" });
    await refused("invalid_request", "read", { tabId: page.tabId, action: "click" });
    await ok("release");
  });

  it("cancels dialogs", async () => {
    assert.ok((await ok("open", { url: `${origin}/dialog` }, "talk-a", "op-dialog")).text.includes("after dialog"));
    await ok("release");
  });

  it("blocks internal addresses from redirects, frames, fetch, sockets and workers", async () => {
    await refused("browser_url_blocked", "open", { url: `${origin}/jump-internal` }, "talk-a", "op-net");
    await refused("browser_url_blocked", "open", { url: `${origin}/jump-seller` }, "talk-a", "op-net");
    const page = await ok("open", { url: `${origin}/internals` }, "talk-a", "op-net");
    let text = "";
    for (let i = 0; i < 20 && !(text.includes("worker-blocked") && text.includes("sw-blocked")); i += 1) {
      await sleep(200);
      text = (await ok("read", { tabId: page.tabId }, "talk-a", "op-net")).text;
    }
    for (const marker of ["fetch-blocked", "ws-blocked", "worker-blocked", "sw-blocked"]) assert.ok(text.includes(marker), `${marker}: ${text}`);
    assert.ok(!text.includes("LEAK") && !text.includes("INTERNAL"), text);
    const moved = await ok("open", { url: `${origin}/refresh` }, "talk-a", "op-net");
    await sleep(1500);
    await refused("browser_url_blocked", "read", { tabId: moved.tabId }, "talk-a", "op-net");
    assert.equal(internalHits, 0);
    await ok("release");
  });

  it("closes windows opened by an AI tab and leaves the user's own tab to the user", async () => {
    await ok("show");
    const page = await ok("open", { url: `${origin}/` }, "talk-a", "op-popup");
    await peek(async (pages) => {
      const ai = pages.find((p) => p.url() === `${origin}/`)!;
      const opened: string[] = [];
      ai.context().on("page", (p) => opened.push(p.url()));
      assert.equal(await ai.evaluate("!!window.open('/popup-one')"), true);
      await ai.evaluate("window.open('/popup-two', '_blank', 'noopener')");
      await sleep(500);
      assert.equal(opened.length, 2, "both windows must really have opened");
    });
    await sleep(800);
    await peek(async (pages) => {
      assert.deepEqual(pages.map((p) => p.url()).filter((u) => u.includes("popup")), []);
      // The tab from `show` can still be used by the person, but not reach internal addresses.
      const user = pages.find((p) => p.url() === "about:blank")!;
      await user.goto(`${origin}/me`);
      await assert.rejects(user.goto(`http://localhost:${internalPort}/from-user`));
    });
    assert.deepEqual((await ok("tabs", { action: "list" })).tabs.map((tab: { tabId: string }) => tab.tabId), [page.tabId]);
    assert.equal(internalHits, 0);
    await ok("release");
  });

  it("limits tabs and steps", async () => {
    for (let i = 0; i < 5; i += 1) await ok("open", { url: `${origin}/` }, "talk-a", "op-tabs");
    await refused("browser_step_limit", "open", { url: `${origin}/` }, "talk-a", "op-tabs");
    for (let i = 0; i < 60; i += 1) await ok("tabs", { action: "list" }, "talk-a", "op-steps");
    await refused("browser_step_limit", "tabs", { action: "list" }, "talk-a", "op-steps");
    await ok("release");
  });

  it("abandons a command that runs out of time and keeps serving", async () => {
    const waiting = call("open", { url: `${origin}/hang` }, "talk-a", "op-hang");
    const reply = await waiting;
    assert.equal(reply.body.error?.code, "browser_timeout", JSON.stringify(reply.body));
    assert.equal(reply.status, 504);
    assert.equal((await ok("status")).tabs, 0);
    await peek(async (pages) => assert.deepEqual(pages.filter((p) => p.url().includes("hang")), []));
    await ok("release");
  });

  it("keeps the login across a restart of the browser, and recovers when it is killed", async () => {
    await ok("open", { url: `${origin}/login` }, "talk-a", "op-login");
    const before = ownChrome();
    assert.equal(before.length, 1);
    assert.deepEqual(await ok("set_enabled", { enabled: false }), { enabled: false, running: false, busy: false, tabs: 0 });
    assert.equal(ownChrome().length, 0);
    await ok("set_enabled", { enabled: true });
    assert.ok((await ok("open", { url: `${origin}/me` }, "talk-a", "op-login")).text.includes("logged-in"));
    for (const pid of ownChrome()) process.kill(pid, "SIGKILL");
    await sleep(800);
    assert.ok((await ok("open", { url: `${origin}/` }, "talk-a", "op-login")).text.includes("hello"));
    await ok("release");
  });

  const timed = async <T>(work: Promise<T>) => {
    const started = Date.now();
    return { value: await work, ms: Date.now() - started };
  };
  /** A command that stays running: the page never answers. */
  const startHanging = async (operationId: string) => {
    const seen = hung.length;
    const reply = call("open", { url: `${origin}/hang` }, "talk-a", operationId);
    for (let i = 0; i < 100 && hung.length === seen; i += 1) await sleep(30);
    assert.ok(hung.length > seen, "the slow page was requested");
    return { reply };
  };
  const noChrome = async () => {
    for (let i = 0; i < 80 && ownChrome().length; i += 1) await sleep(100);
    assert.deepEqual(ownChrome(), []);
  };

  it("reports a sign-in redirect as a page that needs login", async () => {
    const page = await ok("open", { url: `${origin}/to-signin` }, "talk-a", "op-signin");
    assert.equal(page.needsLogin, true);
    assert.ok(page.text.includes("scan to sign in"));
    await ok("release");
  });

  it("answers status and switches off while a command is running and others are queued", async () => {
    const running = await startHanging("op-off");
    const queued = [call("open", { url: `${origin}/` }, "talk-a", "op-off"), call("tabs", { action: "list" }, "talk-a", "op-off")];
    const state = await timed(ok("status"));
    assert.ok(state.ms < 2000, `status took ${state.ms} ms`);
    assert.equal(state.value.busy, true);
    const off = await timed(ok("set_enabled", { enabled: false }));
    assert.ok(off.ms < 3000, `switch-off took ${off.ms} ms`);
    assert.equal(off.value.enabled, false);
    const replies = await timed(Promise.all([running.reply, ...queued]));
    assert.ok(replies.ms < 1500, `commands took ${replies.ms} ms`);
    assert.deepEqual(replies.value.map((r) => r.body.error?.code), Array(3).fill("browser_disabled"));
    await noChrome();
    assert.deepEqual(await ok("status"), { enabled: false, running: false, busy: false, tabs: 0 });
  });

  it("leaves no browser behind when switched off during a launch", async () => {
    for (const delay of [0, 60, 250, 600]) {
      await ok("set_enabled", { enabled: true });
      await noChrome();
      const opening = call("open", { url: `${origin}/` }, "talk-a", `op-launch-${delay}`);
      await sleep(delay);
      const off = await timed(ok("set_enabled", { enabled: false }));
      assert.ok(off.ms < 3500, `switch-off took ${off.ms} ms`);
      const reply = await opening;
      // A launch that finished before the switch-off may have answered already.
      if (reply.status !== 200) assert.equal(reply.body.error.code, "browser_disabled", JSON.stringify(reply.body));
      await noChrome();
      await sleep(500);
      assert.deepEqual(ownChrome(), [], `after ${delay} ms`);
      const state = await ok("status");
      assert.deepEqual([state.enabled, state.tabs, state.busy], [false, 0, false]);
    }
  });

  it("ends switched on and working when switched on right after off", async () => {
    await ok("set_enabled", { enabled: true });
    const running = await startHanging("op-flip");
    const off = ok("set_enabled", { enabled: false });
    await sleep(20);
    const on = ok("set_enabled", { enabled: true });
    await Promise.all([off, on]);
    assert.equal((await running.reply).body.error?.code, "browser_disabled");
    assert.equal((await ok("status")).enabled, true);
    assert.ok((await ok("open", { url: `${origin}/` }, "talk-a", "op-flip")).text.includes("hello"));
    assert.equal(ownChrome().length, 1);
    await ok("release");
  });

  it("keeps the login when the person quits the AI browser", async () => {
    await ok("open", { url: `${origin}/login` }, "talk-a", "op-quit");
    const browser = await chromium.connectOverCDP(`http://127.0.0.1:${cdpPort}`);
    await (await browser.newBrowserCDPSession()).send("Browser.close").catch(() => {});
    await noChrome();
    assert.ok((await ok("open", { url: `${origin}/me` }, "talk-a", "op-quit")).text.includes("logged-in"));
    await ok("release");
  });

  it("ends the browser a crashed service left behind", async () => {
    await ok("open", { url: `${origin}/` }, "talk-a", "op-crash");
    service.kill("SIGKILL");
    await exited(service);
    assert.equal(ownChrome().length, 1);
    await startService();
    await noChrome();
    assert.ok((await ok("open", { url: `${origin}/` }, "talk-a", "op-crash")).text.includes("hello"));
    await ok("release");
  });

  it("closes its browser on SIGTERM and logs no addresses or content", async () => {
    await ok("open", { url: `${origin}/` }, "talk-a", "op-stop");
    service.kill("SIGTERM");
    await exited(service);
    assert.equal(service.exitCode, 0);
    assert.equal(ownChrome().length, 0);
    assert.ok(output.includes('"command":"open"'));
    for (const word of ["http://127.0.0.1:" + new URL(origin).port, "hello", "talk-a", SECRET, "URLSECRET"]) assert.ok(!output.includes(word), word);
  });

  it("does not take over or end a stranger on its debugging port", async () => {
    const stranger = createServer((_request, response) => response.end("{}"));
    servers.push(stranger);
    cdpPort = await listen(stranger, "127.0.0.1");
    await startService();
    await refused("browser_unavailable", "open", { url: `${origin}/` });
    assert.equal((await ok("status")).running, false);
    await ok("set_enabled", { enabled: false });
    assert.ok(stranger.listening);
    assert.deepEqual(listenerPids(cdpPort), [process.pid]);
    assert.equal(ownChrome().length, 0);
  });
});
