import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { register } from "node:module";
import test from "node:test";
import ts from "typescript";

const CSS_STUB_LOADER =
  "data:text/javascript," +
  encodeURIComponent(
    'export async function load(url, context, nextLoad) { if (url.endsWith(".css")) return { format: "module", shortCircuit: true, source: "export default {};" }; return nextLoad(url, context); }',
  );

let cssHookRegistered = false;
function ensureCssHook() {
  if (!cssHookRegistered) {
    register(CSS_STUB_LOADER);
    cssHookRegistered = true;
  }
}

type PresetRecord = Record<string, string | number | boolean>;

function readDeterministicPresets(source: string): Map<string, PresetRecord> {
  const file = ts.createSourceFile(
    "ai-dingtalk-schedules-view.tsx",
    source,
    ts.ScriptTarget.Latest,
    true,
    ts.ScriptKind.TSX,
  );
  const presets = new Map<string, PresetRecord>();

  const extractArray = (node: ts.Expression): ts.ArrayLiteralExpression | null => {
    if (ts.isArrayLiteralExpression(node)) return node;
    if (ts.isAsExpression(node) || ts.isSatisfiesExpression(node)) {
      return extractArray(node.expression);
    }
    return null;
  };

  const visit = (node: ts.Node) => {
    if (
      ts.isVariableDeclaration(node) &&
      ts.isIdentifier(node.name) &&
      node.name.text === "DETERMINISTIC_PRESETS" &&
      node.initializer
    ) {
      const array = extractArray(node.initializer);
      if (array) {
        for (const element of array.elements) {
          if (!ts.isObjectLiteralExpression(element)) continue;
          const record: PresetRecord = {};
          for (const prop of element.properties) {
            if (!ts.isPropertyAssignment(prop)) continue;
            const key = ts.isIdentifier(prop.name)
              ? prop.name.text
              : ts.isStringLiteralLike(prop.name)
                ? prop.name.text
                : "";
            if (!key) continue;
            const init = prop.initializer;
            if (ts.isStringLiteralLike(init)) record[key] = init.text;
            else if (ts.isNumericLiteral(init)) record[key] = Number(init.text);
            else if (init.kind === ts.SyntaxKind.TrueKeyword) record[key] = true;
            else if (init.kind === ts.SyntaxKind.FalseKeyword) record[key] = false;
          }
          if (typeof record.mode === "string") {
            presets.set(record.mode, record);
          }
        }
      }
    }
    ts.forEachChild(node, visit);
  };

  visit(file);
  return presets;
}

test("Monday weekly report presets are staggered to 12:15 and 12:30 with no legacy 09:00/09:30 copy", () => {
  const source = readFileSync(
    new URL("../app/ai-dingtalk-schedules-view.tsx", import.meta.url),
    "utf8",
  );
  const presets = readDeterministicPresets(source);

  const netshop = presets.get("netshop_weekly_report");
  assert.ok(netshop, "netshop_weekly_report preset must exist");
  assert.equal(netshop.cadence, "weekly");
  assert.equal(netshop.day, 1);
  assert.equal(netshop.hour, 12);
  assert.equal(netshop.minute, 15);
  assert.equal(netshop.optionLabel, "原生图表网店周会 Excel 归档（建议每周一 12:15）");
  assert.equal(netshop.badgeLabel, "周一 12:15 网店周报");
  assert.equal(netshop.defaultName, "周一 12:15 网店周会原生图表 Excel 归档");
  assert.equal(
    netshop.defaultPrompt,
    "生成最近完整自然周的网店周会多店数据与原生图表 Excel 报表，自动归档至钉盘并播报归档目录路径、文件摘要与 SHA-256。",
  );
  assert.equal(
    netshop.timeHint,
    "建议每周一 12:15（待周一上午周日各店销售与推广自动采集完成后出报）",
  );

  const cs = presets.get("cs_weekly_insights");
  assert.ok(cs, "cs_weekly_insights preset must exist");
  assert.equal(cs.cadence, "weekly");
  assert.equal(cs.day, 1);
  assert.equal(cs.hour, 12);
  assert.equal(cs.minute, 30);
  assert.equal(cs.optionLabel, "客服 24h 慢响应与未转化周报（建议每周一 12:30）");
  assert.equal(cs.badgeLabel, "周一 12:30 客服洞察");
  assert.equal(cs.defaultName, "周一 12:30 客服 24h 慢响应与未转化周报");
  assert.equal(
    cs.timeHint,
    "建议每周一 12:30（待周一上午周日客服会话自动采集完成后出报）",
  );

  assert.doesNotMatch(source, /周一 09:00/);
  assert.doesNotMatch(source, /周一 09:30/);
  assert.match(source, /PRIVATE_PERSONAL_PRESETS/);
  assert.match(source, /daily_work_trace/);
  assert.match(source, /dingtalk_mention_archive/);
});

test("resolveFollowupClosedDisplay aligns restock-planned closures while preserving real recovery and open issues", async () => {
  ensureCssHook();
  const { resolveFollowupClosedDisplay } = await import("../app/shop-followup-view");

  const expectedRestock = {
    latest: "已安排备货",
    latestDate: "已有备货计划（实际到货以库存恢复为准）",
  };

  // Backend already normalized to 已安排备货
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已安排备货",
      latestDate: "已有备货计划",
    }),
    expectedRestock,
  );
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已安排备货",
      latestDate: "已有备货计划（实际到货以库存恢复为准）",
    }),
    expectedRestock,
  );
  // Closed with 已安排备货 even when latestDate carries supplemental wording
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已安排备货",
      latestDate: "2026-12-30 备货跟进",
    }),
    expectedRestock,
  );

  // Legacy cached 已恢复 + 已有备货计划 (exact or prefixed)
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已恢复",
      latestDate: "已有备货计划",
    }),
    expectedRestock,
  );
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已恢复",
      latestDate: "已有备货计划（预计 2027-01-05 到货）",
    }),
    expectedRestock,
  );

  // Real inventory recovery remains 已恢复
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已恢复",
      latestDate: "库存恢复",
    }),
    { latest: "已恢复", latestDate: "库存恢复" },
  );
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已恢复",
      latestDate: "连续 3 天达标",
    }),
    { latest: "已恢复", latestDate: "连续 3 天达标" },
  );

  // Manual ignore closure must NOT be rewritten to 已安排备货 even if latestDate mentions 已有备货计划
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已忽略",
      latestDate: "已有备货计划",
    }),
    { latest: "已忽略", latestDate: "已有备货计划" },
  );

  // Null/empty latestDate defensive check (no throw)
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "—",
      latest: "已恢复",
      latestDate: undefined as unknown as string,
    }),
    { latest: "已恢复", latestDate: undefined },
  );

  // Open issues keep live metrics untouched
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "明天 13:00",
      latest: "已恢复",
      latestDate: "已有备货计划",
    }),
    { latest: "已恢复", latestDate: "已有备货计划" },
  );
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "12-31 13:00",
      latest: "已安排备货",
      latestDate: "已有备货计划",
    }),
    { latest: "已安排备货", latestDate: "已有备货计划" },
  );
  assert.deepEqual(
    resolveFollowupClosedDisplay({
      next: "明天 13:00",
      latest: "销售额 -38%",
      latestDate: "2026-12-29",
    }),
    { latest: "销售额 -38%", latestDate: "2026-12-29" },
  );

  // Ensure table cell renders through resolveFollowupClosedDisplay
  const followupSource = readFileSync(
    new URL("../app/shop-followup-view.tsx", import.meta.url),
    "utf8",
  );
  assert.match(followupSource, /const display = resolveFollowupClosedDisplay\(issue\);/);
  assert.match(followupSource, /<td>\{display\.latest\}<small>\{display\.latestDate\}<\/small><\/td>/);
});
