import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { CodexTurns } from "../app/ai-codex-turns";
import { parse, fromTable, changeOf } from "../lib/ai/codex-analysis";

test("comparison keeps total separate and suppresses ungrounded changes", () => {
  const data = parse(JSON.stringify({
    metrics: [{label:"B",value:3,change:"环比 +30%"}],
    chart: {title:"收入",points:[{label:"B",value:3},{label:"C",previous:0,value:4,change:"+20%"},
      {label:"A",previous:5,value:null}], total:{label:"合计",value:7}},
  }))!;
  assert.equal(data.metrics[0].change, undefined);
  assert.deepEqual(data.chart?.points.map(p=>p.label), ["C","B","A"]);
  assert.equal(changeOf(data.chart!.points[0]), null);
  assert.equal(data.chart!.points[2].value,null);
});

test("table recognizes only a comparable pair and retains valid zero", () => {
  const source = "|渠道|上月（元）|本月（元）|环比|\n|---|---|---|---|\n|A|1|0|-100%|\n|B|0|1|—|\n|合计|1|1|0%|";
  assert.equal(fromTable(source)?.chart?.total?.value,1);
  assert.equal(fromTable(source.replace("上月","10月").replace("本月","11月"))?.chart?.total?.value,1);
  assert.equal(fromTable(source.replace("上月","上周")),null);
  assert.equal(fromTable(source)?.chart?.points[1].value,0);
  assert.equal(fromTable(source.replace("上月","成本").replace("本月","销售")),null);
  assert.equal(fromTable(source.replace("上月（元）","上月（万元）")),null);
});

test("quarter and week trends sort chronologically and invalid dates stay in Markdown", () => {
  const series = (a:string,b:string) => fromTable("|时间|净销售额（元）|\n|---|---|\n|"+a+"|1|\n|"+b+"|2|");
  for (const [a,b] of [["2026Q3","2026年第2季度"],["2026-W10","2026年第9周"],["2026-11","2026年9月"]]) {
    assert.equal(series(a,b)?.chart?.points[0].label,b);
  }
  assert.equal(series("2026-02-29","2026-02-01"),null);
  assert.equal(series("2026-02","2026-01-01"),null);
});

test("null metadata does not suppress metrics or relax required fields", () => {
  const metrics = ["收入","件数","成本","占比"].map((label,i) => ({label,value:i,unit:i ? null : "元"}));
  const reply = {metrics,version:null,filters:null,source:"合成样本",asOf:"2026-11-30",next:"查看渠道？"};
  const data = parse(JSON.stringify(reply));
  assert.equal(data?.metrics.length,4);
  assert.equal(data?.version,undefined);
  assert.equal(data?.metrics[0].value,0);
  assert.equal(data?.metrics[1].unit,undefined);
  assert.equal(data?.next,reply.next);
  for (const patch of [{version:1},{next:{}},{source:"\u0000"},{metrics:[...metrics,metrics[0]]},
    {metrics:[{label:null,value:1}]},{metrics:[{label:"收入",value:{}}]},{extra:true}]) {
    assert.equal(parse(JSON.stringify({...reply,...patch})),null);
  }
});

const categories = [
  "| ERP 品类 | 近30天净销售额 | 净销量 | 退款金额率 | 最近7天较前7天净销售额 |",
  "|---|---:|---:|---:|---:|",
  "| 样例甲 | 0 元 | 0 件 | — | — |",
  "| 样例乙 | 1,234.56 元 | 9 件 | 2% | +10% |",
  "| 样例丙 | — | — | — | — |",
  "| **合计** | 1,234.56 元 | 9 件 | 2% | +10% |",
].join("\n");

test("wide table ranks only one explicit sales measure and keeps source rows separate", () => {
  const result = fromTable(categories);
  assert.equal(result?.chart?.title,"近30天净销售额 · ERP 品类排名");
  assert.equal(result?.chart?.unit,"元");
  assert.deepEqual(result?.chart?.points.map(p => [p.label,p.value]),[["样例乙",1234.56],["样例甲",0],["样例丙",null]]);
  assert.deepEqual(result?.metrics,[]);
  assert.equal(fromTable(categories.replace("近30天净销售额","净销售额（元）").replaceAll(" 元",""))?.chart?.points[0].value,1234.56);
});

test("ambiguous or inconsistent sales columns remain ordinary tables", () => {
  for (const [key, replacement] of [["0 元","0 万元"],["0 元","0"],["0 元","—"],["0 元","0 件"],
    ["1,234.56","1,23.45"],["样例甲","样例乙"],["样例甲","华东小计"],["近30天净销售额","净销售额增幅"],
    ["净销量","本月净销售额"],["净销量","上期净销售额"],["+10%","120 元"],["ERP 品类","业务备注"],["净销量","净销售额（元）"]]) {
    assert.equal(fromTable(categories.replace(key,replacement)), null,replacement);
  }
});

function replay(answer: string, status = "succeeded") {
  const events = [
    ["commentary","开场说明"],
    ["commentary","任务计划\n- [x] 核对数据"],
    ["commentary","进度一"],
    ["commentary","进度二"],
    ["final_answer",answer],
  ].map(([phase,text],i) => ({type:"assistant_message",data:{phase,text},operationId:"demo",eventSeq:i+1,createdAt:"2026-12-15T01:00:00Z"}));
  return renderToStaticMarkup(createElement(CodexTurns, {
    events,operations:[{id:"demo",kind:"message",status}],caughtUp:true,Entry:()=>null,stateLabel:s=>s,failure:()=>undefined,
  })).replace(/\n/g,"");
}

test("completed turn folds commentary, keeps one set of cards, chart and original table", () => {
  const block = '~~~analysis\n{"metrics":[{"label":"收入","value":24}],"version":null,"next":"查询其他渠道？"}\n~~~';
  const html = replay(["## 概览","覆盖有限","- 核对说明",block,"**其他品类**",categories].join("\n\n"));
  assert.match(html,/开场说明.*?cx-progress.*?aria-expanded="false".*?<div hidden="">.*?进度一.*?进度二.*?<\/section>.*?cx-reply/);
  assert.match(html,/覆盖有限.*?cx-metrics.*?核对说明.*?其他品类.*?cx-ranks.*?ai-workbench-table-wrap.*?查询其他渠道/);
  assert.equal(html.match(/class="cx-metrics"/g)?.length,1);
  assert.doesNotMatch(html,/复制代码|版本　未提供|进度一.*进度一/);
  assert.match(replay(block,"running"),/正在整理图表/);
  assert.match(replay(block.slice(0,-3)),/<details class="cx-analysis-error">/);
  assert.doesNotMatch(replay(block.slice(0,-3)),/cx-metrics/);
});

function chainOf(status: string, finish: boolean) {
  const data: [string, Record<string, unknown>][] = [["reasoning_summary",{message:"先查目录"}]];
  const call = (tool: string, id: string, result?: string) => {
    data.push(["tool_start",{name:"system_tool",tool,toolCallId:id}]);
    if (result) data.push(["tool_end",{name:"system_tool",tool,toolCallId:id,status:result}]);
  };
  call("get_data_freshness","a","completed");
  call("describe_system_datasets","b","failed");
  call("describe_system_datasets","c","completed");
  call("get_sales_summary","d",finish ? "completed" : undefined);
  if (finish) data.push(["assistant_message",{phase:"final_answer",text:"答复"}]);
  const events = data.map(([type,d],i) => ({type,data:d,operationId:"demo",eventSeq:i+1,createdAt:"2026-12-15T01:00:00Z"}));
  const html = renderToStaticMarkup(createElement(CodexTurns, {
    events,operations:[{id:"demo",kind:"message",status}],caughtUp:true,Entry:()=>null,stateLabel:s=>s,failure:()=>undefined,
  }));
  assert.match(html,/aria-expanded="false"[\s\S]*?思考与执行明细 · 5 条[\s\S]*?<div hidden="">[\s\S]*?公开思考摘要/);
  return Array.from(html.matchAll(/<li data-state="([^"]+)".*?<div>(.*?)<\/div><\/li>/g),m => m[1]+" "+m[2].replace(/<[^>]+>/g,""));
}

test("the work chain merges repeated tools, keeps failed attempts visible and stays folded in every phase", () => {
  assert.deepEqual(chainOf("succeeded",true),["已完成 核对数据截止日","已完成 核对可用字段（共 2 次，1 次未成功）","已完成 查询销售汇总","已完成 给出答复"]);
  assert.deepEqual(chainOf("running",false).slice(2),["进行中 查询销售汇总","待执行 给出答复"]);
  assert.deepEqual(chainOf("failed",false).slice(2),["待确认 查询销售汇总","未完成 给出答复"]);
});

test("a valid supplied chart prevents a second automatic chart", () => {
  const chart = {title:"示例",type:"rank",unit:"元",points:[{label:"甲",value:10},{label:"乙",value:12}]};
  const html = replay(categories+"\n\n~~~analysis\n"+JSON.stringify({chart})+"\n~~~");
  assert.equal(html.match(/class="cx-ranks"/g)?.length,1);
  assert.match(html,/ai-workbench-table-wrap/);
});

test("sales summary fits the model envelope without inventing empty detail or losing coverage", async () => {
  const {fitSalesSummary} = await import("../lib/ai/operations-tools");
  const original = {current:{netSalesCents:0}, daily:[{amount:1}], outlets:["x".repeat(41000)],
    dataCutoffDate:"2026-10-29",groupPagination:{outlets:{hasMore:true}},periodAdjustedToDataCutoff:true};
  const compact = fitSalesSummary(original,40000);
  assert.deepEqual(compact.omittedFields,["outlets"]);
  assert.equal(compact.outlets,undefined);
  assert.deepEqual(compact.current,original.current);
  assert.equal(compact.daily,original.daily);
  assert.equal(compact.dataCutoffDate,original.dataCutoffDate);
  assert.equal(compact.periodAdjustedToDataCutoff,true);
  assert.equal(compact.groupPagination,original.groupPagination);
  assert.equal(fitSalesSummary(original,1),original);
  assert.equal(fitSalesSummary(original,44000),original);
});

test("interrupted category analysis retains scoped figures and safe diagnostics", async () => {
  const {providerFailure} = await import("../app/ai-codex-checkpoints");
  const responseDiagnostics = {stage:"provider_http",httpStatus:499,detail:"private"};
  assert.doesNotMatch(providerFailure("provider_error",{...responseDiagnostics,httpStatus:"private"})!,/private/);
  const render = (status:string) => renderToStaticMarkup(createElement(CodexTurns,{
    operations:[{id:"turn",kind:"prompt",status,errorCode:status==="unknown"?"provider_error":""}],
    caughtUp:true,Entry:()=>null,stateLabel:s=>s,failure:()=>undefined,
    session:{id:"x",engine:"codex",status,activeOperationId:"turn",title:"样例",epoch:1,generation:1,updatedAt:""},
    onContinue:()=>assert.fail("render must not start a new session"),
    events:[
      {type:"tool_end",data:{status:"completed",name:"system_tool",tool:"get_sales_category_analysis",
        categorySnapshot:{category:"样例",start:"2026-11-01",end:"2026-11-30",asOf:"2026-11-27",
          netSalesCents:10235,netQuantity:0,partial:true,grossMarginRate:0.25,refundRate:null}}},
      {type:"error",data:{code:"provider_error",responseDiagnostics}},
    ].map((event,i)=>({...event,eventSeq:i+1,createdAt:"",operationId:"turn"})),
  }));
  const html = render("unknown");
  assert.match(html,/HTTP 499/);
  assert.match(html,/102\.35/);
  assert.match(html,/未覆盖期末/);
  assert.match(html,/不可算/);
  assert.match(html,/已核实，新建续查草稿/);
  assert.doesNotMatch(html,/private/);
  assert.doesNotMatch(render("running"),/新建续查草稿/);
  assert.doesNotMatch(render("succeeded"),/阶段汇总|新建续查草稿/);
});

test("delivery labels stay conservative until all generated files pass", async () => {
  const { isPublicAiPath } = await import("../lib/django/ai-service");
  assert.ok(isPublicAiPath("/api/ai/pi/files/codex-art-demo/revalidate"));
  assert.ok(!isPublicAiPath("/api/ai/pi/files/another/path/revalidate"));
  const render = (state: string, outsideWindow = false) => renderToStaticMarkup(createElement(CodexTurns, {
    operations:[{id:"op",kind:"prompt",status:"succeeded",deliveryStatus:outsideWindow?"file_failed":undefined}],
    caughtUp:true,Entry:()=>null,stateLabel:()=>"已完成",failure:()=>undefined,
    files:["passed",state].map((validationStatus,i)=>({id:"f"+i,operationId:"op",direction:"output",
      fileName:i?"detail.xlsx":"board.html",sizeBytes:128,mimeType:"text/plain",sha256:"0".repeat(64),
      chunked:true,validationStatus,retryAttempt:0})),
    actions:{canSelect:()=>false,onDenied:()=>{},preview:()=>{},select:()=>{},selected:[],compare:()=>{},
      revalidate:async()=>assert.fail("never revalidate on render")},
    events:[{type:"user_message",eventSeq:1,createdAt:"",operationId:"op",data:{text:"报告"}}],
  }));
  assert.match(render("failed"),/重新校验/);
  assert.doesNotMatch(render("failed"),/已完成/);
  assert.doesNotMatch(render("pending"),/已完成|重新校验/);
  assert.match(render("processing"),/正在校验文件/);
  assert.match(render("passed",true),/交付未完成/);
  assert.match(render("passed"),/已完成/);
});

test("AiMarkdown renders inline KPI cards, trend chart, comparison table and local export in Chat mode without codex", async () => {
  const { default: AiMarkdown } = await import("../app/ai-markdown");
  const reply = [
    "## 近7天退款走势",
    "最近7天退款金额较前7天下滑 9.01%。",
    "```analysis",
    JSON.stringify({
      metrics: [
        { label: "12月1–14日净销售额", value: 5417570.04, unit: "元", change: "同比 +7.84%" },
        { label: "最近7天退款金额", value: 301939.15, unit: "元", change: "较前7天 -9.01%" },
      ],
      chart: {
        type: "trend",
        title: "最近7天退款金额：与前一周同星期对比",
        unit: "元",
        dimension: "业务日期",
        previousLabel: "12月1–7日",
        currentLabel: "12月8–14日",
        changeLabel: "较前一周同星期",
        points: [
          { label: "2026-12-08", value: 67325.35, previous: 54655.92, change: "+23.18%" },
          { label: "2026-12-14", value: 105847.53, previous: 90120.1, change: "+17.45%" },
        ],
      },
      source: "get_sales_summary",
      asOf: "2026-12-14",
      filters: "全渠道",
      next: "按店铺拆解12月14日退款激增原因",
    }),
    "```",
  ].join("\n\n");

  // Completed Chat reply renders inline KPI cards, SVG trend plot, comparison table, local XLSX/CSV export, and follow-up.
  const chatHtml = renderToStaticMarkup(createElement(AiMarkdown, {
    content: reply,
    analysis: { allowLocalExport: true, followUp: () => {} },
  }));
  assert.match(chatHtml, /class="cx-metrics"/);
  assert.match(chatHtml, /5,417,570\.04/);
  assert.match(chatHtml, /class="cx-plot"/);
  assert.match(chatHtml, /<svg /);
  assert.match(chatHtml, /class="cx-chart-table"/);
  assert.match(chatHtml, /导出图表 XLSX/);
  assert.match(chatHtml, /可继续追问/);
  assert.doesNotMatch(chatHtml, /复制代码/);

  // Streaming Chat reply masks raw analysis JSON with a clean status pill.
  const streamingHtml = renderToStaticMarkup(createElement(AiMarkdown, {
    content: reply.slice(0, -10),
    partial: true,
    analysis: { waiting: true },
  }));
  assert.match(streamingHtml, /正在整理图表/);
  assert.doesNotMatch(streamingHtml, /5417570/);

  // Without `analysis`, code fence stays an ordinary code block (no regression on callers that opt out).
  const plainHtml = renderToStaticMarkup(createElement(AiMarkdown, { content: reply }));
  assert.doesNotMatch(plainHtml, /class="cx-metrics"/);
});
