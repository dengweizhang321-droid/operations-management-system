import { readFile, writeFile } from "node:fs/promises";
import { applyTmallDirectDailyPolicy } from "../lib/netshop/tmall-direct-daily-policy-runtime.mjs";
import { jdCustomerServiceStores } from "../lib/jd/customer-service-stores.ts";

const root = new URL("../", import.meta.url);
const read = async (path) => JSON.parse((await readFile(new URL(path, root), "utf8")).replace(/^\uFEFF/, ""));

// Only this allowlisted display projection enters the browser. Never bundle
// browser profiles, download paths, credentials, or executable node parameters.
export async function buildImportChainCatalog() {
  const jd = (await read("config/jd-store-accounts.json")).stores.filter((s) => s.enabled);
  const tmall = applyTmallDirectDailyPolicy((await read("config/tmall-store-accounts.json")).stores).filter((s) => s.enabled);
  const market = await read("config/jd-market-ranking-daily.json");
  const entities = [{ key: "jackyun", name: "吉客云 ERP", platform: "ERP" },
    ...jd.map((s) => ({ key: s.storeKey, name: s.shopName, platform: "京东" })),
    ...tmall.map((s) => ({ key: s.storeKey, name: s.shopName.replace(/^天猫-/, ""), platform: "天猫" })),
    { key: "jd_logistics", name: "京东入仓监控（事业部）", platform: "京东" },
    { key: "tmall_warehouse", name: "天猫入仓监控（货主）", platform: "天猫" }];
  const chains = [
    { key: "jackyun", label: "吉客云 ERP · 五表", platform: "ERP", modules: ["货品主数据", "分仓库存", "库龄", "销售明细", "组合装"], steps: ["建立计划", "五表导出", "完整文件校验", "按依赖顺序导入", "独立批次回查"] },
    { key: "jd", label: "京东 · 商品数据", platform: "京东", modules: ["商品 SKU 主数据", "SKU 分天", "SPU 分天"], steps: ["固定日期与店铺", "逐店串行下载并导入", "批次与日期覆盖回查"] },
    { key: "jd_market", label: "京东商智 · 市场榜单", platform: "京东", modules: market.categories.map((c) => c.systemCategory), steps: ["计算榜单缺失日", "分块下载、校验并导入", "原目标日期覆盖回查"] },
    { key: "jd_promotion", label: "京准通 · AI 推广", platform: "京东", modules: ["推广商品日数据"], steps: ["固定店铺与日期", "生成并下载报表", "校验、导入与回查"] },
    { key: "jd_customer_service", label: "京东 · 客服聊天记录", platform: "京东", modules: ["客服会话 Excel", "聊天记录 LOG", "分天配对导入"], steps: ["固定店铺与截至昨天30天", "双文件下载、校验与分天导入", "原文件、精确批次与实际归属回查"] },
    { key: "tmall", label: "天猫 · 商品、推广与主数据", platform: "天猫", modules: ["生意参谋商品日数据", "推广商品日数据", "店铺货品主数据"], steps: ["核查近7天缺口", "逐日下载缺失商品数据", "签收、导入并回查", "推广下载、导入并回查", "复查并继续下一缺失日", "每日货品更新与收尾"] },
    { key: "jd_logistics", label: "京东 · 入仓库存", platform: "京东", modules: ["库存流水", "店铺商品", "实时库存", "T-1库存快照"], steps: ["冻结事业部来源与日期计划", "串行下载、完整校验并导入", "精确批次与当前版本回查", "缺货提醒与投递回查", "释放执行所有权"] },
    { key: "tmall_warehouse", label: "天猫 · 入仓库存", platform: "天猫", modules: ["实仓良品实时库存"], steps: ["冻结货主与采集日", "导出签收、完整校验并导入", "精确批次与当前版本回查", "释放执行所有权"] },
  ];
  const rules = [];
  const add = async (chainKey, entityKeys, file, extra = {}) => {
    const definition = await read(`automation/n8n/${file}.workflow.json`);
    const schedules = definition.nodes.filter((n) => n.type === "n8n-nodes-base.scheduleTrigger")
      .flatMap((n) => n.parameters.rule.interval)
      .map((s) => s.expression || `每 ${s.daysInterval || 1} 天 ${s.triggerAtHour || 0}:${String(s.triggerAtMinute || 0).padStart(2, "0")}`);
    rules.push({ chainKey, entityKeys, workflowId: definition.id, name: definition.name,
      timezone: definition.settings?.timezone || "未配置", schedules, definitionFile: `automation/n8n/${file}.workflow.json`, ...extra });
  };
  // Chains now running on the backend task queue (no n8n definition file to
  // read) generate their catalog rule from autoimport_rules.json instead
  // (方案 1a/第4阶段清理清单 §1a, extended to jackyun_daily by
  // docs/jackyun-daily-task-queue-20261206/方案.md §4 "监控方案甲"). One entry
  // per (ruleKey, entityKey, display name) triple; `nameFor` renders each
  // entry's own display name from its matched autoimport rule, so a chain
  // with a varying per-entity label (customer service: per-store shop name)
  // and one with a fixed label (jackyun: one account, one fixed name) share
  // the same generator.
  const addAutoimportRules = (chainKey, backendChain, entries, autoimportRules) => {
    // `chainKey` is the display-layer key (entities/chains above, e.g.
    // "jackyun"); `backendChain` is autoimport_rules.json's own `chain`
    // field (e.g. "jackyun_daily") -- the two differ for jackyun because the
    // display chain predates the task-queue migration and this batch's own
    // 方案 keeps chainKey "jackyun" unchanged, while jd_customer_service's
    // display chainKey already equals its backend chain.
    const chainRules = autoimportRules.filter((r) => r.chain === backendChain);
    for (const entry of entries) {
      const rule = chainRules.find((r) => r.accountKey === entry.accountKey);
      if (!rule) throw new Error(`Missing autoimport rule for ${backendChain} account: ${entry.accountKey}`);
      const [hour, minute] = rule.schedule.at.split(":");
      rules.push({
        chainKey, entityKeys: [entry.entityKey], workflowId: `autoimport-${rule.ruleKey}`,
        name: entry.nameFor(rule), timezone: "Asia/Shanghai", schedules: [`${Number(minute)} ${Number(hour)} * * *`],
        definitionFile: "backend/workflow/autoimport_rules.json", source: "autoimport",
      });
    }
  };
  await add("jd", jd.map((s) => s.storeKey), "jd-multi-store-daily.chromium-silent-copy");
  await add("jd_market", [market.storeKey], "jd-market-ranking-daily.chromium-silent-copy");
  await add("jd_promotion", ["jd-yiyong-director"], "jd-promotion-daily");
  await add("jd_promotion", ["jd-maidehao-operator1"], "jd-promotion-cut-meat-20260813-14");
  const autoimportRules = (await read("backend/workflow/autoimport_rules.json")).rules;
  // 吉客云五表 (docs/jackyun-daily-task-queue-20261206/方案.md §4): one rule,
  // one fixed entity ("jackyun", matching `entities`/`chains` above -- not
  // the rule's own accountKey "jackyun-main", which is an autoimport
  // subject_key, not a display entity).
  addAutoimportRules("jackyun", "jackyun_daily", [{
    entityKey: "jackyun", accountKey: "jackyun-main",
    nameFor: (rule) => `吉客云五表接口导出导入（任务表，${rule.schedule.at}）`,
  }], autoimportRules);
  for (const storeKey of jdCustomerServiceStores.map((s) => s.storeKey)) {
    if (!jd.some(store => store.storeKey === storeKey)) throw new Error(`Missing customer-service store: ${storeKey}`);
  }
  addAutoimportRules("jd_customer_service", "jd_customer_service", jdCustomerServiceStores.map((s) => ({
    entityKey: s.storeKey, accountKey: s.storeKey,
    nameFor: (rule) => `京东${s.shopName}客服聊天记录下载导入（任务表，${rule.schedule.at}，30天）`,
  })), autoimportRules);
  for (const s of tmall) {
    const file = `${s.storeKey}-seven-day-gap-loop`;
    await add("tmall", [s.storeKey], file, { masterIntervalDays: s.productMasterCadence?.intervalDays });
  }
  // Inventory workflows own department/owner scopes, not the sales-store roster.
  await add("jd_logistics", ["jd_logistics"], "jd-logistics-daily");
  // Tmall warehouse remains a disabled draft pending dedicated login/configuration.
  // Keep its display scope, but do not declare an adopted schedule or completion contract.
  // Legacy JD templates and the manual Tmall file-watcher are not adopted rules either.
  return { source: "repository_definitions", entities, chains, rules };
}

// Server-only completion contract: never send executable node parameters to clients.
export async function buildManualCompletionContracts(catalog) {
  const stageOrder = { jackyun: "ABCDE", jd: "ABC", jd_market: "ABC", jd_promotion: "ABC", jd_customer_service: "ABC", tmall: "ABCPM", jd_logistics: "ABCD", tmall_warehouse: "ABC" };
  const n8nRules = catalog.rules.filter((rule) => rule.source !== "autoimport");
  return Object.fromEntries(await Promise.all(n8nRules.map(async (rule) => {
    const definition = await read(rule.definitionFile);
    const inventory = ["jd_logistics", "tmall_warehouse"].includes(rule.chainKey);
    const previous = rule.chainKey === "tmall" ? await read(`automation/n8n/${rule.entityKeys[0]}${
      ["tmall-yijiu", "tmall-yiyong"].includes(rule.entityKeys[0]) ? "-direct-pm-candidate" : "-sycm-cookie-daily"
    }.workflow.json`) : null;
    const unique = (predicate) => {
      const matches = definition.nodes.filter(predicate);
      if (matches.length !== 1 || matches[0].disabled || matches[0].continueOnFail) throw new Error(`Invalid completion contract: ${rule.workflowId}`);
      const node = { name: matches[0].name, type: matches[0].type };
      if (inventory) {
        const onError = matches[0].onError || "stopWorkflow";
        if (!["stopWorkflow", "continueErrorOutput"].includes(onError)) throw new Error(`Unsafe inventory completion contract: ${rule.workflowId}`);
        if (onError !== "stopWorkflow") node.onError = onError;
      }
      const old = previous?.nodes.filter(predicate) ?? [];
      if (previous && old.length !== 1) throw new Error(`Invalid historical completion contract: ${rule.workflowId}`);
      if (old[0] && old[0].name !== node.name) node.aliases = [old[0].name];
      return node;
    };
    const loop = rule.chainKey === "tmall" && definition.nodes.some(n => n.name.startsWith("N·"));
    const order = loop ? "ABCPNM" : stageOrder[rule.chainKey];
    const nodes = [unique(n => n.type === "n8n-nodes-base.manualTrigger"),
      ...(inventory ? [unique(n => n.name === "领取共享 helper"), unique(n => n.name === "已领取执行所有权？")] : []),
      ...[...order].map(stage => {
        const node = unique(n => n.name.startsWith(`${stage}·`) && n.type === "n8n-nodes-base.httpRequest");
        if (loop && "BCPN".includes(stage)) {
          node.repeatGroup = "tmallDaily";
          node.maximumAttempts = 8; // One empty preflight plus at most seven dates.
        }
        if (loop && stage === "N") node.optional = true; // Original single-day executions remain valid.
        if (rule.chainKey === "tmall" && stage === "M") node.maximumAttempts = 1;
        if (inventory) node.maximumAttempts = 1;
        return node;
      })];
    if (loop) nodes.push({ ...unique(n => n.name === "全部缺失日已补齐？" && n.type === "n8n-nodes-base.if"), optional: true });
    if (inventory) nodes.push({ ...unique(n => n.name === "成功后释放 helper" && n.type === "n8n-nodes-base.httpRequest"), maximumAttempts: 1 });
    return [rule.workflowId, nodes];
  })));
}

if (process.argv[1] && import.meta.url === (await import("node:url")).pathToFileURL(process.argv[1]).href) {
  const catalog = await buildImportChainCatalog();
  await writeFile(new URL("lib/imports/chain-catalog.generated.json", root), `${JSON.stringify(catalog, null, 2)}\n`);
  const n8nRules = catalog.rules.filter((r) => r.source !== "autoimport");
  const autoimportRuleKeys = catalog.rules.filter((r) => r.source === "autoimport").map((r) => r.workflowId.replace(/^autoimport-/, ""));
  await writeFile(new URL("backend/workflow/import_chain_catalog.json", root), `${JSON.stringify({
    workflowIds: n8nRules.map(r => r.workflowId), autoimportRuleKeys,
    manualCompletion: await buildManualCompletionContracts(catalog),
  }, null, 2)}\n`);
}
