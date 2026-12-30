import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { readInventorySharedFilters } from "../app/inventory-filter-bar";
import { getInventoryCleanupStrategy } from "../app/inventory-workbench-panels";

const source = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

test("S3-2: readInventorySharedFilters 正确解析并保留 missing_age 且与 healthy 独立", () => {
  const onlyMissing = readInventorySharedFilters(
    "https://example.test/?module=inventory&view=age&inventoryAgeStatus=missing_age&inventoryAgeStatus=missing_age&inventoryAgeStatus=invalid",
  );
  assert.deepEqual(onlyMissing.ageStatuses, ["missing_age"]);

  const onlyHealthy = readInventorySharedFilters(
    "https://example.test/?module=inventory&view=age&inventoryAgeStatus=healthy",
  );
  assert.deepEqual(onlyHealthy.ageStatuses, ["healthy"]);

  const both = readInventorySharedFilters(
    "https://example.test/?module=inventory&view=age&inventoryAgeStatus=healthy&inventoryAgeStatus=missing_age",
  );
  assert.deepEqual(both.ageStatuses, ["healthy", "missing_age"]);
});

test("S3-2: getInventoryCleanupStrategy 对 missing_age 返回独立策略", () => {
  const strategy = getInventoryCleanupStrategy("missing_age");
  assert.equal(strategy.label, "待补库龄资料");
  assert.match(strategy.note, /待补充库龄资料/);
  assert.match(strategy.note, /暂不纳入滞销清理/);
  assert.notEqual(strategy.label, getInventoryCleanupStrategy("healthy").label);
});

test("S3-2: BI 晨会舱广东仓筛选优先按精确 row.risk 匹配且移除硬编码前 20 项", async () => {
  const [biSource, cssSource] = await Promise.all([
    source("../app/bi-cockpit-view.tsx"),
    source("../app/globals.css"),
  ]);

  // 精确匹配 row.risk 优先，仅缺省时回退文案；不再保留局部补丁类型
  assert.doesNotMatch(biSource, /type BiGuangdongSummary\b|type BiGuangdongRow\b/);
  assert.match(
    biSource,
    /function matchesGdFilter\(row:\s*\{\s*risk\?:\s*string \| null;\s*riskLabel:\s*string\s*\},\s*filterKey:\s*string\):\s*boolean\s*\{[\s\S]*?if \(filterKey === "all"\) return true;[\s\S]*?if \(row\.risk\) return row\.risk === filterKey;/,
  );
  assert.match(biSource, /inventory\.guangdong\.items\.filter\(\(row\) => matchesGdFilter\(row, gdFilter\)\)/);

  // 动态展示 returned，不允许硬编码 "前 20 项"；部分截断态显示当前档条数对照
  assert.doesNotMatch(biSource, /前\s*20\s*项/);
  assert.match(biSource, /const gdReturned = inventory \? \(inventory\.guangdong\.returned \?\? inventory\.guangdong\.items\.length\) : 0;/);
  assert.match(biSource, /风险优先前 \$\{count\(gdReturned\)\} 项/);
  assert.match(
    biSource,
    /gdFilter !== "all" && visibleGdItems\.length > 0 && visibleGdItems\.length < activeGdFilterTotal[\s\S]*?当前「\$\{activeGdFilterLabel\}」展示 \$\{count\(visibleGdItems\.length\)\} \/ \$\{count\(activeGdFilterTotal\)\} 项/,
  );

  // 6 档状态胶囊与 counts 完整对齐
  for (const [key, label] of [
    ["all", "全部异常"],
    ["no_stock", "无库存"],
    ["urgent", "紧急补货"],
    ["warning", "补货预警"],
    ["unknown", "积压风险"],
    ["stale", "低周转"],
  ] as const) {
    assert.match(biSource, new RegExp(`\\["${key}",\\s*"${label}"\\]`));
  }

  // 确认 status-gray / dot-gray 在全局样式中真实存在
  assert.match(cssSource, /\.status-gray\s*\{/);
  assert.match(cssSource, /\.dot-gray\s*\{/);
});

test("S3-2: 自营入仓趋势面板显式展示 truncated 截断提示", async () => {
  const selfOpSource = await source("../app/jd-self-operated-view.tsx");
  assert.match(selfOpSource, /Boolean\(\(trend as \{ truncated\?: boolean \} \| null\)\?\.truncated\)/);
  assert.match(selfOpSource, /数据量超过单次趋势汇总上限，当前仅展示部分完整日期，请缩小店铺或仓库筛选范围。/);
  assert.match(selfOpSource, /if \(trend\.points\.length < 2\) return <>\{truncatedNotice\}/);
  assert.match(selfOpSource, /return <>\{truncatedNotice\}<div className="jd-selfop-trends">/);
});

test("S3-2: 库龄分析与筛选栏完整覆盖 missing_age 且 healthy 不包含待补库龄", async () => {
  const [sharedSource, filterBarSource, viewSource] = await Promise.all([
    source("../app/module-view-shared.tsx"),
    source("../app/inventory-filter-bar.tsx"),
    source("../app/inventory-module-view.tsx"),
  ]);

  assert.match(
    sharedSource,
    /export type InventoryAgeStatus = "healthy" \| "missing_age" \| "aged" \| "slow" \| "stagnant" \| "no_stock";/,
  );

  assert.match(
    filterBarSource,
    /const inventoryAgeStatuses = \["healthy", "missing_age", "aged", "slow", "stagnant", "no_stock"\] as const;/,
  );
  assert.match(filterBarSource, /\{\s*value:\s*"healthy",\s*label:\s*"库龄健康"\s*\}/);
  assert.match(filterBarSource, /\{\s*value:\s*"missing_age",\s*label:\s*"待补库龄"\s*\}/);
  assert.match(
    filterBarSource,
    /const cleanupAgeStatuses = new Set<InventoryAgeStatus>\(\["aged", "slow", "stagnant"\]\);/,
  );

  assert.match(viewSource, /healthy:\s*\{\s*label:\s*"库龄健康",\s*tone:\s*"success"\s*\}/);
  assert.match(viewSource, /missing_age:\s*\{\s*label:\s*"待补库龄",\s*tone:\s*"gray"\s*\}/);
  assert.doesNotMatch(viewSource, /healthy:\s*\{[^}]*待补库龄/);
  assert.match(viewSource, /const cleanupStatuses = \["stagnant", "slow", "aged"\];/);
  assert.match(
    viewSource,
    /\.filter\(\(item\) => item\.status === "stagnant" \|\| item\.status === "slow" \|\| item\.status === "aged"\)/,
  );
});
