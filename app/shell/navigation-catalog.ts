import type { PageId } from "@/lib/auth/page-catalog";

export const moduleKeys = [
  "n8n_workflows",
  "dashboard",
  "shop",
  "market",
  "customer_service",
  "sales",
  "inventory",
  "product",
  "workflow",
  "import",
  "settings",
  "ai",
] as const;

export type ModuleKey = (typeof moduleKeys)[number];

/**
 * Canonical, refresh-safe primary workspaces for every shell module. Nested
 * controls that require extra identity (for example a selected product detail)
 * deliberately stay outside this one-level URL contract.
 */
export const moduleViewCatalog = {
  n8n_workflows: {
    defaultView: "all",
    views: ["all", "tmall", "jd", "douyin", "pdd", "erp", "issues"],
  },
  dashboard: { defaultView: "overview", views: ["overview"] },
  shop: { defaultView: "analysis", views: ["analysis", "outlets", "platforms", "products", "promotion"] },
  market: { defaultView: "ranking", views: ["ranking", "overview", "compare", "settings"] },
  customer_service: { defaultView: "conversations", views: ["conversations", "manager"] },
  sales: { defaultView: "overview", views: ["overview", "channel", "category", "finance", "targets"] },
  inventory: { defaultView: "overview", views: ["overview", "age", "plan", "stale", "inbound", "tmall_warehouse", "guangdong"] },
  product: { defaultView: "overview", views: ["overview", "calculator"] },
  workflow: { defaultView: "plan", views: ["plan", "inspection", "reviews", "launch", "launch-followup", "variables"] },
  import: { defaultView: "files", views: ["files", "history"] },
  settings: { defaultView: "parameters", views: ["parameters", "master", "warehouses", "subdivisions", "dingtalk", "backups", "permissions"] },
  ai: { defaultView: "assistant", views: ["assistant", "agents", "memory", "space", "management", "scheduled", "configuration", "reports", "skills", "pipelines"] },
} as const satisfies Record<ModuleKey, { defaultView: string; views: readonly string[] }>;

export type ModuleViewKey<M extends ModuleKey = ModuleKey> =
  (typeof moduleViewCatalog)[M]["views"][number];

/** View opened by clicking the module itself in the sidebar, when it differs from the URL default. */
export function getModuleEntryView(module: ModuleKey): ModuleViewKey | undefined {
  if (module === "ai") return "agents";
  if (module === "shop") return "outlets";
  return undefined;
}

export function getDefaultModuleView<M extends ModuleKey>(module: M): ModuleViewKey<M> {
  return moduleViewCatalog[module].defaultView as ModuleViewKey<M>;
}

export function getModuleViews<M extends ModuleKey>(module: M): readonly ModuleViewKey<M>[] {
  return moduleViewCatalog[module].views as readonly ModuleViewKey<M>[];
}

export function isModuleViewKey<M extends ModuleKey>(module: M, value: string): value is ModuleViewKey<M> {
  return (moduleViewCatalog[module].views as readonly string[]).includes(value);
}

export type NavItem = {
  key: ModuleKey;
  label: string;
  short: string;
  description: string;
  badge?: string;
};

export const navItems = [
  { key: "dashboard", label: "BI 看板", short: "BI", description: "经营驾驶舱" },
  { key: "market", label: "市场分析", short: "市", description: "榜单、行业与竞品洞察" },
  { key: "sales", label: "销售分析", short: "销", description: "利润与渠道表现" },
  { key: "shop", label: "网店分析", short: "店", description: "多网店经营分析" },
  { key: "customer_service", label: "客服分析", short: "服", description: "会话导入与聊天分析" },
  { key: "product", label: "商品经营", short: "品", description: "商品、成本与毛利分析" },
  { key: "inventory", label: "库存管理", short: "库", description: "库存健康与备货" },
  { key: "workflow", label: "运营事务", short: "务", description: "计划、巡店与新品" },
  { key: "n8n_workflows", label: "自动化中心", short: "流", description: "流程运行、核验与恢复" },
  { key: "ai", label: "AI 助理", short: "AI", description: "工作台、报告自动化、口径知识与底座治理" },
  { key: "import", label: "数据导入", short: "入", description: "批次导入与校验" },
  { key: "settings", label: "系统设置", short: "设", description: "参数、映射与权限" },
] as const satisfies readonly NavItem[];

export type NavGroup = {
  label: string;
  keys: readonly ModuleKey[];
};

export type ModuleSubNavItem<M extends ModuleKey = ModuleKey> = {
  view: ModuleViewKey<M>;
  label: string;
  requiresAiAdmin?: boolean;
};

/**
 * Secondary sub-navigation items shown beside each module in the grouped top
 * navigation dropdown. Single-view modules intentionally have an empty array
 * so no redundant flyout panel appears.
 */
export const moduleSubNavCatalog: {
  [M in ModuleKey]: readonly ModuleSubNavItem<M>[];
} = {
  n8n_workflows: [
    { view: "all", label: "全部" },
    { view: "tmall", label: "天猫" },
    { view: "jd", label: "京东" },
    { view: "douyin", label: "抖音" },
    { view: "pdd", label: "拼多多" },
    { view: "erp", label: "ERP平台" },
    { view: "issues", label: "问题跟进" },
  ],
  dashboard: [],
  shop: [
    { view: "outlets", label: "网店总览" },
    { view: "analysis", label: "店铺分析" },
    { view: "platforms", label: "平台对比" },
    { view: "products", label: "商品表现" },
    { view: "promotion", label: "推广分析" },
  ],
  market: [
    { view: "ranking", label: "商品榜单" },
    { view: "overview", label: "行业汇报" },
    { view: "compare", label: "竞品对比" },
    { view: "settings", label: "系统和 AI 设置" },
  ],
  customer_service: [
    { view: "conversations", label: "会话与聊天记录" },
    { view: "manager", label: "客服管家" },
  ],
  sales: [
    { view: "overview", label: "销售总览" },
    { view: "channel", label: "渠道分析" },
    { view: "category", label: "品类分析" },
    { view: "finance", label: "财报分析" },
    { view: "targets", label: "目标进度情况" },
  ],
  inventory: [
    { view: "overview", label: "库存总览" },
    { view: "age", label: "库龄分析" },
    { view: "plan", label: "备货计划" },
    { view: "stale", label: "滞销清理" },
    { view: "inbound", label: "京东入仓监控" },
    { view: "tmall_warehouse", label: "天猫入仓监控" },
    { view: "guangdong", label: "广东入仓监控" },
  ],
  product: [
    { view: "overview", label: "商品经营" },
    { view: "calculator", label: "毛利测算" },
  ],
  workflow: [
    { view: "plan", label: "工作计划" },
    { view: "inspection", label: "巡店检查" },
    { view: "reviews", label: "评价维护" },
    { view: "launch", label: "新品上架" },
    { view: "launch-followup", label: "上新跟进" },
    { view: "variables", label: "变量配置" },
  ],
  import: [
    { view: "files", label: "文件导入" },
    { view: "history", label: "运行记录" },
  ],
  settings: [
    { view: "parameters", label: "系统参数" },
    { view: "master", label: "主数据与映射" },
    { view: "warehouses", label: "仓库映射" },
    { view: "subdivisions", label: "货品细分映射" },
    { view: "dingtalk", label: "钉钉机器人" },
    { view: "backups", label: "数据库备份" },
    { view: "permissions", label: "权限设置" },
  ],
  ai: [
    { view: "agents", label: "项目与确认卡" },
    { view: "space", label: "AI 空间" },
    { view: "pipelines", label: "经营报告", requiresAiAdmin: true },
    { view: "scheduled", label: "定时任务", requiresAiAdmin: true },
    { view: "skills", label: "技能库", requiresAiAdmin: true },
    { view: "memory", label: "个人记忆" },
    { view: "configuration", label: "口径与知识", requiresAiAdmin: true },
    { view: "management", label: "AI 管理", requiresAiAdmin: true },
  ],
};

export const STORE_PAGE_ROUTES: Readonly<Record<PageId, { module: ModuleKey; view: ModuleViewKey }>> = {
  "store-panorama": { module: "shop", view: "analysis" },
  "cs-manager": { module: "customer_service", view: "manager" },
  "product-performance": { module: "shop", view: "products" },
  "promotion": { module: "shop", view: "promotion" },
  "sales-category": { module: "sales", view: "category" },
};

export function pageIdForModuleView(moduleKey: ModuleKey, view: ModuleViewKey): PageId | null {
  for (const [pageId, route] of Object.entries(STORE_PAGE_ROUTES) as Array<[PageId, { module: ModuleKey; view: ModuleViewKey }]>) {
    if (route.module === moduleKey && route.view === view) return pageId;
  }
  return null;
}

export function isModuleViewAllowedForPages(
  moduleKey: ModuleKey,
  view: ModuleViewKey,
  allowedPages: readonly PageId[] | undefined,
): boolean {
  if (allowedPages === undefined) return true;
  const pageId = pageIdForModuleView(moduleKey, view);
  return pageId !== null && allowedPages.includes(pageId);
}

export function defaultRouteForPages(allowedPages: readonly PageId[]): { module: ModuleKey; view: ModuleViewKey } | null {
  for (const pageId of allowedPages) {
    const route = STORE_PAGE_ROUTES[pageId];
    if (route) return route;
  }
  return null;
}

export function filterNavGroupsForPages(allowedPages: readonly PageId[] | undefined): readonly NavGroup[] {
  if (allowedPages === undefined) return navGroups;
  return navGroups
    .map((group) => ({
      label: group.label,
      keys: group.keys.filter((moduleKey) =>
        getModuleSubNavItems(moduleKey, { canManageAi: false, allowedPages }).length > 0,
      ),
    }))
    .filter((group) => group.keys.length > 0);
}

export function getModuleSubNavItems(
  moduleKey: ModuleKey,
  options?: { canManageAi?: boolean; allowedPages?: readonly PageId[] },
): readonly ModuleSubNavItem[] {
  let items = moduleSubNavCatalog[moduleKey] as readonly ModuleSubNavItem[];
  if (options?.canManageAi === false) {
    items = items.filter((item) => !item.requiresAiAdmin);
  }
  if (options?.allowedPages !== undefined) {
    items = items.filter((item) => isModuleViewAllowedForPages(moduleKey, item.view, options.allowedPages));
  }
  return items;
}

export const navGroups = [
  {
    label: "协同执行",
    keys: ["workflow", "n8n_workflows"],
  },
  {
    label: "经营分析",
    keys: ["dashboard", "shop", "market", "customer_service", "sales"],
  },
  {
    label: "商品与供应链",
    keys: ["inventory", "product", "import"],
  },
  {
    label: "系统与智能",
    keys: ["settings", "ai"],
  },
] as const satisfies readonly NavGroup[];

export const importSourceKeys = [
  "sales",
  "inventory",
  "products",
  "sku_shipping_rates",
  "inventory_age",
  "combos",
  "finance",
  "jd_sku",
  "jd_sku_images",
  "jd_sku_daily",
  "jd_spu_daily",
  "tmall_product_master",
  "tmall_product_assets",
  "tmall_product_daily",
  "tmall_promotion",
  "customer_service",
] as const;

export type ImportSourceKey = (typeof importSourceKeys)[number];

const moduleKeySet: ReadonlySet<string> = new Set(moduleKeys);
const importSourceKeySet: ReadonlySet<string> = new Set(importSourceKeys);

export function isModuleKey(value: string): value is ModuleKey {
  return moduleKeySet.has(value);
}

export function isImportSourceKey(value: string): value is ImportSourceKey {
  return importSourceKeySet.has(value);
}
