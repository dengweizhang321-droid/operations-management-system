// node --import tsx tests/codex-stream-replay.mjs /absolute/path/to/django-venv/bin/python
// Measures synthetic transaction completion to a React turn paint proxy.
// The full workspace has a separate replay in codex-ui-replay.mjs.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { build } from "esbuild";
import { mkdtempSync, rmSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, isAbsolute } from "node:path";
import { createInterface } from "node:readline";
import { chromium } from "playwright-core";
import { codexStream } from "../lib/ai/codex-stream.ts";
import { requestDjangoAi } from "../lib/django/ai-service.ts";

// Render each stream into its own root in a single offline foreground tab.
// The second frame after React commits is a paint proxy, not a display timestamp.
async function mountTurns(page) {
  const bundle = await build({
    stdin: { loader:"jsx", resolveDir:process.cwd(), contents:`
      import {createRoot} from "react-dom/client";
      import {useLayoutEffect} from "react";
      import {CodexTurns} from "./app/ai-codex-turns";
      const slots = new Map();
      function Entry({item}) { return <span>{item.data.text || item.data.status}</span>; }
      function Sample({events, commit, operationId}) {
        useLayoutEffect(() => { requestAnimationFrame(() => requestAnimationFrame(() => commit(Date.now()))); }, [commit]);
        return <CodexTurns events={events} operations={[{id:operationId,status:"running"}]} caughtUp
          Entry={Entry} stateLabel={s=>s} failure={()=>undefined}/>;
      }
      window.paint = ([n, incoming]) => new Promise(resolve=>{
        if (!slots.has(n)) {
          const container = document.body.appendChild(document.createElement("section"));
          container.className="ai-workbench";
          slots.set(n,{container,root:createRoot(container),events:[]});
        }
        const slot=slots.get(n);
        slot.events=slot.events.concat(incoming);
        const operationId=incoming.find(e=>e.operationId)?.operationId;
        slot.root.render(<Sample operationId={operationId} events={slot.events} commit={time=>{
          resolve([time,slot.container.textContent]);
        }}/>);
      });` },
    bundle:true, write:false, platform:"browser", jsx:"automatic", define:{"process.env.NODE_ENV":'"production"'},
  });
  const styles = ["styles/tokens","ai-chat-workbench","ai-pi-agent"].map(file => readFileSync("app/"+file+".css","utf8"));
  await page.addStyleTag({content:styles.join("\n")});
  await page.addScriptTag({content:bundle.outputFiles[0].text});
}


const python = process.argv[2];
assert(python && isAbsolute(python), "pass an absolute path to the isolated Django python");
const home = mkdtempSync(join(tmpdir(), "codex-replay-"));
const secret = crypto.randomUUID() + "-test";
const child = spawn(python, ["-B", "tests/codex-stream-fixture.py"], {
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
  await mountTurns(page);
  const meta = JSON.parse((await lines.next()).value);
  assert(/^\d{1,5}$/.test(String(meta.port)));
  const principal = {...meta.principal, displayName:meta.principal.display_name};
  Object.assign(process.env, {TERUISI_DJANGO_INTERNAL_SECRET:secret, AI_CODEX_STREAM_ENABLED:"true",
    TERUISI_DJANGO_AI_WRITER_BASE_URL:"http://127.0.0.1:" + meta.port});
  const urls = meta.ids.map(sid => new URL("https://example.invalid/api/ai/pi/sessions/" + sid + "/events?after=0&limit=100"));
  const coldStart = Date.now();
  const streams = await Promise.all(urls.slice(0,8).map(u => codexStream(new Request(u),principal,u)));
  assert(streams.every(r => r.status === 200 && r.headers.get("content-type")?.startsWith("text/event-stream")));
  console.log("cold simultaneous leases", streams.length, "ms to last response", Date.now()-coldStart);
  await assert.rejects(codexStream(new Request(urls[8]),principal,urls[8]),{status:429});
  // Exercise the same signed writer boundary for history, edits and stop.
  const base = urls[8].pathname.replace("/events","");
  const send = async (suffix,method,payload,query) => (await requestDjangoAi(principal,
    {path:base+suffix, method, payload, query})).data;
  const poll = await send("/events","GET",undefined,new URLSearchParams({after:"0",limit:"100"}));
  assert.equal(poll.session.id, meta.ids[8]);
  assert(Array.isArray(poll.items));
  console.log("ninth subscription 429, ordinary event polling available");
  const history = await send("/artifacts","GET",undefined,new URLSearchParams({format:"txt",limit:"1"}));
  assert.equal(history.items.length,1);
  assert.ok(history.nextCursor);
  assert(!("payload" in history.items[0]));
  const next = await send("/artifacts","GET",undefined,new URLSearchParams({format:"txt",cursor:history.nextCursor}));
  assert.equal(next.items.length,1);
  assert.notEqual(history.items[0].id,next.items[0].id);
  const queued = await send("/messages","POST",{clientRequestId:"q1",message:"排队",modelId:meta.model});
  const {version} = queued.queuedFollowUp;
  const edited = await send("/follow-up","PATCH",{version,action:"replace",message:"更新"});
  assert.equal(edited.queuedFollowUp.message,"更新");
  await assert.rejects(send("/follow-up","PATCH",{version,action:"cancel"}),{status:409});
  assert.equal((await send("/follow-up","PATCH",{version:edited.queuedFollowUp.version,action:"cancel"})).queuedFollowUp,null);
  assert.equal((await send("","GET")).queuedFollowUp,null);
  console.log("signed history, queue, stale version and cancellation OK");

  await assert.rejects(send("/abort","POST",{clientRequestId:"stale-stop",operationId:"previous-operation"}),{status:409});
  assert.equal((await send("","GET")).session.activeOperationId,meta.target);
  child.stdin.write("start\n");
  const stamps = [], values = new Map();
  const stop = (async () => {
    await new Promise(resolve => setTimeout(resolve,1200));
    const t = Date.now();
    const r = await requestDjangoAi(principal, {path:urls[8].pathname.replace("/events","/abort"),
      method:"POST", payload:{clientRequestId:"test-stop",operationId:meta.target}});
    assert.equal(r.status,202);
    console.log("stop accepted (ms)",Date.now()-t);
    assert.equal(r.data.operation.status,"canceled");
    assert.equal((await send("/abort","POST",{clientRequestId:"test-stop",operationId:meta.target})).replayed,true);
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
      if (!frame.items.length) continue;
      const [time,content] = await page.evaluate(input => window.paint(input), [n,frame.items]);
      for (const e of events) assert(content.includes(e.data.text), "missing rendered event " + e.data.index);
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
