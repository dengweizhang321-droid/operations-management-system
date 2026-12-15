// node --import tsx tools/codex-stream-replay.mjs /absolute/path/to/django-venv/bin/python
// Measures synthetic transaction completion to a lightweight DOM paint proxy.
// The real React component has a separate replay in codex-ui-replay.mjs.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, isAbsolute } from "node:path";
import { createInterface } from "node:readline";
import { chromium } from "playwright-core";
import { codexStream } from "../lib/ai/codex-stream.ts";
import { requestDjangoAi } from "../lib/django/ai-service.ts";

const python = process.argv[2];
assert(python && isAbsolute(python), "pass an absolute path to the isolated Django python");
const home = mkdtempSync(join(tmpdir(), "codex-replay-"));
const secret = crypto.randomUUID() + "-test";
const child = spawn(python, ["-B", "tools/codex-stream-fixture.py"], {
  env: {PATH:"/usr/bin:/bin", HOME:home, TERUISI_DJANGO_INTERNAL_SECRET:secret}, stdio:["pipe","pipe","inherit"],
});
const lines = createInterface({input:child.stdout})[Symbol.asyncIterator]();
const deadline = setTimeout(() => child.kill(), 90000);
const exited = once(child, "close");
let browser;
try {
  browser = await chromium.launch({headless:true, executablePath:process.env.CHROME_PATH ||
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", args:["--disable-background-networking"]});
  const page = await browser.newPage({offline:true});
  const meta = JSON.parse((await lines.next()).value);
  assert(/^\d{1,5}$/.test(String(meta.port)));
  const principal = {...meta.principal, displayName:meta.principal.display_name};
  Object.assign(process.env, {TERUISI_DJANGO_INTERNAL_SECRET:secret, AI_CODEX_STREAM_ENABLED:"true",
    TERUISI_DJANGO_AI_WRITER_BASE_URL:"http://127.0.0.1:" + meta.port});
  const urls = meta.ids.map(sid => new URL("https://example.invalid/api/ai/pi/sessions/" + sid + "/events?after=0&limit=100"));
  const streams = await Promise.all(urls.slice(0,8).map(u => codexStream(new Request(u),principal,u)));
  child.stdin.write("start\n");
  const stamps = [], values = new Map();
  const stop = (async () => {
    await new Promise(resolve => setTimeout(resolve,1200));
    const t = Date.now();
    const r = await requestDjangoAi(principal, {path:urls[8].pathname.replace("/events","/abort"),
      method:"POST", payload:{clientRequestId:"test-stop"}});
    assert.equal(r.status,202);
    console.log("stop accepted (ms)",Date.now()-t);
  })();
  const timing = (async () => {
    for (let i=0; i<24; i++) {
      const data = JSON.parse((await lines.next()).value);
      stamps[data.index] = data.t;
    }
  })();
  async function collect(response,n) {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    while (true) {
      const {value,done} = await reader.read();
      if (done) break;
      const frame = JSON.parse(value.split("data: ")[1]);
      assert(Array.isArray(frame.items), "stream fell back to polling, status " + frame.status);
      const events = frame.items.filter(i => Number.isInteger(i.data.index));
      if (!events.length) continue;
      const time = await page.evaluate(async events => {
        await new Promise(requestAnimationFrame);
        for (const e of events) {
          const span = document.createElement("span");
          span.innerText = e.data.text;
          document.body.append(span);
        }
        await new Promise(requestAnimationFrame);
        return Date.now();
      },events);
      for (const e of events) {
        const key = n + "/" + e.data.index;
        assert(!values.has(key), "duplicate");
        values.set(key,{i:e.data.index,time});
      }
    }
  }
  await Promise.all([...streams.map(collect),stop,timing]);
  for (const parity of [0,1]) {
    const times = [...values.values()].filter(v => v.i%2===parity).map(v => v.time-stamps[v.i]).sort((a,b)=>a-b);
    assert.equal(times.length,96);
    const p95 = times[Math.ceil(times.length*.95)-1];
    console.log({kind:parity ? "tool" : "text",n:times.length,p95,max:times.at(-1)});
    assert(p95<=500);
  }
} finally {
  child.stdin.end();
  await browser?.close();
  const grace = setTimeout(() => child.kill(), 4000);
  const [code] = await exited;
  clearTimeout(grace);
  clearTimeout(deadline);
  rmSync(home,{recursive:true,force:true});
  if (code !== 0) process.exitCode = 1;
}
