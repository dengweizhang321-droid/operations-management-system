import assert from "node:assert/strict";
import test from "node:test";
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
