// Offline Codex component rehearsal. No server, user profile, credentials or business data.
// node tests/codex-ui-replay.mjs  (CHROME_PATH may override the browser binary)
import assert from "node:assert/strict";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {pathToFileURL} from "node:url";
import { readFileSync, existsSync, writeFileSync, unlinkSync } from "node:fs";
import { build } from "esbuild";
import { chromium } from "playwright-core";

const macChrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const executablePath = process.env.CHROME_PATH || (existsSync(macChrome) ? macChrome : undefined);
const message = [
  "## 摘要", "销售与库存📊".repeat(10000),
  "## 明细", "| 渠道 | 金额 |", "|--|--:|", "| 样例 | 200 |",
  "## 计算", "```python", "print('中文😀')", "```", "全文结束",
].join("\n\n").replace(/\|\n\n\|/g,"|\n|").replace(/\n\nprint/g,"\nprint").replace(/\)\n\n```/g,")\n```");

function fixture(longText) {
  const store = new Map([["ai-pi-v1:fixture@example.invalid:session","sample"]]);
  Object.defineProperty(window,"localStorage",{value:{getItem:k=>store.get(k)??null,setItem:(k,v)=>store.set(k,v),removeItem:k=>store.delete(k)}});
  Object.defineProperty(navigator, "clipboard", {value:{writeText:async text => {window.copied = text;}}});
  const events = [], operations = [], attempts = [];
  const push = (id,type,data) => {
    const event = {operationId:id,eventSeq:events.length+1,type,data,createdAt:new Date(Date.UTC(2026,10,30,6,0,events.length)).toISOString()};
    events.push(event);
    return event;
  };
  for (let i=1; i<=20; i++) {
    const id = "turn-"+i;
    operations.unshift({id,kind:"prompt",modelId:"sample",status:i===20?"running":i===19?"failed":"succeeded"});
    push(id,"user_message",{text:"第"+i+"轮合成问题"});
    push(id,"assistant_message",{phase:"commentary",text:"检查第"+i+"轮覆盖范围"});
    push(id,"reasoning_summary",{message:"公开核算摘要 "+i});
    for(const key of ["one","two"]) push(id,"tool_start",{name:"exec_command",command:"cat "+key,toolCallId:key});
    for(const key of ["two","one"]) push(id,"tool_end",{name:"exec_command",exitCode:key==="two"?1:0,output:"结果"+key,toolCallId:key});
    if(i===1) {
      push(id,"assistant_message",{phase:"final_answer",text:longText});
      push(id,"status",{status:"succeeded"});
    }
    else if(i===2) push(id,"assistant_message",{phase:"unknown_future",text:"未知阶段的文字"});
    else if(i===3) push(id,"assistant_message",{phase:null,text:"空阶段的文字"});
    else if(i===4) push(id,"assistant_message",{phase:"partial_answer",text:"稳定片段"});
    else if(i===5) {
      for(const status of ["failed","completed"]) push(id,"subagent",{status,tool:"wait",receiverCount:1,prompt:"审阅样例",reply:"私有子线程文本"});
      push(id,"subagent",{toolCallId:"one",status:"in_progress",tool:"wait_agent",receiverCount:2,prompt:"分派核算"});
      push(id,"subagent",{toolCallId:"one",status:"completed",tool:"wait",receiverCount:0,prompt:null});
      push(id,"subagent",{toolCallId:"one",status:"in_progress",tool:"wait_agent",receiverCount:0,reply:"私有子线程文本"});
      push(id,"subagent",{toolCallId:"another",status:"failed",tool:"wait"});
    } else if(i===19 || i===20) {
      push(id,"provider_text_delta",{offset:0,messageId:"msg-"+i,text:"草稿😀"});
    } else push(id,"assistant_message",{phase:"final_answer",text:"答复 "+i});
  }
  // The events API still serves older turns outside the recent operation window.
  operations.splice(14);
  operations[1].errorCode="provider_output_limit";
  const session={id:"sample",engine:"codex",title:"本地演练",epoch:1,generation:1,status:"running",activeOperationId:"turn-20",updatedAt:new Date().toISOString()};
  const other={...session,id:"other",title:"另一个会话",status:"running",activeOperationId:"queue"};
  const response = data => new Response(JSON.stringify(data),{headers:{"Content-Type":"application/json"}});
  const page = (items,after,more=false) => ({items,session,hasMore:more,after:items.at(-1)?.eventSeq??after});
  let source, delaySnapshot=false, release, queue=null, version=0;
  window.replay={
    attempts, get live(){return !!source;},
    append(){
      const event=push("turn-20","provider_text_delta",{messageId:"msg-20",offset:4,text:"继续输出"});
      const packet = new TextEncoder().encode("data: "+JSON.stringify(page([event,event]))+"\r\n\r\n");
      source.enqueue(packet.slice(0,9)); source.enqueue(packet.slice(9));
    },
    gap(){
      const event=push("turn-20","notice",{message:"来自轮询的补齐记录"});
      const invalid={...event,eventSeq:event.eventSeq+1,data:{message:"不可接受的孤立帧"}};
      source.enqueue(new TextEncoder().encode("data: "+JSON.stringify(page([invalid]))+"\n\n")); source=null;
    },
    interrupt(){ source.error(Error("模拟线路中断")); source=null; },
    stop(){
      source.error(Error("模拟线路中断")); source=null;
      operations[0].status="canceled"; session.activeOperationId=null; session.status="idle";
      push("turn-20","status",{status:"canceled"});
    },
    delay(){ delaySnapshot=true; },
    get delayed(){return !!release;},
    finish(){ release(); },
  };
  window.fetch = async (path, options={})=>{
    const u=new URL(path,"https://example.invalid"),parts=u.pathname.split("/"),last=parts.at(-1);
    const after=Number(u.searchParams.get("after"));
    const stream=options.headers?.Accept==="text/event-stream";
    attempts.push({method:options.method||"GET",last,after,stream});
    if(last==="skills")return response({items:[],models:[{id:"sample",name:"示例",modelName:"sample",isDefault:true,codexEligible:true}]});
    if(last==="sessions")return response({items:[session,other]});
    if(last==="workspace")return response({workspace:{status:"ready",state:{}},controls:[]});
    if(last==="artifacts"){
      const query=u.searchParams;
      const match=query.get("q")||"", ext=query.get("format")||"";
      const rows=Array.from({length:106},(_,i)=>({id:"file-"+i,fileName:"样例"+i+(i%2?".txt":".xlsx"),sizeBytes:100,direction:"output",operationId:i%53===0?"turn-1":"turn-2"}))
        .filter(f=>!query.has("operationId")||f.operationId===query.get("operationId"))
        .filter(f=>f.fileName.includes(match)&&f.fileName.endsWith(ext));
      const cursor=Number(query.get("cursor")||0), end=cursor+Number(query.get("limit"));
      return response({items:rows.slice(cursor,end),nextCursor:end<rows.length?String(end):null});
    }
    if(last==="other")return response({session:other,operations:[],files:[],queuedFollowUp:queue});
    if(last==="messages"||last==="follow-up"){
      const body=JSON.parse(options.body);
      const expected=last==="messages"?body.queueVersion:body.version;
      if((queue?.version??null)!==expected)return new Response("{}",{status:409});
      queue=body.action==="cancel"?null:{message:body.message,operationId:"queue",version:String(++version),
        fileIds:[],clientRequestId:body.clientRequestId??queue?.clientRequestId};
      return response({queued:!!queue,queuedFollowUp:queue});
    }
    if(last==="sample"){
      if(delaySnapshot)await new Promise(resolve=>{release=resolve;});
      return response({session,operations,files:[],queuedFollowUp:null,artifactRead:true});
    }
    if(last==="events" && parts[5]==="other")return response({session:other,items:[],after:0,hasMore:false});
    if(last==="events" && stream){
      if(attempts.filter(a=>a.stream).length===1) return new Response("{}",{status:429});
      if(!options.headers["X-Codex-Stream-Key"]) throw Error("缺少订阅标识");
      return new Response(new ReadableStream({start(c){source=c;}}),{headers:{"Content-Type":"text/event-stream"}});
    }
    if(last==="events"){
      const items=events.filter(e=>e.eventSeq>after);
      return response(page(items.slice(0,100),after,items.length>100));
    }
    return response({items:[]});
  };
}

const {outputFiles} = await build({
  stdin:{loader:"jsx",resolveDir:process.cwd(),contents:`
    import {createRoot} from "react-dom/client";
    import { AiConversationShell } from "./app/ai-conversation-shell";
    import Agent from "./app/ai-pi-agent-view";
    const user={email:"fixture@example.invalid",displayName:"示例",role:"analyst",scopeRestricted:true};
    createRoot(document.getElementById("app")).render(<div className="ai-conversation-workspace">
      <AiConversationShell mode="agent" onMode={()=>{}} currentUser={user}>
        <div className="ai-conversation-surface"><Agent currentUser={user} embedded/></div>
      </AiConversationShell>
    </div>);`},
  bundle:true,write:false,minify:true,platform:"browser",target:"es2022",jsx:"automatic",define:{"process.env.NODE_ENV":'"production"'},
});
const css=["styles/tokens","ai-chat-workbench","ai-pi-agent"].map(s=>readFileSync("app/"+s+".css","utf8")).join("\n");
const browser=await chromium.launch({executablePath,headless:true,args:["--disable-background-networking"]});
try {
  const context=await browser.newContext({offline:true,viewport:{width:1440,height:900}});
  const p=await context.newPage(),errors=[],requests=[];
  p.on("pageerror",e=>{errors.push(e.message);console.error(e.message);});
  p.on("request",r=>requests.push(r.url()));
  p.setDefaultTimeout(7000);
  const file=pathToFileURL(join(tmpdir(),".codex-replay-"+process.pid+".html"));
  writeFileSync(file,'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"></head><body><main id="app"></main></body></html>',{flag:'wx'});
  try { await p.goto(file.href); } finally { unlinkSync(file); }
  requests.splice(0);
  await p.addStyleTag({content:css+"body{margin:0;font:14px system-ui}#app{display:flex;height:100vh}"});
  await p.evaluate(fixture,message);
  await p.addScriptTag({content:outputFiles[0].text});
  await p.getByText(/实时订阅繁忙，已切换为定时刷新/).waitFor();
  await p.waitForFunction(()=>{
    const a=window.replay.attempts, i=a.findIndex(e=>e.stream);
    return i>=0 && a.slice(i+1).some(e=>e.last==="events"&&!e.stream&&e.after===a[i].after);
  });
  assert.equal(await p.evaluate(()=>window.replay.attempts.filter(a=>a.stream).length),1);
  await p.getByRole("button",{name:"重试实时同步"}).click();
  await p.waitForFunction(()=>window.replay.live);
  console.log("429, fallback poll at the same cursor and manual reconnect OK");
  const turn=n=>p.locator('[data-cx-turn="turn-'+n+'"]');
  await turn(20).locator(".cx-live").waitFor();
  await p.waitForFunction(()=>document.querySelectorAll(".cx-answer p").length>=17);
  assert.equal(await p.locator(".cx-turn").count(),20);
  const rows=await p.locator(".cx-turn").evaluateAll(nodes=>nodes.map(node=>[
    node.querySelector(".ai-workbench-user p").textContent,
    node.querySelector(".cx-comment").textContent,
    [...node.querySelectorAll(".cx-step")].slice(1,3).map(el=>el.textContent),
  ]));
  rows.forEach(([question,progress,steps],i)=>{
    assert.equal(question,"第"+(i+1)+"轮合成问题");
    assert.equal(progress,"检查第"+(i+1)+"轮覆盖范围");
    assert.match(steps[0],/cat one.*结果one/);
    assert.match(steps[1],/cat two.*结果two/);
  });
  for(const n of [2,3,4,5,19,20]) assert.equal(await turn(n).getByText("跳至结论").count(),0);
  assert.match(await turn(2).textContent(),/未知阶段的文字/);
  assert.match(await turn(3).textContent(),/空阶段的文字/);
  assert.match(await turn(4).textContent(),/稳定片段/);
  assert.doesNotMatch(await turn(5).textContent(),/私有子线程文本/);
  assert.deepEqual(await turn(5).locator(".ai-pi-subagent-status").allTextContents(),["失败","已完成","已完成","失败"]);
  assert.match(await turn(5).textContent(),/涉及 2 个子代理.*分派核算/);
  assert.match(await turn(19).textContent(),/从哪个章节继续/);
  assert.equal(await turn(1).getByText("跳至结论").count(),1);
  assert.match(await turn(19).textContent(),/草稿😀/);
  console.log("20 turns, paired tools, phases, failure and subagent isolation OK");
  const scroller=p.locator(".ai-pi .ai-workbench-scroll");
  const bottom=()=>scroller.evaluate(el=>el.scrollHeight-el.scrollTop-el.clientHeight);
  await p.waitForFunction(()=>document.body.textContent.includes("全文结束"));
  // Text insertion precedes the browser ResizeObserver delivery. Check the
  // first frame after that layout pass, without forcing the scroll position.
  await p.evaluate(()=>new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done()))));
  assert.ok(await bottom()<80,"initial restore not pinned");
  await turn(1).getByText("复制 Markdown",{exact:true}).click();
  assert.equal(await p.evaluate(()=>window.copied),message);
  const outline=turn(1).locator(".cx-outline");
  assert.equal(await outline.locator(".cx-section-control").count(),3);
  await outline.locator("summary").click();
  await outline.getByRole("button",{name:"折叠章节 摘要"}).click();
  await turn(1).locator(".cx-answer [data-cx-folded]").first().waitFor({state:"attached"});
  await outline.getByRole("button",{name:"展开章节 摘要"}).click();
  await turn(1).locator(".cx-answer [data-cx-folded]").first().waitFor({state:"detached"});
  assert.equal(await turn(1).locator("table").count()>=1,true);
  await turn(1).getByText("放大表格").click();
  await turn(1).locator("dialog[open]").waitFor();
  await p.keyboard.press("Escape");
  console.log("long answer copy, headings, table magnification OK",message.length);
  const before=await scroller.evaluate(el=>el.scrollTop);
  await p.evaluate(()=>window.replay.append());
  await turn(20).getByText("草稿😀继续输出",{exact:true}).waitFor();
  await p.getByText(/有新内容 · 回到底部/).waitFor();
  assert.ok(Math.abs(before-await scroller.evaluate(el=>el.scrollTop))<3,"scroll moved on append");
  await p.locator(".cx-return").click();
  assert.ok(await bottom()<80);
  await p.evaluate(()=>window.replay.gap());
  await p.getByText(/正在补齐遗漏的消息/).waitFor();
  await turn(20).getByText(/来自轮询的补齐记录/).waitFor();
  assert.doesNotMatch(await turn(20).textContent(),/不可接受的孤立帧/);
  await p.evaluate(()=>window.dispatchEvent(new Event("online")));
  await p.waitForFunction(()=>window.replay.live);
  await p.evaluate(()=>window.replay.interrupt());
  await p.getByText(/实时连接中断/).waitFor();
  await p.evaluate(()=>window.dispatchEvent(new Event("online")));
  await p.waitForFunction(()=>window.replay.live);
  assert.equal(await turn(20).locator(".cx-live p").textContent(),"草稿😀继续输出");
  console.log("gap recovery and online reconnect OK");
  await p.evaluate(()=>window.replay.stop());
  await turn(20).locator(".cx-failed").waitFor();
  assert.equal(await turn(20).locator(".cx-live p").textContent(),"草稿😀继续输出");
  const requestsLog=await p.evaluate(()=>window.replay.attempts);

  const streams=requestsLog.filter(e=>e.stream);
  assert.equal(streams.length,4);
  assert.equal(streams[2].after,streams[1].after+2);
  assert.equal(streams[3].after,streams[2].after);
  const streamIndex=requestsLog.indexOf(streams[1]);
  assert.equal(requestsLog.slice(streamIndex+1).find(e=>e.last==="events").after,requestsLog[streamIndex].after+1);
  assert.ok(requestsLog.every(e=>e.method==="GET"));
  console.log("split SSE, duplicate suppression, scrolling, cursor recovery and cancellation OK");
  for (const width of [1440,1280,768,390]){
    await p.setViewportSize({width,height:880});
    await p.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const overflow=await p.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
    assert.equal(overflow,0,"horizontal overflow at "+width);
  }
  console.log("viewports 1440 1280 768 390 OK");
  await p.setViewportSize({width:1440,height:900});
  await p.getByRole("button",{name:"历史文件",exact:true}).first().click();
  const history=p.getByRole("dialog",{name:"历史文件"});
  await history.getByText("样例0.xlsx").waitFor();
  assert.equal(await history.locator(".cx-history-row").count(),50);
  await history.getByText("同轮文件").first().click();
  await history.getByText("样例53.txt").waitFor();
  assert.equal(await history.locator(".cx-history-row").count(),2);
  await history.getByText("返回原列表").click();
  await history.getByText("样例0.xlsx").waitFor();
  await history.getByText("下一页").click();
  await history.getByText("样例50.xlsx").waitFor();
  await history.getByText("下一页").click();
  await history.getByText("样例105.txt").waitFor();
  assert.equal(await history.locator(".cx-history-row").count(),6);
  await history.getByText("上一页").click();
  await history.getByText("样例50.xlsx").waitFor();
  await history.getByLabel("按文件名搜索").fill("样例10");
  await history.getByLabel("按扩展名筛选").fill("txt");
  await history.getByText("样例101.txt").waitFor();
  assert.equal(await history.locator(".cx-history-row").count(),3);
  assert.equal(await history.getByLabel("下载 样例101.txt").getAttribute("href"),"/api/ai/pi/files/file-101/content");
  await p.keyboard.press("Escape");
  await history.waitFor({state:"detached"});
  console.log("history 50/50/6, previous page, filters, authorized download path and Escape OK");
  await p.evaluate(()=>window.replay.delay());
  await p.waitForFunction(()=>window.replay.delayed);
  await p.locator(".ai-workbench-history-list:visible").getByText("另一个会话").first().click();
  await p.waitForFunction(()=>!document.querySelector(".cx-turn"));
  await p.evaluate(()=>window.replay.finish());
  await p.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  assert.equal(await p.locator(".cx-turn").count(),0);
  const input=p.locator("#pi-agent-prompt");
  await input.fill("第一条");
  await input.press("Shift+Enter");
  assert.equal(await input.inputValue(),"第一条\n");
  await input.press("Enter");
  const card=p.locator(".cx-queue");
  await card.getByText("第一条").waitFor();
  await card.getByText("编辑").click();
  await card.locator("textarea").fill("更新后的提问");
  await card.getByText("保存修改").click();
  await card.getByText("更新后的提问").waitFor();
  await input.fill("备选草稿");
  p.once("dialog",async d=>{await d.dismiss();});
  await input.press("Enter");
  assert.equal(await input.inputValue(),"备选草稿");
  assert.equal(await card.getByText("更新后的提问").count(),1);
  await card.getByText("取消排队").click();
  await card.waitFor({state:"detached"});
  assert.deepEqual(await p.evaluate(()=>window.replay.attempts.filter(r=>r.method!=="GET").map(r=>r.method)),["POST","PATCH","PATCH"]);
  console.log("keyboard, queue edit, declined replacement and cancellation OK");
  assert.deepEqual(requests,[]);
  assert.deepEqual(errors,[]);
  console.log("late previous-session response rejected, no network OK");
} finally { await browser.close(); }
