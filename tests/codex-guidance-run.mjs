// Isolated prompt comparison. Chromium has no network access and no provider key.
// node tests/codex-guidance-run.mjs /absolute/venv/bin/python exports/new-run
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {once} from "node:events";
import {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync, appendFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join, isAbsolute} from "node:path";
import {createInterface} from "node:readline";
import {build} from "esbuild";
import {chromium} from "playwright-core";

const [python, dir, mode, ...extra] = process.argv.slice(2);
assert(python && isAbsolute(python) && dir && (!mode || mode === "--live") && !extra.length);
const live = mode === "--live";
const env = {PATH:"/usr/bin:/bin", PYTHONUTF8:"1", TERUISI_DJANGO_INTERNAL_SECRET:crypto.randomUUID()+"-test"};
if (live) {
  for (const key of ["TERUISI_GUIDANCE_EVAL_KEY","TERUISI_GUIDANCE_EVAL_MODEL","TERUISI_GUIDANCE_EVAL_PRICING"]) {
    assert(process.env[key], "Missing isolated setting " + key);
    env[key] = process.env[key];
  }
  assert.equal(process.env.TERUISI_GUIDANCE_EVAL_APPROVED_CALLS, "96", "Explicit live budget required");
  env.TERUISI_GUIDANCE_EVAL_APPROVED_CALLS="96";
}
const bundle = await build({stdin:{loader:"jsx",resolveDir:process.cwd(),contents:`
  import {createRoot} from "react-dom/client";
  import {flushSync} from "react-dom";
  import {CodexTurns} from "./app/ai-codex-turns";
  const root=createRoot(document.querySelector("main"));
  let start;
  window.begin=()=>{flushSync(()=>root.render(null)); start=performance.now()};
  window.paint=async ({id, data, done})=>{
    const event={type:done?"assistant_message":"provider_text_delta",operationId:id,eventSeq:2,data};
    flushSync(()=>root.render(<CodexTurns events={[
      {operationId:id,eventSeq:1,type:"user_message",data:{text:"合成问题"}},event]}
      operations={[{id,kind:"prompt",status:done?"succeeded":"running"}]} caughtUp
      Entry={()=>null} stateLabel={s=>s} failure={()=>undefined}/>));
    await new Promise(ok=>requestAnimationFrame(()=>requestAnimationFrame(()=>ok())));
    const node=document.querySelector(done?".cx-answer":".cx-live");
    return node?.innerText.trim() ? performance.now()-start : null;
  };`},bundle:true,write:false,platform:"browser",jsx:"automatic",define:{"process.env.NODE_ENV":'"production"'}});
mkdirSync(dir,{mode:0o700});
const home = mkdtempSync(join(tmpdir(), "guidance-eval-"));
const child = spawn(python, ["-B","tests/codex-guidance-run.py", ...(live?["--live"]:[])],
  {env:{...env,HOME:home},stdio:["pipe","pipe","inherit"]});
const exited = once(child,"close");
const lines = createInterface({input:child.stdout})[Symbol.asyncIterator]();
const read = async () => {
  const line=await lines.next();
  if(line.done) throw Error("Evaluation interrupted. Inspect the journal before any further dispatch.");
  return JSON.parse(line.value);
};
const journal = join(dir,"journal.jsonl");
const log = obj=>appendFileSync(journal, JSON.stringify(obj)+"\n",{mode:0o600,flush:true});
let browser;
const deadline=setTimeout(()=>child.kill(),live? 4*3600*1000:120000);
try {
  const meta=await read();
  assert.equal(meta.count,96);
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH ||
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",env:{HOME:home,PATH:env.PATH}});
  const page=await browser.newPage({offline:true});
  await page.setContent('<main class="ai-workbench"></main>');
  await page.addScriptTag({content:bundle.outputFiles[0].text});
  for(const file of ["styles/tokens","ai-chat-workbench","ai-pi-agent"]) {
    await page.addStyleTag({content:readFileSync("app/"+file+".css","utf8")});
  }
  const records=[];
  for(let i=0;i<meta.count;i++){
    const {job:id}=await read();
    assert.match(id,/^\d\d-[12]-(base|candidate)$/);
    log({id,state:"started",live});
    await page.evaluate(()=>window.begin());
    child.stdin.write(id+"\n");
    let first=null;
    for(;;){
      const msg=await read();
      if(msg.delta){
        if(first==null) first=await page.evaluate(args=>window.paint(args),{id,data:msg.delta});
        continue;
      }
      const r=msg.receipt;
      assert.equal(r.id,id);
      if(r.completed) {
        const final=await page.evaluate(args=>window.paint(args),{id,done:true,data:{text:r.answer,phase:"final_answer"}});
        first??=final;
        r.finalRendered=final!=null;
      }
      r.firstVisibleMs=first;
      r.timingSource="isolated-component-double-frame";
      log({state:"finished",...r});
      records.push(r);
      if(!r.completed || !r.finalRendered || (live && (!r.inputTokens || r.costCents==null))) {
        throw Error("Incomplete or unpriced model dispatch. Stopped without retry: "+id);
      }
      break;
    }
  }
  child.stdin.end();
  assert.equal((await exited)[0],0);
  writeFileSync(join(dir,"receipts.json"),JSON.stringify(records,null,2),{flag:"wx",mode:0o600});
  console.log(JSON.stringify({mode:records[0].mode,count:records.length,completed:records.filter(r=>r.completed).length,
    painted:records.filter(r=>r.firstVisibleMs>0).length,rendered:records.filter(r=>r.finalRendered).length,
    providerCalls:records.reduce((n,r)=>n+r.providerCalls,0)}));
  assert(records.every(r=>r.completed && r.firstVisibleMs>0 && r.finalRendered));
} finally {
  clearTimeout(deadline);
  if(child.exitCode===null) child.kill();
  await exited;
  await browser?.close();
  rmSync(home,{recursive:true,force:true});
}
