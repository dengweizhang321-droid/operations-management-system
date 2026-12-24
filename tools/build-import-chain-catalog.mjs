import { readFile, writeFile } from "node:fs/promises";
import { applyTmallDirectDailyPolicy } from "../lib/netshop/tmall-direct-daily-policy-runtime.mjs";
import { jdCustomerServiceStores } from "../lib/jd/customer-service-stores.ts";

const root = new URL("../", import.meta.url);
const read = async (path) => JSON.parse((await readFile(new URL(path, root), "utf8")).replace(/^\uFEFF/, ""));

// Only this allowlisted display projection enters the browser. Never bundle
// browser profiles, download paths, credentials, or executable node parameters.
export async function buildImportChainCatalog() {
  const jd = (await read("config/jd-store-accounts.json")).stores.filter((s) => s.enabled);
  const jdSelfOperated = (await read("config/jd-self-operated-accounts.json")).accounts.filter((a) => a.enabled);
  const tmall = applyTmallDirectDailyPolicy((await read("config/tmall-store-accounts.json")).stores).filter((s) => s.enabled);
  const market = await read("config/jd-market-ranking-daily.json");
  const autoimportRules = (await read("backend/workflow/autoimport_rules.json")).rules;
  const entities = [
    { key: "tmall-warehouse", name: "天猫入仓", platform: "天猫" },
    { key: "jackyun", name: "吉客云 ERP", platform: "ERP" },
    { key: "jd_logistics", name: "京东入仓监控（事业部）", platform: "京东" },
    ...jdSelfOperated.map((a) => ({ key: a.accountKey, name: `京东自营（${a.accountName}）`, platform: "京东" })),
    ...jd.map((s) => ({ key: s.storeKey, name: s.shopName, platform: "京东" })),
    ...tmall.map((s) => ({ key: s.storeKey, name: s.shopName.replace(/^天猫-/, ""), platform: "天猫" })),
  ];
  const chains = [
    {
      key: "tmall_warehouse", backendChain: "tmall_warehouse", label: "天猫 · 入仓库存", platform: "天猫", timeoutMinutes: 30,
      modules: ["实仓良品实时库存"],
      steps: ["确认当日计划与货主", "独立浏览器导出并核对行数", "校验库存快照并导入", "精确批次回查"],
      slotNote: "独立登录目录，与京东、吉客云共用执行槽",
      scopeRule: "仅采集当天快照。任务规则与本机采集配置均须单独启用。",
      resumeRule: "异常停止，先核对当日批次与在途导出，禁止自动重放。",
      humanRule: "用专用浏览器处理登录，核对货主与快照日期。",
    },
    {
      key: "jackyun", backendChain: "jackyun_daily", label: "吉客云 ERP · 每日同步", platform: "ERP", timeoutMinutes: 50,
      modules: ["货品主数据", "分仓库存", "库龄", "销售明细", "组合装", "网店商品下载"],
      steps: ["到点创建任务并认领", "五表接口导出与完整校验", "按依赖顺序统一导入", "网店商品映射同步与独立回查"],
      slotNote: "独立吉客云登录目录，在 helper 侧与 jd 共用 legacy 槽（00:10 错峰运行）",
      scopeRule: "每日采集货品、分仓库存、库龄、销售明细（近45天）与组合装五张表，全部校验后按依赖顺序统一导入；再独立同步网店商品下载快照（platform/SKU↔ERP 映射）。",
      resumeRule: "任一表导出未完成时本轮不提前导入任何表；下次重试仅补跑未完成的表。",
      humanRule: "会话或 Mac 钥匙串 登录失效（MANUAL_ACTION_LOGIN_REQUIRED）或导入结果未知（MANUAL_ACTION_IMPORT_RESULT_UNKNOWN）时立即暂停并钉钉通知，人工核对后重新排队。",
    },
    {
      key: "jd_self_operated", backendChain: "jd_self_operated", label: "京东自营 · 入仓、采购、对账、企业购与商品主档", platform: "京东", timeoutMinutes: 40,
      modules: ["供应链库存-商品明细日报表（配送中心·全部纵版）", "VC 采购订单明细（非图书）", "VC 自营对账列表", "商智企业购商品明细", "VC 自营商品主档"],
      steps: ["校验供应商登录态与身份", "采集自营供应链库存与企业购明细", "导出 VC 采购订单明细、自营对账列表与商品主档", "校验导入并回查精确批次"],
      slotNote: "独立自营专用浏览器，归属 jd 浏览器组与所有京东链路串行执行",
      scopeRule: "每日采集商智自营供应链库存、商智企业购商品明细、VC 采购订单明细（按单×SKU，近90天）、VC 自营对账列表（按单据保留正负号，近365天）与 VC 自营商品主档快照，分别导入到「自营入仓监控」与「店铺分析 · 企业购」。",
      resumeRule: "五类来源独立记账；某项失败不影响已验真来源，下轮重试仅补跑未完成来源。",
      humanRule: "登录态失效、验证码、凭据被拒、账号身份不符或任务不唯一时暂停并钉钉提醒，人工处理后在运行记录重新排队。",
    },
    {
      key: "jd_logistics", backendChain: "jd_logistics", label: "京东 · 入仓库存", platform: "京东", timeoutMinutes: 40,
      modules: ["库存流水", "店铺商品", "实时库存", "T-1库存快照"],
      steps: ["到点创建任务并认领", "四类来源串行下载与校验导入", "精确批次与当前版本回查", "缺货提醒与投递回查"],
      slotNote: "归属 jd 浏览器组，与所有京东链路串行执行，共用 legacy 槽",
      scopeRule: "按事业部范围采集库存流水、店铺商品、C 仓实时库存和 T-1 库存快照；实时库存与 T-1 快照均验真后触发缺货提醒。",
      resumeRule: "四类来源独立记录业务状态；部分成功时下轮仅补跑未成功来源（实时与 T-1 配对提醒会在未完成提醒时一并复核）。",
      humanRule: "命中 3 类登录凭据风险码（凭据被拒 / 账号锁定 / 提交结果未决）会额外标记 noAutoRetry 并暂停，切勿盲目重跑，需登录京麦核实后再重新排队。",
    },
    {
      key: "jd_customer_service", backendChain: "jd_customer_service", label: "京东 · 客服聊天记录", platform: "京东", timeoutMinutes: 40,
      modules: ["客服会话 Excel", "聊天记录 LOG", "分天配对导入"],
      steps: ["固定店铺与截至昨天30天", "双文件下载、校验与分天导入", "原文件、精确批次与实际归属回查"],
      slotNote: "归属 jd 浏览器组，四店错峰 20 分钟串行，共用 legacy 槽",
      scopeRule: "固定采集截至昨天滚动 30 天的客服会话 Excel 与聊天记录 LOG，双文件校验后按日拆分并逐日导入回查。",
      resumeRule: "若部分日期导入成功记为 partial，下轮自动重试仅补跑缺失日期。",
      humanRule: "京麦登录失效、验证码/滑块或店铺身份与注册表不符时暂停并钉钉告警，完成人工登录后重新排队。",
    },
    {
      key: "jd", backendChain: "jd_products", label: "京东 · 商品与商智店铺数据", platform: "京东", timeoutMinutes: 45,
      modules: ["商品 SKU 主数据", "SKU 主图与属性", "SKU 分天", "SPU 分天", "商智交易概况", "商智流量来源", "商智搜索词分析", "客服管家（接待/促成/推荐）", "商智排名定位", "商智热门关键词（仅市场榜单账号店）"],
      steps: ["每店独立排程与认领", "十类数据源校验并落库", "精确批次与日期覆盖回查"],
      slotNote: "归属 jd 浏览器组（四店已拆分为 4 条独立店铺规则，组内串行）",
      scopeRule: "每店独立采集商品 SKU 主数据、京麦原生 SKU 主图与细分属性、商智 SKU/SPU 分天、交易概况、流量来源与搜索词分析，以及京麦客服管家（接待绩效、促成订单、推荐订单）与商智排名定位；市场榜单账号所在店另采商智热门关键词（7 类目热搜榜/飙升榜），逐项校验落库并复核日期覆盖。",
      resumeRule: "单店内的各个来源独立记录进度；某一项失败不影响已验真来源，下轮仅补跑未完成来源。",
      humanRule: "触发登录或安全验证异常（JD_PRODUCTS_LOGIN_MANUAL_ACTION）时仅暂停该店，不影响其他 3 家京东店继续执行。",
    },
    {
      key: "jd_market", backendChain: "jd_market", label: "京东商智 · 市场榜单", platform: "京东", timeoutMinutes: 40,
      modules: market.categories.map((c) => c.systemCategory),
      steps: ["计算 7 大类目缺失日", "分类目下载、校验并导入", "原目标日期覆盖回查"],
      slotNote: "归属 jd 浏览器组，使用洗碗机旗舰店受控账号，组内串行",
      scopeRule: "覆盖商用净水、开水器、炒菜机、绞肉切片机、切菜机、洗碗机、磨粉粉碎机共 7 个行业类目，按缺失日分块下载并回查覆盖。",
      resumeRule: "7 个类目各自独立记账；任一类目失败形成 partial，后续重试仅补跑未完成类目。",
      humanRule: "商智登录态失效（JD_MARKET_LOGIN_MANUAL_ACTION）时暂停并推送钉钉，人工重新登录后重新排队。",
    },
    {
      key: "jd_promotion", backendChain: "jd_promotion", label: "京准通 · AI 推广", platform: "京东", timeoutMinutes: 40,
      modules: ["推广商品日数据"],
      steps: ["计算推广缺失日（每轮≤31天）", "逐日生成并下载报表", "校验、导入与精确批次回查"],
      slotNote: "归属 jd 浏览器组，仅白名单 2 店（商用设备 / 切肉机）串行执行",
      scopeRule: "按缺失日期逐日（每轮最多 31 天）从自定义报表「AI推广数据自动下载」导出 UTF-8 CSV，校验导入并回查精确批次；无缺口时零下载正常完成。",
      resumeRule: "逐日落库；若中途某天失败标记 partial，下轮重试自动跳过已覆盖日期，从剩余缺失日继续。",
      humanRule: "登录人工介入或下载中心任务无法唯一归属（禁止重复新建报表）时暂停并钉钉提醒，人工核查后重新排队。",
    },
    {
      key: "tmall", backendChain: "tmall_daily", label: "天猫 · 商品、推广与主数据", platform: "天猫", timeoutMinutes: 40,
      modules: ["生意参谋商品日数据", "推广商品日数据", "阿里妈妈关键词报表", "店铺货品主数据"],
      steps: ["核查近90天缺口", "逐日补齐商品、推广与关键词报表", "每日直连更新货品主数据与收尾"],
      slotNote: "每店独立浏览器组（tmall-<店>）与独立线程槽，不同天猫店可并行（受全局 3 路并发约束）",
      scopeRule: "核查截至本地昨天的近 90 个完整日，逐日循环补齐生意参谋商品日、阿里妈妈四场景直连推广日与阿里妈妈关键词报表；并执行每日货品主数据 MTOP 分批直连导出与合并导入。",
      resumeRule: "数据未出（SOURCE_NOT_READY）归类为普通失败，每 60 分钟自动重试至 23:00（不发钉钉，次日由补缺任务继续补）。",
      humanRule: "验证码/滑块、登录态失效、店铺身份不符或直连任务异常时，仅暂停本店并推送钉钉，其他天猫店不受影响。",
    },
  ];
  const rules = [];
  // Runtime enablement comes from the backend status response.
  const addAutoimportRules = (chainKey, backendChain, entries) => {
    const chainRules = autoimportRules.filter((r) => r.chain === backendChain);
    for (const entry of entries) {
      const rule = chainRules.find((r) => r.accountKey === entry.accountKey);
      if (!rule) throw new Error(`Missing autoimport rule for ${backendChain} account: ${entry.accountKey}`);
      const [hour, minute] = rule.schedule.at.split(":");
      rules.push({
        chainKey,
        backendChain,
        ruleKey: rule.ruleKey,
        accountKey: rule.accountKey,
        browserGroup: rule.browserGroup,
        entityKeys: [entry.entityKey],
        workflowId: `autoimport-${rule.ruleKey}`,
        name: entry.nameFor(rule),
        timezone: "Asia/Shanghai",
        scheduleAt: rule.schedule.at,
        schedules: [`${Number(minute)} ${Number(hour)} * * *`],
        retry: {
          intervalMinutes: rule.retry.intervalMinutes,
          until: rule.retry.until,
          // null = no daily limit; only a missing value takes the backend default.
          maxAttempts: rule.retry.maxAttempts === undefined ? 6 : rule.retry.maxAttempts,
        },
        sources: [...rule.sources],
        definitionFile: "backend/workflow/autoimport_rules.json",
        source: "autoimport",
        ...(entry.extra ?? {}),
      });
    }
  };
  addAutoimportRules("tmall_warehouse", "tmall_warehouse", [{
    entityKey: "tmall-warehouse", accountKey: "tmall-warehouse",
    nameFor: rule => "天猫入仓实时库存（任务表，" + rule.schedule.at + "）",
  }]);
  addAutoimportRules("jackyun", "jackyun_daily", [{
    entityKey: "jackyun", accountKey: "jackyun-main",
    nameFor: (rule) => `吉客云五表接口导出导入（任务表，${rule.schedule.at}）`,
  }]);
  addAutoimportRules("jd_self_operated", "jd_self_operated", jdSelfOperated.map((a) => ({
    entityKey: a.accountKey, accountKey: a.accountKey,
    nameFor: (rule) => `京东自营入仓库存销量下载导入（任务表，${rule.schedule.at}，${a.granularity}）`,
  })));
  addAutoimportRules("jd_logistics", "jd_logistics", [{
    entityKey: "jd_logistics", accountKey: "jd-yiyong-director",
    nameFor: (rule) => `京东物流四类数据下载导入（任务表，${rule.schedule.at}）`,
  }]);
  for (const storeKey of jdCustomerServiceStores.map((s) => s.storeKey)) {
    if (!jd.some((store) => store.storeKey === storeKey)) throw new Error(`Missing customer-service store: ${storeKey}`);
  }
  addAutoimportRules("jd_customer_service", "jd_customer_service", jdCustomerServiceStores.map((s) => ({
    entityKey: s.storeKey, accountKey: s.storeKey,
    nameFor: (rule) => `京东${s.shopName}客服聊天记录下载导入（任务表，${rule.schedule.at}，30天）`,
  })));
  addAutoimportRules("jd", "jd_products", jd.map((s) => ({
    entityKey: s.storeKey, accountKey: s.storeKey,
    nameFor: (rule) => `京东${s.shopName}商品数据下载导入（任务表，${rule.schedule.at}）`,
  })));
  const marketStore = jd.find((s) => s.storeKey === market.storeKey);
  if (!marketStore) throw new Error(`Missing market store: ${market.storeKey}`);
  addAutoimportRules("jd_market", "jd_market", [{
    entityKey: market.storeKey, accountKey: market.storeKey,
    nameFor: (rule) => `京东商智市场榜单下载导入（任务表，${rule.schedule.at}，7大类目）`,
  }]);
  const promotionStores = ["jd-yiyong-director", "jd-maidehao-operator1"].map((storeKey) => {
    const store = jd.find((s) => s.storeKey === storeKey);
    if (!store) throw new Error(`Missing promotion store: ${storeKey}`);
    return store;
  });
  addAutoimportRules("jd_promotion", "jd_promotion", promotionStores.map((s) => ({
    entityKey: s.storeKey, accountKey: s.storeKey,
    nameFor: (rule) => `京准通${s.shopName} AI 推广下载导入（任务表，${rule.schedule.at}）`,
  })));
  addAutoimportRules("tmall", "tmall_daily", tmall.map((s) => ({
    entityKey: s.storeKey, accountKey: s.storeKey,
    nameFor: (rule) => `天猫${s.shopName.replace(/^天猫-/, "")}商品推广与货品（任务表，${rule.schedule.at}）`,
    extra: s.productMasterCadence?.intervalDays ? { masterIntervalDays: s.productMasterCadence.intervalDays } : {},
  })));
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
