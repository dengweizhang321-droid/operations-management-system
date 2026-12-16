"use client";

import { useEffect, useRef, useState } from "react";

type Config = {
  title:string; source:string; author:string; body:string; model:string; scene:string;
  audience:string; members:string; style:string; dimension:string;
};
const names = {draft:"保存草稿", activate:"启用", disable:"停用", restore:"恢复", block:"紧急停用"};
type Action = keyof typeof names;
type RecordInfo = {version:number; action:Action; created_at:string; created_by:string; source_version:number|null; config_hash:string};
type Snapshot = {head:number; starter:Config; history:RecordInfo[]; hasMore:boolean; bindings:Record<string,number>;
  models:{id:string; name:string; model:string; version:number}[]; scenes:Record<string,string>};
type Item = {config:Config; version:number; action:Action; blocked:boolean; sha256:string};
type Preview = {content:string; tokens:number; budget:number; excluded:string[]; skipped:string[];
  scene:string; afterSkipped:string[]; fallback:number|null; current:number|null; matches:boolean; replaces:number|null; hash:string};
const audiences:Record<string,string> = {admins:"仅不限范围管理员", list:"指定试点账号", all:"所有适用账号"};
const styles = {default:"沿用默认", brief:"简洁", detail:"详细", manager:"管理者视角"};
const dimensions = {default:"按问题选择", shop:"店铺", channel:"渠道", product:"商品"};
const path = "/api/ai/codex-guidance";
const slots = (cfg:Config) => cfg.model + "/" + cfg.scene;
const bytes = (s:string) => new TextEncoder().encode(s).length;
const equal = (a:Config,b:Config) => (Object.keys(a) as (keyof Config)[]).every(k=>a[k]===b[k]);
const options = (map:Record<string,string>) => Object.entries(map).map(([key,title])=><option key={key} value={key}>{title}</option>);

async function request<T>(signal:AbortSignal, query="", payload?:object):Promise<T> {
  const response = await fetch(path+query,{signal,cache:"no-store",...(payload
    ? {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)}:{})});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "读取配置失败");
  return result;
}

export async function readGuidanceFile(file:File) {
  if(!/\.(md|txt)$/i.test(file.name) || !file.size || file.size>65536) throw Error("请选择非空的 .md 或 .txt 文件，最大 64 KiB。");
  let body:string;
  try {body=new TextDecoder("utf-8",{fatal:true}).decode(await file.arrayBuffer());}
  catch {throw Error("无法按 UTF-8 读取文件。");}
  if(!body.trim() || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(body)) throw Error("文件为空或包含二进制内容。");
  return body;
}

export default function CodexGuidance(){
  const [state,setState]=useState<Snapshot>();
  const [draft,setDraft]=useState<Config>();
  const [item,setItem]=useState<Item>();
  const [base,setBase]=useState<Item>();
  const [sim,setSim]=useState<Preview>();
  const [question,setQuestion]=useState("分析近 30 天的销售额变化");
  const [model,setModel]=useState("");
  const [page,setPage]=useState(1);
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const [notice,setNotice]=useState("");
  const [uncertain,setUncertain]=useState(false);
  const active=useRef<AbortController|null>(null);
  const fileInput=useRef<HTMLInputElement>(null);

  async function run(fn:(signal:AbortSignal)=>Promise<void>){
    active.current?.abort();
    const next = new AbortController();
    active.current=next;
    setBusy(true);setError("");setNotice("");
    try {await fn(next.signal);}
    catch(e){if(!next.signal.aborted)setError(e instanceof Error?e.message:"操作失败，请刷新核对版本。");}
    finally{if(!next.signal.aborted)setBusy(false);}
  }
  async function load(signal:AbortSignal, n=1){
    const data=await request<Snapshot>(signal,"?page="+n);
    if(signal.aborted)return;
    setState(data);setPage(n);setDraft(old=>old??data.starter);
    setSim(undefined);setBase(undefined);setItem(undefined);setUncertain(false);
  }
  useEffect(()=>{void run(load);return ()=>active.current?.abort();},[]);
  if(!draft || !state)return <div>{error||"正在读取 Codex 配置…"} {error&&<button onClick={()=>void run(load)}>重试</button>}</div>;
  const cfg=draft, snapshot=state;
  const models=Object.fromEntries(snapshot.models.map(m=>[m.id,m.name+" · "+m.model+" · v"+m.version]));
  const bindings=Object.entries(snapshot.bindings);
  const slot=slots(cfg);
  const current=snapshot.bindings[slot];
  const saved=item && equal(cfg,item.config) ? item : undefined;
  const live=saved && current===saved.version;
  const published=saved && ["activate","restore"].includes(saved.action);
  const patch=(v:Partial<Config>)=>{setDraft({...cfg,...v});setSim(undefined);setBase(undefined);setNotice("");setError("");};
  const changes=base && (Object.keys(cfg) as (keyof Config)[]).filter(k=>base.config[k]!==cfg[k]);
  function choose(version:number){
    if(!saved && !equal(cfg,snapshot.starter) && !window.confirm("用选中的版本替换当前未保存的编辑内容？"))return;
    void run(async signal=>{
      const next=await request<Item>(signal,"?version="+version);
      if(signal.aborted)return;
      setDraft(next.config);setItem(next);setSim(undefined);setBase(undefined);setModel("");
    });
  }
  function simulate(){
    void run(async signal=>{
      setSim(undefined);setBase(undefined);
      const result=await request<Preview>(signal,"",{action:"preview",config:cfg,question,model:model||(cfg.model==="*" ? snapshot.models[0]?.id : cfg.model)||"*"});
      const previous=result.replaces?await request<Item>(signal,"?version="+result.replaces):undefined;
      if(signal.aborted)return;
      if((result.replaces??undefined)!==current){setUncertain(true);throw Error("生效范围已变化，请先刷新版本。");}
      setSim(result);setBase(previous);
    });
  }
  function write(action:Action){
    if(action!=="draft"){
      if(!saved)return;
      const note=action==="block"?"将阻止该版本在途任务的后续调用。":"已受理的任务保留其原版本。";
      const change=(action==="activate"||action==="restore")&&sim?.replaces
        ?"\n将替换同范围 v"+sim.replaces+"，不在新试点内的账号将重新匹配其他范围。":"";
      if(!window.confirm(names[action]+" v"+saved.version+" · "+cfg.title+"？\n"+slot+" · "+audiences[cfg.audience]+change+"\n"+note))return;
    }
    void run(async signal=>{
      setUncertain(true);
      const result=await request<{version:number}>(signal,"",{action,expectedVersion:snapshot.head,
        requestId:crypto.randomUUID(),...(action==="draft"?{config:cfg}:{version:saved?.version})});
      const next=await request<Item>(signal,"?version="+result.version);
      await load(signal);
      if(signal.aborted)return;
      setItem(next);setDraft(next.config);
      setNotice(names[action]+"成功，记录 v"+result.version+"。"+(action==="draft"?"草稿未生效，请模拟预览后启用。":""));
    });
  }
  function field(key:keyof Config,label:string,map?:Record<string,string>){
    return <label className="ai-guidance-field"><span>{label}</span>{map?
      <select value={cfg[key]} onChange={e=>patch({[key]:e.target.value})}>{options(map)}</select>:
      <input value={cfg[key]} onChange={e=>patch({[key]:e.target.value})}/>}</label>;
  }
  return <fieldset className="cx-guidance" disabled={busy}>
    <div className="ai-guidance-section"><h3>Codex 智能体</h3>
      <button className="secondary-button" onClick={()=>void run(load)}>刷新版本</button></div>
    <p className="ai-guidance-hint">保留 Codex 内置指令。这里仅管理主任务的补充规则，不改变普通对话、数据权限和文件校验。</p>
    <div className="cx-guidance-live"><b>{bindings.length?"已启用 "+bindings.length+" 个范围":"当前未启用补充规则"}</b>
      {bindings.map(([key,v])=><button className="secondary-button" key={key} onClick={()=>choose(v)}>{key} · v{v}</button>)}</div>
    <h4>来源与草稿　{saved?"v"+saved.version+" · "+names[saved.action]:equal(cfg,snapshot.starter)?"内置候选 · 未保存":"编辑中"}</h4>
    <div className="cx-guidance-grid">{field("title","规则名称")}{field("author","作者")}</div>
    {field("source","来源与参考版本")}
    <div className="ai-guidance-actions">
      <input type="file" ref={fileInput} hidden accept=".txt,.md" onChange={e=>{
        const file=e.target.files?.[0];e.target.value="";
        if(file)void run(async signal=>{
          const body=await readGuidanceFile(file);
          if(!signal.aborted && window.confirm("将文件作为纯文本载入编辑区？当前正文将被替换。")){
            patch({body,source:file.name,title:file.name.replace(/\.[^.]+$/,""),author:""});setItem(undefined);
          }
        });
      }}/>
      <button className="secondary-button" onClick={()=>fileInput.current?.click()}>导入 MD / TXT</button>
      <button className="secondary-button" onClick={()=>{if(window.confirm("载入内置候选并覆盖编辑区？")){patch(snapshot.starter);setItem(undefined);setModel("");}}}>载入内置候选</button>
    </div>
    <label className="ai-guidance-field"><span>正文 · UTF-8 纯文本 <small>{bytes(cfg.body).toLocaleString()} / 65,536 字节</small></span>
      <textarea rows={7} value={cfg.body} onChange={e=>patch({body:e.target.value})}/></label>
    <p className="ai-guidance-hint">草稿最多 64 KiB。启用时正文与提示头合计不得超过约 2,000 Token，超出时请精简后再预览。</p>
    <h4>适用范围与表达偏好</h4>
    <div className="cx-guidance-grid">{field("model","适用模型",{"*":"所有模型 · 仅通用规则",...models})}
      {field("scene","任务场景",state.scenes)}{field("style","表达风格",styles)}{field("dimension","优先维度",dimensions)}
      {field("audience","试点范围",audiences)}{cfg.audience==="list"&&field("members","账号邮箱 · 逗号分隔，最多 20 个")}</div>
    <p className="ai-guidance-hint">优先采用指定模型与场景，其次采用模型默认和通用版本。相同范围仅保留一个生效版本。请人工复核语义冲突。</p>
    <div className="cx-guidance-grid"><label className="ai-guidance-field"><span>模拟模型</span>
      <select value={model} onChange={e=>{setModel(e.target.value);setSim(undefined);}}><option value="">{cfg.model==="*" ? snapshot.models[0]?.name||"仅模拟通用规则" : "跟随适用模型"}</option>{options(models)}</select></label>
      <label className="ai-guidance-field"><span>示例问题 · 仅模拟规则匹配</span><input value={question} onChange={e=>{setQuestion(e.target.value);setSim(undefined);}}/></label></div>
    <div className="ai-guidance-actions">
      <button className="secondary-button" onClick={simulate}>模拟预览与对比</button>
      <button className="primary-button" disabled={uncertain||!cfg.body.trim()||bytes(cfg.body)>65536} onClick={()=>write("draft")}>保存为新草稿</button>
    </div>
    {sim&&<div className="cx-guidance-preview"><h4>生效预览 · 不调用模型</h4>
      <p>当前账号 · {state.scenes[sim.scene]} · {sim.current?"现用 v"+sim.current:"现用默认规则"} · 启用后{sim.matches?"使用候选规则":sim.fallback?"回退到 v"+sim.fallback:"使用默认规则"}</p>
      {!sim.matches&&<p>候选规则不适用于此次模拟。{sim.afterSkipped?.join("，")}</p>}
      <p>预计 {sim.tokens} / {sim.budget} Token，实际还受当轮剩余上下文限制。{sim.excluded.join("，")}</p>
      <small>现有规则排除原因　{sim.skipped.join("，")||"无"}<br/>候选摘要　{sim.hash}</small>
      {base&&<p>同范围将替换 v{base.version}。变化字段　{changes?.join("、")||"无"}</p>}
      <div className="cx-guidance-grid">
        {base&&<div><b>同范围现有正文</b><pre>{base.config.body}</pre></div>}
        <div><b>拟追加的内容</b><pre>{sim.content}</pre></div>
      </div>
      {base&&changes?.filter(k=>k!=="body").map(k=><p key={k}>{k}　{base.config[k]||"空"} → {cfg[k]||"空"}</p>)}
    </div>}
    {saved&&<div className="ai-guidance-actions">
      {saved.action==="draft"&&<button className="primary-button" disabled={!sim||uncertain} onClick={()=>write("activate")}>启用草稿</button>}
      {live&&<button className="secondary-button" disabled={uncertain} onClick={()=>write("disable")}>停用</button>}
      {published&&!live&&!saved.blocked&&<button className="secondary-button" disabled={!sim||uncertain} onClick={()=>write("restore")}>恢复此版本</button>}
      {published&&!saved.blocked&&<button className="secondary-button cx-guidance-danger" disabled={uncertain} onClick={()=>write("block")}>紧急停用</button>}
      {saved.blocked&&<b>已紧急停用</b>}
    </div>}
    <div aria-live="polite">{busy&&<p>正在核对版本…</p>}{notice&&<p className="ai-guidance-feedback">{notice}</p>}
      {error&&<p role="alert" className="ai-guidance-feedback is-error">{error} {uncertain&&"请刷新版本核实结果，编辑内容会保留。"}</p>}</div>
    <h4>版本与操作记录</h4>
    <div className="ai-guidance-history">{state.history.map(r=>
      <button key={r.version} onClick={()=>choose(r.version)}><strong>v{r.version}</strong>
        <span>{names[r.action]}{r.source_version?" · 来自 v"+r.source_version:""} · {r.config_hash.slice(0,10)}</span>
        <span>{r.created_by}</span><small>{new Date(r.created_at).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai"})}</small></button>)}
      {!state.history.length&&<p>尚无操作记录。</p>}</div>
    <div className="ai-guidance-actions">
      {page>1&&<button onClick={()=>void run(s=>load(s,page-1))}>上一页</button>}
      {state.hasMore&&<button onClick={()=>void run(s=>load(s,page+1))}>下一页</button>}</div>
  </fieldset>;
}
