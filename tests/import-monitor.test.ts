import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { importRunDuration, importRunStatus } from "../lib/imports/run-presentation";
import { jdCustomerServiceStores } from "../lib/jd/customer-service-stores";
import catalog from "../lib/imports/chain-catalog.generated.json";
import { scheduleErrorLabel } from "../lib/ai/schedule-presentation";

test("customer-service monitoring binds exactly one task-queue rule to each store", () => {
  const rules = catalog.rules.filter(rule => rule.chainKey === "jd_customer_service");
  assert.equal(rules.length, 4);
  // Independently stated per 线上实际 (store, ruleKey, time-of-day), not copied
  // from the file under test.
  const liveSchedule: Record<string, { storeKey: string; cron: string }> = {
    "autoimport-jd-cs-equipment-daily": { storeKey: "jd-yiyong-director", cron: "5 9 * * *" },
    "autoimport-jd-cs-cutmeat-daily": { storeKey: "jd-maidehao-operator1", cron: "5 10 * * *" },
    "autoimport-jd-cs-chudian-daily": { storeKey: "jd-chudian-weizhang", cron: "25 9 * * *" },
    "autoimport-jd-cs-dishwasher-daily": { storeKey: "jd-cuizhiwang-dengweizhang", cron: "45 9 * * *" },
  };
  for (const store of jdCustomerServiceStores) {
    const rule = rules.find(rule => rule.entityKeys.includes(store.storeKey));
    const expected = Object.entries(liveSchedule).find(([, v]) => v.storeKey === store.storeKey)![1];
    assert.equal(rule?.workflowId, Object.entries(liveSchedule).find(([, v]) => v.storeKey === store.storeKey)![0]);
    assert.deepEqual(rule?.entityKeys, [store.storeKey]);
    assert.deepEqual(rule?.schedules, [expected.cron]);
    assert.equal(rule?.source, "autoimport");
    assert.equal(rule?.definitionFile, "backend/workflow/autoimport_rules.json");
  }
  assert.match(scheduleErrorLabel("provider_subscription_invalid"), /订阅.*密钥.*权限/);
  assert.match(scheduleErrorLabel("provider_error"), /模型服务拒绝/);
});

test("every chain's entities run at a unique time of day, and the definition file agrees with the generated directory", async () => {
  const { buildImportChainCatalog } = await import("../tools/build-import-chain-catalog.mjs");
  const rebuilt = await buildImportChainCatalog();
  for (const chainKey of new Set(catalog.rules.map(rule => rule.chainKey))) {
    const rulesInChain = catalog.rules.filter(rule => rule.chainKey === chainKey);
    const rebuiltInChain = rebuilt.rules.filter((rule: { chainKey: string }) => rule.chainKey === chainKey);
    const timesOfDay = rulesInChain.map(rule => rule.schedules.join(","));
    // A regex over cron strings cannot tell "10 12" from "12 10"; compare the full
    // generated-vs-rebuilt schedule arrays per workflow instead of a scraped count.
    assert.equal(new Set(timesOfDay).size, timesOfDay.length,
      `${chainKey} 下存在重复调度时点: ${JSON.stringify(timesOfDay)}`);
    for (const rule of rulesInChain) {
      const rebuiltRule = rebuiltInChain.find((candidate: { workflowId: string }) => candidate.workflowId === rule.workflowId);
      assert.ok(rebuiltRule, `${rule.workflowId} 在重新生成的目录中缺失`);
      assert.deepEqual(rule.schedules, rebuiltRule!.schedules,
        `${rule.workflowId} 的 lib/imports/chain-catalog.generated.json 与 automation/n8n 定义文件不一致`);
    }
  }
  // Cross-check with an independent per-source read, so a stale generated file
  // that merely echoes its own prior (wrong) output cannot pass silently.
  const autoimportRules = JSON.parse(await readFile(new URL("../backend/workflow/autoimport_rules.json", import.meta.url), "utf8")).rules;
  for (const [ruleKey, expectedCron] of [
    ["jd-cs-equipment-daily", "5 9 * * *"],
    ["jd-cs-cutmeat-daily", "5 10 * * *"],
    ["jd-cs-chudian-daily", "25 9 * * *"],
    ["jd-cs-dishwasher-daily", "45 9 * * *"],
  ]) {
    const rule = autoimportRules.find((r: { ruleKey: string }) => r.ruleKey === ruleKey);
    assert.ok(rule, `autoimport_rules.json 缺少 ${ruleKey}`);
    const [hour, minute] = rule.schedule.at.split(":");
    assert.equal(`${Number(minute)} ${Number(hour)} * * *`, expectedCron, ruleKey);
    const catalogRule = catalog.rules.find(rule => rule.workflowId === `autoimport-${ruleKey}`);
    assert.deepEqual(catalogRule?.schedules, [expectedCron], ruleKey);
  }
});
import { normalizeShellLocation } from "../app/shell/navigation-contract";

test("adopted inventory workflows use department rows while unconfigured Tmall warehouse is hidden", () => {
  const rule = catalog.rules.find(rule => rule.workflowId === "autoimport-jd-logistics-daily");
  assert.deepEqual(rule?.entityKeys, ["jd_logistics"]);
  assert.deepEqual(rule?.schedules, ["50 8 * * *"]);
  assert.equal(rule?.source, "autoimport");
  assert.equal(catalog.rules.filter(rule => rule.chainKey === "jd_logistics").length, 1);
  assert.equal(catalog.entities.some(entity => entity.key === "tmall_warehouse"), false);
  assert.equal(catalog.chains.some(chain => chain.key === "tmall_warehouse"), false);
  assert.equal(catalog.rules.some(rule => rule.workflowId === "TmallWarehouseDaily2026"), false);
});
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ImportChainRulesView from "../app/import-chain-rules-view";
import { getModuleEntryView, getModuleSubNavItems } from "../app/shell/navigation-catalog";
import { successRateLabel, sumChainSuccess, validateChainSuccess } from "../lib/imports/chain-success";
import { completedAtLabel, formatChainStatusTime, todayStatusLabel, validateTodayStatus, type ChainTodayResponse } from "../lib/imports/chain-status";

test("in-flight, failed and unknown imports never acquire a green completed status", () => {
  for (const status of ["processing", "running", "pending", "queued", "rejected", "failed", "expired", "future_status", ""]) {
    assert.notEqual(importRunStatus(status, 0).tone, "success");
    assert.notEqual(importRunStatus(status, 3).tone, "success");
  }
  assert.equal(importRunStatus("completed").group, "completed");
  assert.equal(importRunStatus("completed", 3).group, "warning");
  assert.equal(importRunStatus("duplicate").group, "duplicate");
  assert.equal(importRunStatus("partial").group, "warning");
});

test("duration leaves missing, invalid and reversed timestamps unknown", () => {
  assert.equal(importRunDuration("2026-09-10T00:00:00Z", null), "—");
  assert.equal(importRunDuration("invalid", "invalid"), "—");
  assert.equal(importRunDuration("2026-09-10T00:01:00Z", "2026-09-10T00:00:00Z"), "—");
  assert.equal(importRunDuration("2026-09-10T00:00:00Z", "2026-09-10T00:01:20Z"), "1 分 20 秒");
});

test("removed continuity and chain links normalize safely while legacy automation links map to platforms", () => {
  assert.equal(normalizeShellLocation("/?module=import&view=continuity"), "/?module=import");
  assert.equal(normalizeShellLocation("/?module=import&view=chains"), "/?module=import");
  assert.equal(normalizeShellLocation("/?module=import&view=history"), "/?module=import&view=history");
  assert.equal(normalizeShellLocation("/?module=n8n_workflows"), "/?module=n8n_workflows");
  assert.equal(normalizeShellLocation("/?module=n8n_workflows&view=tmall_warehouse"), "/?module=n8n_workflows&view=tmall");
  assert.equal(normalizeShellLocation("/?module=n8n_workflows&view=jd_logistics"), "/?module=n8n_workflows&view=jd");
  assert.equal(normalizeShellLocation("/?module=n8n_workflows&view=jackyun"), "/?module=n8n_workflows&view=erp");
});

test("display catalog matches allowlisted workflow definitions without bundling operational configuration", async () => {
  const { buildImportChainCatalog, buildManualCompletionContracts } = await import("../tools/build-import-chain-catalog.mjs");
  const text = await readFile(new URL("../lib/imports/chain-catalog.generated.json", import.meta.url), "utf8");
  const catalog = JSON.parse(text);
  assert.deepEqual(catalog, await buildImportChainCatalog());
  const backend = JSON.parse(await readFile(new URL("../backend/workflow/import_chain_catalog.json", import.meta.url), "utf8"));
  // Task-queue rules (source: "autoimport") have no n8n workflow row at all;
  // they are monitored separately via autoimportRuleKeys, not workflowIds.
  const n8nRules = catalog.rules.filter((r: { source?: string }) => r.source !== "autoimport");
  assert.deepEqual(backend.workflowIds, n8nRules.map((r: { workflowId: string }) => r.workflowId));
  assert.deepEqual(backend.autoimportRuleKeys, catalog.rules.filter((r: { source?: string }) => r.source === "autoimport")
    .map((r: { workflowId: string }) => r.workflowId.replace(/^autoimport-/, "")));
  assert.deepEqual(backend.manualCompletion, await buildManualCompletionContracts(catalog));
  assert.equal(new Set(catalog.rules.map((r: { workflowId: string }) => r.workflowId)).size, catalog.rules.length);
  assert.equal(catalog.chains.length, 7);
  assert.equal(catalog.entities.length, 12);
  assert.equal(catalog.rules.length, 19);
  assert.equal(backend.workflowIds.length, 0);
  assert.equal(backend.autoimportRuleKeys.length, 19);
  const jdProductRules = catalog.rules.filter((r: { chainKey: string }) => r.chainKey === "jd");
  assert.equal(jdProductRules.length, 4);
  assert.ok(jdProductRules.every((r: { source?: string; entityKeys: string[] }) => r.source === "autoimport" && r.entityKeys.length === 1));
  for (const retiredId of ["JdN8nSilentCopy2026", "JdN8nM3uL7tI2026", "JdMarketDaily2026", "cF7wN8k2pQ5sR1vX", "20ZtTLAAbsx5KvTp"]) {
    assert.equal(catalog.rules.some((r: { workflowId: string }) => r.workflowId === retiredId), false);
  }
  assert.doesNotMatch(text, /userDataDir|profileDir|debugPort|downloadDir|credentials|httpRequest|localhost:5791/);
  assert.doesNotMatch(text, /"active"|"lastRun"|"nextRun"/);
  const entities = new Set(catalog.entities.map((e: { key: string }) => e.key));
  for (const rule of catalog.rules) {
    assert.ok(rule.entityKeys.every((key: string) => entities.has(key)));
    assert.ok(catalog.chains.some((c: { key: string }) => c.key === rule.chainKey));
  }
});

test("matrix renders task-queue chains across columns, shops down rows, and view switcher", () => {
  const html = renderToStaticMarkup(createElement(ImportChainRulesView, { currentUser: null, initialView: "matrix" }));
  const head = html.match(/<thead>([\s\S]*?)<\/thead>/)?.[1] || "";
  const body = html.match(/<tbody>([\s\S]*?)<\/tbody>/)?.[1] || "";
  assert.match(head, /后端任务表链路/);
  assert.match(head, /京东 · 商品数据/);
  assert.match(head, /京东 · 入仓库存/);
  assert.doesNotMatch(head, /天猫 · 入仓库存/);
  assert.match(body, /京东入仓监控（事业部）/);
  assert.doesNotMatch(body, /天猫入仓监控（货主）/);
  assert.doesNotMatch(head, /志高商用设备旗舰店/);
  assert.match(body, /<th scope="row"><strong>志高商用设备旗舰店/);
  assert.match(body, /读取今天状态/);
  assert.match(html, /矩阵视图/);
  assert.match(html, /排程时间轴/);
  assert.match(html, /backend\/workflow\/autoimport_rules\.json/);
  assert.doesNotMatch(html, /打开 n8n 工作流/);
});

test("the schedule timeline is the default view and shows the 30-day unattended completion rate", () => {
  const html = renderToStaticMarkup(createElement(ImportChainRulesView, { currentUser: null }));
  assert.equal(html.split('class="import-timeline-card').length - 1, catalog.rules.length);
  assert.doesNotMatch(html, /import-chain-matrix/);
  assert.ok(html.indexOf("排程时间轴</button>") < html.indexOf("矩阵视图</button>"));
  assert.ok(html.indexOf("import-timeline-list") < html.indexOf("import-concurrency-bar"));
  assert.match(html, /最近 30 天自动完成率/);
});

test("import removes duplicate chain rules while automation center groups workflows by platform", () => {
  assert.equal(getModuleEntryView("import"), undefined);
  assert.equal(getModuleEntryView("ai"), "agents");
  assert.equal(getModuleEntryView("sales"), undefined);
  assert.deepEqual(getModuleSubNavItems("import").map((item) => item.view), ["files", "history"]);
  assert.deepEqual(
    getModuleSubNavItems("n8n_workflows").map((item) => [item.view, item.label]),
    [
      ["all", "全部"],
      ["tmall", "天猫"],
      ["jd", "京东"],
      ["douyin", "抖音"],
      ["pdd", "拼多多"],
      ["erp", "ERP平台"],
      ["issues", "问题跟进"],
    ],
  );
  assert.equal(normalizeShellLocation("/?module=import&source=jd_sku_daily"), "/?module=import&source=jd_sku_daily");
  const emptyDouyinHtml = renderToStaticMarkup(createElement(ImportChainRulesView, {
    currentUser: null,
    platformFilter: "抖音",
    platformLabel: "抖音",
  }));
  assert.match(emptyDouyinHtml, /「抖音」平台暂未配置自动化工作流/);
  const erpHtml = renderToStaticMarkup(createElement(ImportChainRulesView, {
    currentUser: null,
    platformFilter: "ERP",
    platformLabel: "ERP平台",
  }));
  assert.match(erpHtml, /ERP平台工作流/);
  assert.match(erpHtml, /吉客云 ERP/);
  assert.doesNotMatch(erpHtml, /志高亿玖专卖店/);
});

test("success rates never round up to 100% and reject impossible counts", () => {
  assert.equal(successRateLabel(0, 0), "—");
  assert.equal(successRateLabel(299, 300), "99%");
  assert.equal(successRateLabel(1, 300), "1%");
  assert.equal(successRateLabel(3, 3), "100%");
  const item = { workflowId: "a", recordedDays: 3, firstSuccess: 1, firstTotal: 3, finalSuccess: 2, finalTotal: 2 };
  const response = { days: 30, dateFrom: "2026-11-14", dateTo: "2026-12-13", recordedFrom: "2026-12-03", timezone: "Asia/Shanghai" as const, checkedAt: "2026-12-13T10:00:00+08:00", items: [item] };
  assert.equal(validateChainSuccess(response), true);
  assert.equal(validateChainSuccess({ ...response, items: [{ ...item, firstSuccess: 4 }] }), false);
  assert.equal(validateChainSuccess({ ...response, items: [item, item] }), false);
  assert.deepEqual(sumChainSuccess([item, undefined, item]), { recordedDays: 6, firstSuccess: 2, firstTotal: 6, finalSuccess: 4, finalTotal: 4 });
});

test("today status rejects impossible completion and supports autoimport_task_queue source", () => {
  assert.equal(formatChainStatusTime("2026-09-09T16:30:00+00:00"), "09/10 00:30");
  const item = { workflowId: "test", active: true, state: "failed" as const, completedToday: true, completedAt: "2026-09-10T01:00:00Z", executionId: "1", startedAt: null, finishedAt: null };
  const response: ChainTodayResponse = { date: "2026-09-10", timezone: "Asia/Shanghai", checkedAt: "2026-09-10T02:00:00Z", source: "n8n_execution_metadata", items: [item] };
  assert.equal(validateTodayStatus(response), true);
  assert.equal(validateTodayStatus({ ...response, source: "autoimport_task_queue" }), true);
  assert.equal(todayStatusLabel(item).tone, "danger");
  assert.equal(todayStatusLabel(item).label, "最近自动执行失败");
  assert.equal(todayStatusLabel().label, "今天：无法核实");
  assert.equal(validateTodayStatus({ ...response, items: [{ ...item, state: "completed", completedAt: null }] }), false);
  assert.equal(validateTodayStatus({ ...response, items: [item, item] }), false);
});

test("today status distinguishes scheduled completion from an automatic retry", () => {
  const base = { workflowId: "test", active: true, state: "completed" as const, completedToday: true,
    completedAt: "2026-09-10T01:00:00Z", executionId: "1", startedAt: "2026-09-10T00:00:00Z", finishedAt: "2026-09-10T01:00:00Z" };
  const scheduled = { ...base, completedMode: "trigger" as const, executionMode: "trigger" as const };
  const retried = { ...base, completedMode: "webhook" as const, executionMode: "webhook" as const };
  assert.equal(todayStatusLabel(scheduled).label, "今天定时已完成");
  assert.equal(completedAtLabel(scheduled), "今日定时完成于");
  assert.equal(todayStatusLabel(retried).label, "今天重试已完成");
  assert.equal(completedAtLabel(retried), "今日重试完成于");
  const manual = { ...base, completedMode: "manual" as const, executionMode: "manual" as const };
  assert.equal(todayStatusLabel(manual).label, "今日手动补跑已完成");
  assert.equal(completedAtLabel(manual), "今日手动补跑完成于");
  const response: ChainTodayResponse = { date: "2026-09-10", timezone: "Asia/Shanghai", checkedAt: "2026-09-10T02:00:00Z", source: "n8n_execution_metadata", items: [manual] };
  assert.equal(validateTodayStatus(response), true);
  assert.equal(validateTodayStatus({ ...response, items: [{ ...manual, state: "running" }] }), false);
  assert.equal(validateTodayStatus({ ...response, items: [{ ...manual, completedMode: "trigger" }] }), false);
});
