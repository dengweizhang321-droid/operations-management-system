"use client";

import { Component, lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, useTransition } from "react";
import type { ReactNode, RefObject } from "react";
import packageInfo from "../package.json";
import { requestJson } from "@/lib/http/api-client";
import { clearViewCache, syncViewCachePrincipal } from "@/lib/http/view-cache";
import {
  createAiPageContext,
  normalizeAiPageFilters,
  type AiPageContext,
} from "@/lib/ai/page-context";
import AiWorkspaceHost from "./ai-workspace-host";
import {
  AiPageContextProvider,
  removeAiPageRegistration,
  resolveActiveAiPageRegistration,
  upsertAiPageRegistration,
  type AiPageRegistration,
} from "./ai-page-context-provider";
import StatisticalPeriodPicker from "./statistical-period-picker";
import AppShell from "./shell/app-shell";
import GlobalHeader from "./shell/global-header";
import ModuleErrorBoundary from "./shell/module-error-boundary";
import ModuleLoadingState from "./shell/module-loading-state";
import CustomerServiceTabs from "./customer-service-tabs";
import {
  createReloadableLazy,
  resetReloadableLazyScope,
} from "./shell/reloadable-lazy";
import {
  defaultRouteForPages,
  getDefaultModuleView,
  isModuleKey,
  isModuleViewKey,
  isModuleViewAllowedForPages,
  navItems,
  pageIdForModuleView,
  type ImportSourceKey,
  type ModuleKey,
  type ModuleViewKey,
} from "./shell/navigation-catalog";
import type { PageId } from "@/lib/auth/page-catalog";
import {
  normalizeShellLocation,
  parseShellLocation,
  serializeShellLocation,
  type ShellPeriodState,
  type StoreOverviewLocation,
  defaultStoreOverviewLocation,
  updateShopContextLocation,
  drillShopLocation,
  returnShopLocation,
  updateModuleViewLocation,
} from "./shell/navigation-contract";
import type { QueueJumpTarget } from "./import-chain-rules-view";
import type { ProductIdentity } from "@/lib/netshop/insights-contract";
import { defaultShopLocationContext, type ShopLocationContext, type ShopDrillScope } from "./shell/shop-context";
import { bindShopPresentationHistory, readBoundShopLocationContext, shopPresentationHistoryMatches } from "./shell/shop-presentation-history";
import { normalizeModuleView } from "./shell/module-view-contract";
import SidebarNavigation from "./shell/sidebar-navigation";
import DisplaySettingsControl from "./shell/display-settings";
import { createNavigationPreloader } from "./shell/navigation-preload";
import { useModuleViewState } from "./shell/use-module-view-state";
import {
  type CurrentUser,
  type SalesRangeLabel,
  addIsoDays,
  clampIsoDate,
  shanghaiIsoToday,
  selectedMonthPeriod,
  skuSalesPeriod,
  shellPeriodForRange,
  rangeForShellPeriod,
  previousYearPeriod,
} from "./module-view-shared";
export { canManageFinanceTargets, validateFinanceTargetDeletionReason } from "./module-view-shared";
import type {
  GlobalSearchGroupKey,
  GlobalSearchItem,
  GlobalSearchResult,
} from "./global-search-dialog";
import Dialog from "./ui/dialog";
import { SearchableSelect } from "./ui/searchable-select";
import TableColumnFilters from "./ui/table-column-filters";

const { Component: MarketView, controller: marketCode } = createReloadableLazy("market", () => import("./market-view"));
const { Component: N8nWorkflowView, controller: n8nWorkflowCode } = createReloadableLazy("n8n_workflows", () => import("./n8n-workflow-view"));
const { Component: OperationsView, controller: operationsCode } = createReloadableLazy("workflow", () => import("./operations-view"));
const { Component: SettingsView, controller: settingsCode } = createReloadableLazy("settings", () => import("./settings-view"));
const GlobalSearchDialog = lazy(() => import("./global-search-dialog"));
const { Component: CustomerServiceView, controller: customerServiceCode } = createReloadableLazy("customer_service", () => import("./customer-service-view"));
const { Component: CustomerServiceManagerView } = createReloadableLazy("customer_service", () => import("./customer-service-manager-view"));
const { Component: AiModuleView, controller: aiCode } = createReloadableLazy("ai", () => import("./ai-module-view"));
const { Component: DashboardView, controller: dashboardCode } = createReloadableLazy("dashboard", () => import("./dashboard-module-view"));
const { Component: ShopView, controller: shopCode } = createReloadableLazy("shop", () => import("./shop-module-view"));
const { Component: SalesView, controller: salesCode } = createReloadableLazy("sales", () => import("./sales-module-view"));
const { Component: InventoryView, controller: inventoryCode } = createReloadableLazy("inventory", () => import("./inventory-module-view"));
const { Component: ProductView, controller: productCode } = createReloadableLazy("product", () => import("./product-module-view"));
const { Component: ImportView, controller: importCode } = createReloadableLazy("import", () => import("./import-module-view"));
const prepareNavigationModule = createNavigationPreloader({
  sales: salesCode.preload,
  inventory: inventoryCode.preload,
  product: productCode.preload,
  market: marketCode.preload,
  dashboard: dashboardCode.preload,
  shop: shopCode.preload,
  workflow: operationsCode.preload,
  customer_service: customerServiceCode.preload,
  n8n_workflows: n8nWorkflowCode.preload,
  import: importCode.preload,
  settings: settingsCode.preload,
  ai: aiCode.preload,
});

// 在入口模块求值的第 0ms 即预加载当前 URL 对应的首个业务模块（默认 dashboard），
// 消除等 React 水合与 useEffect 后才开始下载首屏 chunk 的串行瀑布。
if (typeof window !== "undefined") {
  try {
    prepareNavigationModule(parseShellLocation(window.location.href).module);
  } catch {
    // 忽略异常 URL，后续 applyLocationState 会兜底处理。
  }
}

type GlobalSearchLoadBoundaryProps = {
  children: ReactNode;
  resetKey: number;
  onRetry: () => void;
  onClose: () => void;
  returnFocusRef: RefObject<HTMLElement | null>;
};

class GlobalSearchLoadBoundary extends Component<GlobalSearchLoadBoundaryProps, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidUpdate(previousProps: GlobalSearchLoadBoundaryProps) {
    if (this.state.failed && previousProps.resetKey !== this.props.resetKey) {
      this.setState({ failed: false });
    }
  }

  render() {
    if (!this.state.failed) return this.props.children;
    return <Dialog open onClose={this.props.onClose} dialogId="global-search-load-error" ariaLabel="全系统搜索加载失败" className="panel search-modal" returnFocusRef={this.props.returnFocusRef}>
      <div className="data-state data-state-error" role="alert" aria-live="assertive">
        <span className="state-symbol" aria-hidden="true">!</span>
        <strong>全系统搜索加载失败</strong>
        <p>搜索工作区未载入，当前页面与筛选未受影响。</p>
        <div className="data-state-actions">
          <button type="button" className="primary-button" onClick={this.props.onRetry}>重新加载搜索</button>
          <button type="button" className="secondary-button" onClick={this.props.onClose}>关闭</button>
        </div>
      </div>
    </Dialog>;
  }
}

function GlobalSearchLoadingDialog({ onClose, returnFocusRef }: { onClose: () => void; returnFocusRef: RefObject<HTMLElement | null> }) {
  return <Dialog open onClose={onClose} dialogId="global-search-loading" ariaLabel="正在加载全系统搜索" className="panel search-modal" returnFocusRef={returnFocusRef}>
    <div className="data-state" role="status" aria-live="polite">
      <span className="state-spinner" aria-hidden="true" />
      <strong>正在加载全系统搜索</strong>
      <p>正在载入搜索工作区…</p>
      <button type="button" className="secondary-button" onClick={onClose}>取消</button>
    </div>
  </Dialog>;
}

type NavigationIntentOptions = {
  salesChannelDimension?: "shop" | "channel" | "platform";
  shopScope?: ShopDrillScope;
  importQueueTarget?: QueueJumpTarget | null;
};

type ShellViewProps = {
  range: SalesRangeLabel;
  customStartDate: string;
  customEndDate: string;
  importSource?: ImportSourceKey;
  moduleView: ModuleViewKey;
  onNavigate: (key: ModuleKey, importSource?: ImportSourceKey, requestedView?: ModuleViewKey, options?: NavigationIntentOptions) => void;
  salesChannelIntent?: { id: number; dimension: "shop" | "channel" | "platform" } | null;
  importQueueIntent?: { id: number; target?: QueueJumpTarget | null } | null;
  onAskAi: (prompt: string) => void;
  aiContextPrompt: string;
  aiPageContext: AiPageContext | null;
  onModuleViewChange: (view: ModuleViewKey) => void;
  onApplyPeriod?: (startDate: string, endDate: string, intent?: "rolling" | "quarter") => void;
  currentUser: CurrentUser | null;
  authReady: boolean;
  overview: StoreOverviewLocation;
  periodKind?: string;
  onOverviewChange: (next: StoreOverviewLocation) => void;
  shopContext: ShopLocationContext;
  onShopContextChange: (next: Partial<ShopLocationContext>) => void;
  onShopDrill: (view: ModuleViewKey<"shop">, product: ProductIdentity | null, section?: string, scopePatch?: ShopDrillScope) => void;
  onShopReturn: () => void;
};

const viewMap: Record<ModuleKey, (props: ShellViewProps) => React.ReactNode> = {
  n8n_workflows: ({ currentUser, moduleView, onModuleViewChange, onNavigate }) => <N8nWorkflowView currentUser={currentUser} moduleView={normalizeModuleView("n8n_workflows", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} onOpenQueueRecord={(target) => onNavigate("import", undefined, "history", { importQueueTarget: target })} onOpenBatches={() => onNavigate("import", undefined, "history")} />,
  dashboard: ({ range, customStartDate, customEndDate, currentUser, authReady, onNavigate }) => <DashboardView range={range} customStartDate={customStartDate} customEndDate={customEndDate} currentUser={currentUser} authReady={authReady} onNavigate={onNavigate} />,
  shop: ({ range, customStartDate, customEndDate, onNavigate, moduleView, onModuleViewChange, overview, onOverviewChange, onApplyPeriod, currentUser, periodKind, shopContext, onShopContextChange, onShopDrill, onShopReturn }) => <ShopView context={shopContext} onContextChange={onShopContextChange} onDrill={onShopDrill} onReturn={onShopReturn} periodKind={periodKind} overview={overview} onOverviewChange={onOverviewChange} onApplyPeriod={onApplyPeriod} currentUser={currentUser} range={range} customStartDate={customStartDate} customEndDate={customEndDate} onNavigate={onNavigate} moduleView={normalizeModuleView("shop", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} />,
  market: ({ customStartDate, customEndDate, currentUser, moduleView, onModuleViewChange, onApplyPeriod }) => <MarketView customStartDate={customStartDate} customEndDate={customEndDate} currentUser={currentUser} moduleView={normalizeModuleView("market", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} onApplyPeriod={onApplyPeriod} />,
  customer_service: ({ customStartDate, customEndDate, currentUser, onNavigate, moduleView, onModuleViewChange }) => <><CustomerServiceTabs active={normalizeModuleView("customer_service", moduleView)} onChange={(next) => onModuleViewChange(next)} allowedPages={currentUser?.pages} />{normalizeModuleView("customer_service", moduleView) === "manager" ? <CustomerServiceManagerView currentUser={currentUser} /> : <CustomerServiceView customStartDate={customStartDate} customEndDate={customEndDate} currentUser={currentUser} onNavigate={onNavigate} />}</>,
  sales: ({ range, customStartDate, customEndDate, currentUser, moduleView, onModuleViewChange, salesChannelIntent }) => <SalesView range={range} customStartDate={customStartDate} customEndDate={customEndDate} currentUser={currentUser} moduleView={normalizeModuleView("sales", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} channelDimensionIntent={salesChannelIntent} />,
  inventory: ({ customStartDate, customEndDate, currentUser, moduleView, onModuleViewChange, onAskAi }) => <InventoryView customStartDate={customStartDate} customEndDate={customEndDate} currentUser={currentUser} moduleView={normalizeModuleView("inventory", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} onAskAi={onAskAi} />,
  product: ({ range, customStartDate, customEndDate, moduleView, onModuleViewChange, currentUser, authReady }) => authReady ? <ProductView key={JSON.stringify(currentUser)} identity={currentUser} range={range} customStartDate={customStartDate} customEndDate={customEndDate} moduleView={normalizeModuleView("product", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} /> : <ModuleLoadingState title="正在加载货品管理">正在确认登录身份与数据范围…</ModuleLoadingState>,
  workflow: ({ currentUser, moduleView, onModuleViewChange }) => <OperationsView currentUser={currentUser} moduleView={normalizeModuleView("workflow", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} />,
  import: ({ importSource, currentUser, moduleView, onModuleViewChange, importQueueIntent, onNavigate }) => <ImportView importSource={importSource} currentUser={currentUser} moduleView={normalizeModuleView("import", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} queueIntent={importQueueIntent} onOpenAutomationCenter={() => onNavigate("n8n_workflows", undefined, "all")} />,
  settings: ({ currentUser, moduleView, onModuleViewChange }) => <SettingsView currentUser={currentUser} moduleView={normalizeModuleView("settings", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} />,
  ai: ({ currentUser, aiContextPrompt, aiPageContext, moduleView, onModuleViewChange }) => <AiModuleView currentUser={currentUser} externalChat initialContextPrompt={aiContextPrompt} initialPageContext={aiPageContext} moduleView={normalizeModuleView("ai", moduleView)} onModuleViewChange={(view) => onModuleViewChange(view)} />,
};

export default function Home() {
  const [currentUser, setCurrentUser] = useState<CurrentUser | null>(null);
  const [authReady, setAuthReady] = useState(false);
  const shopPresentationPrincipal = currentUser ? JSON.stringify([currentUser.email, currentUser.role, currentUser.scopeRestricted]) : null;
  const [active, setActive] = useState<ModuleKey>("dashboard");
  const [moduleTransitionPending, startModuleTransition] = useTransition();
  const [shellLocationReady, setShellLocationReady] = useState(false);
  const { selection: moduleViewSelection, syncFromLocation: syncModuleViewFromLocation, setSelection: setModuleViewSelection, pushView: pushModuleView } = useModuleViewState();
  const [importSource, setImportSource] = useState<ImportSourceKey | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  const [mobileMenu, setMobileMenu] = useState(false);
  const [range, setRange] = useState<SalesRangeLabel>("本月");
  const [customEndDate, setCustomEndDate] = useState(shanghaiIsoToday);
  const [customStartDate, setCustomStartDate] = useState(() => addIsoDays(shanghaiIsoToday(), -29));
  const [selectedMonth, setSelectedMonth] = useState(() => shanghaiIsoToday().slice(0, 7));
  const [statPeriodPickerOpen, setStatPeriodPickerOpen] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [globalSearchLoadVersion, setGlobalSearchLoadVersion] = useState(0);
  const [aiContextPrompt, setAiContextPrompt] = useState("");
  const [aiPanelOpen, setAiPanelOpen] = useState(false);
  const [aiPromptId, setAiPromptId] = useState(0);
  const [requestedAiMode, setRequestedAiMode] = useState<{ mode: "chat" | "agent"; nonce: number; owner: string } | null>(null);
  const [aiHandoffContext, setAiHandoffContext] = useState<AiPageContext | null>(null);
  const [aiRegistrations, setAiRegistrations] = useState<AiPageRegistration[]>([]);
  const publishAiDetails = useCallback((registration: AiPageRegistration) => {
    setAiRegistrations(current => upsertAiPageRegistration(current, registration));
    return () => setAiRegistrations(current => removeAiPageRegistration(current, registration.token));
  }, []);
  const closeAiPanel = useCallback(() => setAiPanelOpen(false), []);
  const [aiPageContext, setAiPageContext] = useState<AiPageContext | null>(null);
  const [GlobalSearchDialogView, setGlobalSearchDialogView] = useState(() => GlobalSearchDialog);
  const [globalSearchQuery, setGlobalSearchQuery] = useState("");
  const [globalSearchResult, setGlobalSearchResult] = useState<GlobalSearchResult | null>(null);
  const [globalSearchLoading, setGlobalSearchLoading] = useState(false);
  const [globalSearchError, setGlobalSearchError] = useState("");
  const [globalSearchLoadingGroup, setGlobalSearchLoadingGroup] = useState<GlobalSearchGroupKey | null>(null);
  const [globalSearchGroupError, setGlobalSearchGroupError] = useState("");
  const mobileMenuButtonRef = useRef<HTMLButtonElement>(null);
  const pageTitleRef = useRef<HTMLHeadingElement>(null);
  const accountButtonRef = useRef<HTMLButtonElement>(null);
  const globalSearchGenerationRef = useRef(0);
  const globalSearchControllerRef = useRef<AbortController | null>(null);
  const globalSearchGroupGenerationRef = useRef(0);
  const globalSearchGroupControllerRef = useRef<AbortController | null>(null);
  const globalSearchGroupRequestKeyRef = useRef("");
  const [globalSearchEditVersion, setGlobalSearchEditVersion] = useState(0);
  const customMaxDate = shanghaiIsoToday();
  const customMinDate = `${Number(customMaxDate.slice(0, 4)) - 1}-01-01`;
  const [customIntent, setCustomIntent] = useState<"rolling" | "quarter" | undefined>();
  const [overview, setOverview] = useState<StoreOverviewLocation>(defaultStoreOverviewLocation);
  const [shopContext, setShopContext] = useState<ShopLocationContext>(defaultShopLocationContext);
  const [salesChannelIntent, setSalesChannelIntent] = useState<{ id: number; dimension: "shop" | "channel" | "platform" } | null>(null);
  const [importQueueIntent, setImportQueueIntent] = useState<{ id: number; target?: QueueJumpTarget | null } | null>(null);
  const globalPeriod = useMemo(
    () => skuSalesPeriod(range, customStartDate, customEndDate),
    [customEndDate, customStartDate, range],
  );
  const pickerEndDate = clampIsoDate(globalPeriod.endDate, customMinDate, customMaxDate);
  const pickerStartDate = clampIsoDate(globalPeriod.startDate, customMinDate, pickerEndDate);
  const shellPeriod = useMemo(
    () => { const p = shellPeriodForRange(range, selectedMonth, customStartDate, customEndDate); return p.kind === "custom" && customIntent ? { ...p, intent: customIntent } : p; },
    [customEndDate, customStartDate, range, selectedMonth, customIntent],
  );
  const activeModuleView = moduleViewSelection.module === active
    ? moduleViewSelection.view
    : getDefaultModuleView(active);
  const closeMobileMenu = useCallback(() => setMobileMenu(false), []);
  const toggleCollapsed = useCallback(() => {
    setCollapsed((value) => {
      const next = !value;
      try {
        window.localStorage.setItem("teruisi.shell.v1", JSON.stringify({ sidebarCollapsed: next }));
      } catch {
        // A storage failure must not prevent the navigation from working.
      }
      return next;
    });
  }, []);

  useEffect(() => {
    try {
      const stored = JSON.parse(window.localStorage.getItem("teruisi.shell.v1") ?? "null") as { sidebarCollapsed?: unknown } | null;
      if (typeof stored?.sidebarCollapsed === "boolean") setCollapsed(stored.sidebarCollapsed);
    } catch {
      // Ignore malformed or unavailable optional preferences.
    }
  }, []);

  const isStaffMode = Boolean(currentUser?.staffMode);
  const parseMePayload = (payload: {
    user?: CurrentUser;
    displayName?: string;
    jobLabel?: string;
    scope?: { stores?: string[] } | null;
    pages?: PageId[];
    canViewCost?: boolean;
  }): CurrentUser | null => {
    if (payload.user) return payload.user;
    if (Array.isArray(payload.pages) && payload.scope && Array.isArray(payload.scope.stores)) {
      return {
        email: `staff:${payload.displayName ?? ""}`,
        displayName: payload.displayName ?? "",
        role: "viewer",
        roleLabel: payload.jobLabel || "员工",
        scopeRestricted: true,
        pages: payload.pages,
        canViewCost: payload.canViewCost === true,
        scopeStores: payload.scope.stores,
        jobLabel: payload.jobLabel ?? "",
        staffMode: true,
      };
    }
    return null;
  };

  useEffect(() => {
    const controller = new AbortController();
    void requestJson<{
      user?: CurrentUser;
      displayName?: string;
      jobLabel?: string;
      scope?: { stores?: string[] } | null;
      pages?: PageId[];
      canViewCost?: boolean;
    }>("/api/auth/me", { signal: controller.signal })
      .then((payload) => {
        const parsed = parseMePayload(payload);
        if (parsed) setCurrentUser(parsed);
      })
      .catch(() => undefined)
      .finally(() => {
        if (!controller.signal.aborted) setAuthReady(true);
      });
    return () => controller.abort();
  }, []);

  // Poll /api/auth/me every 60s in staff mode; revoke/disable forces immediate logout to /staff-login.
  useEffect(() => {
    if (!isStaffMode) return;
    let cancelled = false;
    const redirectToLogin = () => {
      clearViewCache();
      setCurrentUser(null);
      window.location.replace("/staff-login");
    };
    const timer = window.setInterval(() => {
      void fetch("/api/auth/me", { cache: "no-store" })
        .then(async (resp) => {
          if (cancelled) return;
          if (resp.status === 401 || resp.status === 403) {
            redirectToLogin();
            return;
          }
          if (!resp.ok) return;
          const payload = (await resp.json()) as Parameters<typeof parseMePayload>[0];
          const parsed = parseMePayload(payload);
          if (!parsed || !parsed.staffMode) {
            redirectToLogin();
            return;
          }
          setCurrentUser(parsed);
        })
        .catch(() => undefined);
    }, 60_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [isStaffMode]);

  useEffect(() => {
    if (!authReady) return;
    syncViewCachePrincipal(
      currentUser
        ? JSON.stringify([
            currentUser.email,
            currentUser.role,
            currentUser.scopeRestricted,
            currentUser.displayName,
            currentUser.scopeStores ?? null,
            currentUser.pages ?? null,
            currentUser.canViewCost ?? null,
          ])
        : "",
    );
  }, [authReady, currentUser]);

  // Staff mode: when landing on "/" with no explicit module, open the first authorized page.
  useEffect(() => {
    if (!isStaffMode || !shellLocationReady) return;
    const url = new URL(window.location.href);
    const hasExplicitModule = url.searchParams.has("module");
    if (!hasExplicitModule && currentUser?.pages?.length) {
      const target = defaultRouteForPages(currentUser.pages);
      if (target && (active !== target.module || activeModuleView !== target.view)) {
        setActive(target.module);
        setModuleViewSelection(target.module, target.view);
        const nextUrl = serializeShellLocation({ module: target.module, view: target.view, period: shellPeriod }, window.location.href);
        window.history.replaceState(window.history.state, "", nextUrl);
      }
    }
  }, [active, activeModuleView, currentUser?.pages, isStaffMode, setModuleViewSelection, shellLocationReady, shellPeriod]);

  // Best-effort page_view logging in staff mode (server dedupes 10 min; failures stay silent).
  useEffect(() => {
    if (!isStaffMode || !shellLocationReady || !currentUser?.pages?.length) return;
    const pageId = pageIdForModuleView(active, activeModuleView);
    if (!pageId || !currentUser.pages.includes(pageId)) return;
    void fetch("/api/access-control/access-events", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ page: pageId }),
      cache: "no-store",
    }).catch(() => undefined);
  }, [active, activeModuleView, currentUser?.pages, isStaffMode, shellLocationReady]);

  useEffect(() => {
    if (shellLocationReady) prepareNavigationModule(active);
  }, [active, shellLocationReady]);

  const applyLocationState = useCallback(() => {
    const state = parseShellLocation(window.location.href);
    prepareNavigationModule(state.module);
    const today = shanghaiIsoToday();
    const minDate = `${Number(today.slice(0, 4)) - 1}-01-01`;
    setActive(state.module);
    setOverview(state.overview ?? defaultStoreOverviewLocation);
    setShopContext(readBoundShopLocationContext(window.location.href, window.history.state, shopPresentationPrincipal));
    syncModuleViewFromLocation(window.location.href);
    setImportSource(state.source ?? null);
    setRange(rangeForShellPeriod(state.period));
    setCustomIntent(state.period.kind === "custom" ? state.period.intent : undefined);
    setStatPeriodPickerOpen(false);
    let appliedPeriod = state.period;
    if (state.period.kind === "calendar_month") {
      const month = state.period.month > today.slice(0, 7) ? today.slice(0, 7) : state.period.month;
      const period = selectedMonthPeriod(month);
      setSelectedMonth(month);
      setCustomStartDate(period.startDate);
      setCustomEndDate(period.endDate > today ? today : period.endDate);
      appliedPeriod = { kind: "calendar_month", month };
    } else if (state.period.kind === "previous_year") {
      setCustomStartDate(state.period.from);
      setCustomEndDate(state.period.to);
    } else if (state.period.kind === "custom") {
      const endDate = state.period.to > today ? today : state.period.to < minDate ? minDate : state.period.to;
      const startDate = state.period.from < minDate ? minDate : state.period.from > endDate ? endDate : state.period.from;
      setCustomStartDate(startDate);
      setCustomEndDate(endDate);
      appliedPeriod = { kind: "custom", from: startDate, to: endDate, ...(state.period.intent ? { intent: state.period.intent } : {}) };
    }
    const normalizedContractUrl = normalizeShellLocation(window.location.href);
    const normalized = serializeShellLocation({
      module: state.module,
      view: state.view,
      ...(state.source ? { source: state.source } : {}),
      period: appliedPeriod,
    }, normalizedContractUrl);
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (normalized !== currentUrl) {
      const history = shopPresentationHistoryMatches(window.history.state, window.location.href, shopPresentationPrincipal)
        ? bindShopPresentationHistory(window.history.state, normalized, shopPresentationPrincipal) : window.history.state;
      window.history.replaceState(history, "", normalized);
    }
    setShopContext(readBoundShopLocationContext(normalized, window.history.state, shopPresentationPrincipal));
    setShellLocationReady(true);
  }, [shopPresentationPrincipal, syncModuleViewFromLocation]);

  useEffect(() => {
    applyLocationState();
    const onPopState = () => {
      closeMobileMenu();
      applyLocationState();
      window.requestAnimationFrame(() => pageTitleRef.current?.focus());
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [applyLocationState, closeMobileMenu]);

  useEffect(() => {
    if (isStaffMode) return;
    const handleShortcut = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setSearchOpen(true);
      }
    };
    window.addEventListener("keydown", handleShortcut);
    return () => window.removeEventListener("keydown", handleShortcut);
  }, [isStaffMode]);

  const cancelGlobalSearchRequests = useCallback(() => {
    globalSearchGenerationRef.current += 1;
    globalSearchControllerRef.current?.abort();
    globalSearchControllerRef.current = null;
    globalSearchGroupGenerationRef.current += 1;
    globalSearchGroupControllerRef.current?.abort();
    globalSearchGroupControllerRef.current = null;
    globalSearchGroupRequestKeyRef.current = "";
  }, []);

  useEffect(() => {
    if (!searchOpen || isStaffMode) return;
    const query = globalSearchQuery.trim();
    if (Array.from(query).length < 2) return;
    const generation = globalSearchGenerationRef.current + 1;
    globalSearchGenerationRef.current = generation;
    globalSearchControllerRef.current?.abort();
    globalSearchGroupGenerationRef.current += 1;
    globalSearchGroupControllerRef.current?.abort();
    globalSearchGroupControllerRef.current = null;
    globalSearchGroupRequestKeyRef.current = "";
    const controller = new AbortController();
    globalSearchControllerRef.current = controller;
    // Own the debounce and request together. Returning to the same text after
    // cancellation must still schedule a replacement for this edit generation.
    const timer = window.setTimeout(() => { void (async () => {
      setGlobalSearchLoading(true);
      setGlobalSearchLoadingGroup(null);
      setGlobalSearchGroupError("");
      setGlobalSearchError("");
      try {
        const payload = await requestJson<GlobalSearchResult>(`/api/search?q=${encodeURIComponent(query)}`, { signal: controller.signal });
        if (!payload || payload.query !== query || !Array.isArray(payload.groups) || !payload.groups.every((group) => Array.isArray(group.items)) || !Array.isArray(payload.unavailableDomains)) throw new Error("搜索结果格式不完整");
        if (controller.signal.aborted || generation !== globalSearchGenerationRef.current) return;
        setGlobalSearchResult(payload);
      } catch (error) {
        if (controller.signal.aborted || generation !== globalSearchGenerationRef.current) return;
        setGlobalSearchError(error instanceof Error ? error.message : "搜索失败");
        setGlobalSearchResult(null);
      } finally {
        if (!controller.signal.aborted && generation === globalSearchGenerationRef.current) {
          setGlobalSearchLoading(false);
          if (globalSearchControllerRef.current === controller) globalSearchControllerRef.current = null;
        }
      }
    })(); }, 220);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [globalSearchQuery, globalSearchEditVersion, searchOpen]);

  const isStaffRouteAllowed = !isStaffMode || isModuleViewAllowedForPages(active, activeModuleView, currentUser?.pages ?? []);
  const isAiChat = !isStaffMode && active === "ai" && activeModuleView === "assistant";
  const current = isAiChat ? { label: "AI 对话", description: "AI 助理对话工作台" } : navItems.find((item) => item.key === active) ?? navItems[0];
  const View = viewMap[active];

  const currentShopLocation = useCallback(() => {
    const state = parseShellLocation(window.location.href);
    return state.module === "shop" ? serializeShellLocation({ ...state, shop: readBoundShopLocationContext(window.location.href, window.history.state, shopPresentationPrincipal) }, window.location.href) : window.location.href;
  }, [shopPresentationPrincipal]);
  const changeOverview = useCallback((next: StoreOverviewLocation) => {
    const state = parseShellLocation(currentShopLocation());
    const nextUrl = serializeShellLocation({ ...state, overview: next }, currentShopLocation());
    if (nextUrl !== `${window.location.pathname}${window.location.search}${window.location.hash}`) window.history.pushState(bindShopPresentationHistory(window.history.state, nextUrl, shopPresentationPrincipal), "", nextUrl);
    setOverview(next);
  }, [currentShopLocation, shopPresentationPrincipal]);
  const changeShopContext = useCallback((next: Partial<ShopLocationContext>) => {
    const nextUrl = updateShopContextLocation(currentShopLocation(), next);
    if (nextUrl !== `${window.location.pathname}${window.location.search}${window.location.hash}`) window.history.pushState(bindShopPresentationHistory(window.history.state, nextUrl, shopPresentationPrincipal), "", nextUrl);
    setShopContext(readBoundShopLocationContext(nextUrl, window.history.state, shopPresentationPrincipal));
  }, [currentShopLocation, shopPresentationPrincipal]);
  const drillShop = useCallback((view: ModuleViewKey<"shop">, product: ProductIdentity | null, section?: string, scopePatch?: ShopDrillScope) => {
    const nextUrl = drillShopLocation(currentShopLocation(), view, product, section, scopePatch);
    if (nextUrl !== `${window.location.pathname}${window.location.search}${window.location.hash}`) window.history.pushState(bindShopPresentationHistory(window.history.state, nextUrl, shopPresentationPrincipal), "", nextUrl);
    applyLocationState();
  }, [applyLocationState, currentShopLocation, shopPresentationPrincipal]);
  const returnShop = useCallback(() => {
    const nextUrl = returnShopLocation(currentShopLocation());
    if (nextUrl !== `${window.location.pathname}${window.location.search}${window.location.hash}`) window.history.pushState(bindShopPresentationHistory(window.history.state, nextUrl, shopPresentationPrincipal), "", nextUrl);
    applyLocationState();
  }, [applyLocationState, currentShopLocation, shopPresentationPrincipal]);

  const replacePeriodUrl = useCallback((period: ShellPeriodState) => {
    const nextUrl = serializeShellLocation({
      module: active,
      view: normalizeModuleView(active, activeModuleView),
      ...(active === "import" && importSource ? { source: importSource } : {}),
      period,
    }, currentShopLocation());
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextUrl !== currentUrl) window.history.replaceState(bindShopPresentationHistory(window.history.state, nextUrl, shopPresentationPrincipal), "", nextUrl);
    setShopContext(readBoundShopLocationContext(nextUrl, window.history.state, shopPresentationPrincipal));
  }, [active, activeModuleView, currentShopLocation, importSource, shopPresentationPrincipal]);

  const hrefForModule = useCallback((key: ModuleKey, requestedView?: ModuleViewKey) => {
    // 服务端和浏览器首次渲染都不读地址栏，挂载并同步地址后再带上现有查询参数，避免两端链接不一致。
    const currentUrl = shellLocationReady ? window.location.href : "/";
    return serializeShellLocation({ module: key, view: requestedView ?? getDefaultModuleView(key), period: shellPeriod }, currentUrl);
  }, [shellLocationReady, shellPeriod]);

  const selectModule = useCallback((key: ModuleKey, nextImportSource?: ImportSourceKey, requestedView?: ModuleViewKey, options?: NavigationIntentOptions) => {
    const nextSource = key === "import" ? nextImportSource : undefined;
    const nextView = requestedView ? normalizeModuleView(key, requestedView) : getDefaultModuleView(key);
    const nextShop = key === "shop" && options?.shopScope
      ? { ...defaultShopLocationContext, platforms: options.shopScope.platforms, outlets: options.shopScope.outlets }
      : undefined;
    const nextUrl = serializeShellLocation({
      module: key,
      view: nextView,
      ...(nextSource ? { source: nextSource } : {}),
      ...(nextShop ? { shop: nextShop } : {}),
      period: shellPeriod,
    }, currentShopLocation());
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextUrl !== currentUrl) window.history.pushState(bindShopPresentationHistory(window.history.state, nextUrl, shopPresentationPrincipal), "", nextUrl);
    startModuleTransition(() => {
      if (key === "sales" && options?.salesChannelDimension) {
        setSalesChannelIntent((prev) => ({ id: (prev?.id ?? 0) + 1, dimension: options.salesChannelDimension! }));
      }
      if (key === "import") {
        setImportQueueIntent(options?.importQueueTarget !== undefined
          ? { id: Date.now(), target: options.importQueueTarget }
          : null);
      }
      setModuleViewSelection(key, nextView);
      setImportSource(nextSource ?? null);
      setActive(key);
      setShopContext(readBoundShopLocationContext(nextUrl, window.history.state, shopPresentationPrincipal));
    });
    closeMobileMenu();
    window.scrollTo({ top: 0, behavior: "auto" });
    window.requestAnimationFrame(() => window.requestAnimationFrame(() => pageTitleRef.current?.focus()));
  }, [closeMobileMenu, currentShopLocation, setModuleViewSelection, shellPeriod, shopPresentationPrincipal, startModuleTransition]);

  const selectModuleView = useCallback((view: ModuleViewKey) => {
    const nextView = normalizeModuleView(active, view);
    const expected = updateModuleViewLocation(currentShopLocation(), active, nextView);
    const nextUrl = pushModuleView(active, nextView, bindShopPresentationHistory(window.history.state, expected, shopPresentationPrincipal));
    setShopContext(readBoundShopLocationContext(nextUrl, window.history.state, shopPresentationPrincipal));
  }, [active, currentShopLocation, pushModuleView, shopPresentationPrincipal]);

  const activeAiRegistration = useMemo(
    () => resolveActiveAiPageRegistration(aiRegistrations, active, activeModuleView),
    [aiRegistrations, active, activeModuleView],
  );
  const currentAiContext = useMemo(() => {
    const details = activeAiRegistration?.details ?? null;
    const effectiveView = details?.viewOverride && isModuleViewKey(active, details.viewOverride)
      ? normalizeModuleView(active, details.viewOverride)
      : normalizeModuleView(active, activeModuleView);
    const usesPeriod = ["dashboard", "shop", "market", "customer_service", "sales", "product"].includes(active)
      && !(active === "market" && effectiveView === "settings")
      && !(active === "sales" && ["finance", "targets"].includes(effectiveView));
    const period = details?.period !== undefined ? details.period : usesPeriod ? globalPeriod : null;
    return createAiPageContext({ module: active, view: effectiveView,
      startDate: period?.startDate, endDate: period?.endDate,
      importSource: active === "import" ? importSource : null, filters: normalizeAiPageFilters(details?.filters) ?? undefined });
  }, [active, activeModuleView, activeAiRegistration, globalPeriod, importSource]);
  const aiContextError = activeAiRegistration
    ? activeAiRegistration.details.blockedReason || (normalizeAiPageFilters(activeAiRegistration.details.filters) === null
      ? "当前筛选项目过多或查询文字过长。请缩小筛选，或移除页面上下文后提问。" : "") : "";

  const askAiWithContext = useCallback((prompt: string) => {
    const boundedPrompt = Array.from(prompt.trim()).slice(0, 4_000).join("");
    if (!boundedPrompt) return;
    setAiPageContext(currentAiContext);
    setAiContextPrompt(boundedPrompt);
    setAiPromptId(value => value + 1);
    setAiPanelOpen(true);
  }, [currentAiContext]);

  const askAiAboutCurrentPage = useCallback(() => {
    askAiWithContext("请结合当前页面的数据分析重点变化、异常及可能原因，并说明数据来源和统计范围。");
  }, [askAiWithContext]);

  const handleSidebarNavigate = useCallback((event: React.MouseEvent<HTMLAnchorElement>, key: ModuleKey, view?: ModuleViewKey) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    selectModule(key, undefined, view);
  }, [selectModule]);

  const loadMoreGlobalSearchGroup = useCallback(async (groupKey: GlobalSearchGroupKey, page: number) => {
    const query = globalSearchQuery.trim();
    if (!searchOpen || Array.from(query).length < 2) return;
    const generation = globalSearchGroupGenerationRef.current + 1;
    globalSearchGroupGenerationRef.current = generation;
    globalSearchGroupControllerRef.current?.abort();
    const controller = new AbortController();
    globalSearchGroupControllerRef.current = controller;
    const nextPage = Number.isInteger(page) ? Math.min(10_000, Math.max(2, page)) : 2;
    const requestKey = `${query}\u001f${groupKey}\u001f${nextPage}`;
    globalSearchGroupRequestKeyRef.current = requestKey;
    setGlobalSearchLoadingGroup(groupKey);
    setGlobalSearchGroupError("");
    try {
      const params = new URLSearchParams({ q: query, group: groupKey, page: String(nextPage) });
      const payload = await requestJson<GlobalSearchResult>(`/api/search?${params.toString()}`, { signal: controller.signal });
      const incomingGroup = payload?.groups?.find((group) => group.key === groupKey);
      if (payload?.query !== query || !incomingGroup || !Array.isArray(incomingGroup.items) || !Array.isArray(payload.unavailableDomains)) throw new Error("搜索分组响应格式不完整");
      if (controller.signal.aborted || generation !== globalSearchGroupGenerationRef.current || requestKey !== globalSearchGroupRequestKeyRef.current) return;
      setGlobalSearchResult((currentResult) => {
        if (!currentResult || currentResult.query !== query) return currentResult;
        const currentGroup = currentResult.groups.find((group) => group.key === groupKey);
        if (!currentGroup) return currentResult;
        const seenIds = new Set(currentGroup.items.map((item) => item.id));
        const mergedItems = [...currentGroup.items];
        for (const item of incomingGroup.items) {
          if (seenIds.has(item.id)) continue;
          seenIds.add(item.id);
          mergedItems.push(item);
        }
        const mergedGroup = { ...currentGroup, ...incomingGroup, page: nextPage, hasMore: nextPage < 10_000 && incomingGroup.hasMore, items: mergedItems };
        const groups = currentResult.groups.map((group) => group.key === groupKey ? mergedGroup : group);
        return {
          ...currentResult,
          groups,
          returned: groups.reduce((total, group) => total + group.items.length, 0),
          truncated: groups.some((group) => group.hasMore),
          unavailableDomains: [...new Set([...currentResult.unavailableDomains, ...payload.unavailableDomains])],
        };
      });
    } catch (error) {
      if (controller.signal.aborted || generation !== globalSearchGroupGenerationRef.current || requestKey !== globalSearchGroupRequestKeyRef.current) return;
      setGlobalSearchGroupError(error instanceof Error ? error.message : "加载更多搜索结果失败");
    } finally {
      if (!controller.signal.aborted && generation === globalSearchGroupGenerationRef.current && requestKey === globalSearchGroupRequestKeyRef.current) {
        setGlobalSearchLoadingGroup(null);
        if (globalSearchGroupControllerRef.current === controller) globalSearchGroupControllerRef.current = null;
      }
    }
  }, [globalSearchQuery, searchOpen]);

  const closeGlobalSearch = useCallback(() => {
    cancelGlobalSearchRequests();
    setSearchOpen(false);
    setGlobalSearchQuery("");
    setGlobalSearchResult(null);
    setGlobalSearchError("");
    setGlobalSearchGroupError("");
    setGlobalSearchLoading(false);
    setGlobalSearchLoadingGroup(null);
  }, [cancelGlobalSearchRequests]);
  const retryGlobalSearchDialog = useCallback(() => {
    setGlobalSearchDialogView(() => lazy(() => import("./global-search-dialog")));
    setGlobalSearchLoadVersion((version) => version + 1);
  }, []);
  const updateGlobalSearchQuery = useCallback((value: string) => {
    cancelGlobalSearchRequests();
    setGlobalSearchQuery(value);
    setGlobalSearchEditVersion((version) => version + 1);
    setGlobalSearchError("");
    setGlobalSearchGroupError("");
    setGlobalSearchLoading(Array.from(value.trim()).length >= 2);
    setGlobalSearchLoadingGroup(null);
  }, [cancelGlobalSearchRequests]);
  const selectGlobalSearchItem = useCallback(async (item: GlobalSearchItem) => {
    let targetModule: ModuleKey | null = null;
    let targetView: ModuleViewKey | undefined;
    try {
      const {
        isGlobalSearchItemModuleValid,
        isGlobalSearchTargetForItem,
        parseGlobalSearchTarget,
      } = await import("./global-search-dialog");
      const target = parseGlobalSearchTarget(item.target);
      if (target && isGlobalSearchTargetForItem(item, target)) {
        targetModule = target.module;
        targetView = target.view;
      } else if (isGlobalSearchItemModuleValid(item)) {
        // A malformed optional deep link may only fall back to its validated module default.
        targetModule = item.module;
      }
    } catch {
      // Navigation fails closed if the validation chunk cannot be loaded.
    }
    if (!targetModule) return;
    selectModule(targetModule, undefined, targetView);
    closeGlobalSearch();
  }, [closeGlobalSearch, selectModule]);
  const selectRange = (nextRange: SalesRangeLabel) => {
    if (nextRange === "去年同期" && range === "去年同期") return;
    if (nextRange === "自定义") {
      setStatPeriodPickerOpen(true);
      return;
    }
    setRange(nextRange);
    setStatPeriodPickerOpen(false);
    if (nextRange === "去年同期") {
      const period = previousYearPeriod(globalPeriod);
      setCustomStartDate(period.startDate);
      setCustomEndDate(period.endDate);
      replacePeriodUrl({ kind: "previous_year", from: period.startDate, to: period.endDate });
    } else if (nextRange === "月度") {
      const period = selectedMonthPeriod(selectedMonth);
      setCustomStartDate(period.startDate);
      setCustomEndDate(period.endDate > customMaxDate ? customMaxDate : period.endDate);
      replacePeriodUrl({ kind: "calendar_month", month: selectedMonth });
    } else {
      replacePeriodUrl(shellPeriodForRange(nextRange, selectedMonth, customStartDate, customEndDate));
    }
  };
  const updateSelectedMonth = (month: string) => {
    if (!/^\d{4}-\d{2}$/.test(month)) return;
    setSelectedMonth(month);
    const period = selectedMonthPeriod(month);
    setCustomStartDate(period.startDate);
    setCustomEndDate(period.endDate > customMaxDate ? customMaxDate : period.endDate);
    replacePeriodUrl({ kind: "calendar_month", month });
  };

  const applyCustomPeriod = (startDate: string, endDate: string, intent?: "rolling" | "quarter") => {
    setCustomIntent(intent);
    setRange("自定义");
    setCustomStartDate(startDate);
    setCustomEndDate(endDate);
    setStatPeriodPickerOpen(false);
    replacePeriodUrl({ kind: "custom", from: startDate, to: endDate, ...(intent ? { intent } : {}) });
  };

  return (
    <>
      <AppShell
        collapsed={collapsed}
        mobileOpen={mobileMenu}
        onCloseMobile={closeMobileMenu}
        headerHidden={isAiChat}
        transitionPending={moduleTransitionPending}
        sidebar={<SidebarNavigation active={active} activeView={activeModuleView} collapsed={collapsed} canManageAi={currentUser?.role === "admin" && !currentUser.scopeRestricted} allowedPages={isStaffMode ? (currentUser?.pages ?? []) : undefined} staffMode={isStaffMode} hrefForModule={hrefForModule} onNavigate={handleSidebarNavigate} onPrepareModule={prepareNavigationModule} onToggleCollapsed={toggleCollapsed} />}
        header={<GlobalHeader
          title={current.label}
          description={`${current.description}${active !== "n8n_workflows" ? ` · ${globalPeriod.startDate} 至 ${globalPeriod.endDate}` : ""}`}
          menuButtonRef={mobileMenuButtonRef}
          titleRef={pageTitleRef}
          mobileOpen={mobileMenu}
          onOpenMobile={() => setMobileMenu(true)}
          actions={<>
            {!isStaffMode && active !== "ai" && <button type="button" className="secondary-button ai-context-button" onClick={askAiAboutCurrentPage} aria-label={`让 AI 分析当前${current.label}页面`}>问当前页面</button>}
            {active !== "n8n_workflows" && active !== "ai" && <div title={`${globalPeriod.startDate} 至 ${globalPeriod.endDate}`} className={`date-selector ${range === "月度" || statPeriodPickerOpen ? "date-selector-expanded" : ""}`}>
              <span>统计周期</span>
              <SearchableSelect value={statPeriodPickerOpen ? "自定义" : range} onChange={(value) => selectRange(value as SalesRangeLabel)} ariaLabel="统计周期" searchPlaceholder="搜索统计周期" options={["今日", "昨天", "近7天", "近15天", "近30天", "本月", "月度", "去年同期", "自定义"].map((value) => ({ value, label: value }))} />
              {range === "月度" && !statPeriodPickerOpen && <label className="month-selector"><span>选择月份</span><input type="month" value={selectedMonth} max={customMaxDate.slice(0, 7)} onChange={(event) => updateSelectedMonth(event.target.value)} aria-label="选择统计月份" /></label>}
              {statPeriodPickerOpen && <StatisticalPeriodPicker onCancel={() => setStatPeriodPickerOpen(false)} periodIntent={range === "自定义" ? customIntent : undefined} minDate={customMinDate} maxDate={customMaxDate} startDate={pickerStartDate} endDate={pickerEndDate} onApply={applyCustomPeriod} />}
            </div>}
            <DisplaySettingsControl />
            <div className="shell-account">
              <button ref={accountButtonRef} type="button" className="shell-account-avatar" popoverTarget="shell-account-actions" aria-label="打开账号操作" title="账号操作">{isStaffMode ? (currentUser?.displayName?.slice(0, 1) || "员") : "章"}</button>
              <div id="shell-account-actions" className="shell-account-popover" popover="auto" role="group" aria-label="账号操作">
                {isStaffMode ? (
                  <button type="button" onClick={() => {
                    clearViewCache();
                    void fetch("/api/auth/logout", { method: "POST" }).finally(() => window.location.replace("/staff-login"));
                  }}>退出登录</button>
                ) : (
                  <button type="button" onClick={() => { if (currentUser) clearViewCache(); window.location.assign(currentUser ? "/signout-with-chatgpt?return_to=%2F" : "/signin-with-chatgpt?return_to=%2F"); }}>{currentUser ? "退出登录" : "管理员登录"}</button>
                )}
                <span className="shell-account-version">系统版本 v{packageInfo.version}</span>
              </div>
            </div>
          </>}
        />}
      >
        <div className={`content${isAiChat ? " content-ai-chat" : ""}`}>
          <div className={`module-stage${active === "ai" && activeModuleView === "assistant" ? " module-stage-ai-chat" : ""}${moduleTransitionPending ? " module-stage-pending" : ""}`} aria-busy={moduleTransitionPending}>
            <ModuleErrorBoundary
              resetKey={`${active}:${activeModuleView}:${importSource ?? ""}`}
              onRetry={() => { resetReloadableLazyScope(active); }}
              onOpenDashboard={() => selectModule("dashboard")}
            >
              {!authReady || !shellLocationReady ? (
                <ModuleLoadingState title="正在打开目标工作区">正在读取当前页面位置与登录状态…</ModuleLoadingState>
              ) : isStaffMode && !isStaffRouteAllowed ? (
                <section className="panel" role="alert" style={{ maxWidth: 480, margin: "72px auto", padding: 28, textAlign: "center" }}>
                  <h2 style={{ margin: "0 0 8px", fontSize: 18 }}>没有权限</h2>
                  <p style={{ margin: "0 0 18px", color: "var(--color-text-secondary)" }}>当前账号未获授权访问此页面，如需开通请联系管理员。</p>
                  {currentUser?.pages?.length ? (
                    <button
                      type="button"
                      className="primary-button"
                      onClick={() => {
                        const target = defaultRouteForPages(currentUser.pages!);
                        if (target) selectModule(target.module, undefined, target.view);
                      }}
                    >
                      返回已授权页面
                    </button>
                  ) : null}
                </section>
              ) : (
                <Suspense fallback={<ModuleLoadingState title={`正在加载${current.label}`}>正在按需载入当前业务工作区…</ModuleLoadingState>}>
                  <AiPageContextProvider module={active} view={activeModuleView} publish={publishAiDetails}><View range={range} onShopDrill={drillShop} onShopReturn={returnShop} shopContext={shopContext} onShopContextChange={changeShopContext} periodKind={range === "自定义" && customIntent ? customIntent : undefined} overview={overview} onOverviewChange={changeOverview} customStartDate={globalPeriod.startDate} customEndDate={globalPeriod.endDate} importSource={importSource ?? undefined} moduleView={activeModuleView} onNavigate={selectModule} salesChannelIntent={salesChannelIntent} importQueueIntent={importQueueIntent} onAskAi={askAiWithContext} aiContextPrompt={aiContextPrompt} aiPageContext={aiPageContext} onModuleViewChange={selectModuleView} onApplyPeriod={applyCustomPeriod} currentUser={currentUser} authReady={authReady} /></AiPageContextProvider>
                </Suspense>
              )}
            </ModuleErrorBoundary>
          </div>
          {!isStaffMode && currentUser && shellLocationReady ? <AiWorkspaceHost
            key={JSON.stringify([currentUser.email, currentUser.role, currentUser.scopeRestricted])}
            currentUser={currentUser} module={active} context={currentAiContext}
            handoffContext={aiHandoffContext}
            contextError={aiContextError}
            open={aiPanelOpen} fullPage={active === "ai" && activeModuleView === "assistant"}
            onClose={closeAiPanel} prompt={aiContextPrompt} promptModule={aiPageContext?.module} promptId={aiPromptId}
            onAiViewChange={selectModuleView}
            requestedMode={requestedAiMode?.owner === currentUser.email ? requestedAiMode : null}
            onOpenFullWorkspace={(targetMode) => {
              const mode: "chat" | "agent" = targetMode === "agent" ? "agent" : "chat";
              if (active !== "ai") {
                setAiHandoffContext(currentAiContext);
                if (aiContextPrompt && aiPageContext?.module === active) {
                  setAiPageContext({ ...currentAiContext, module: "ai" });
                }
              }
              if (currentUser?.email) {
                try { localStorage.setItem(`ai-conversation-mode:${currentUser.email}`, mode); } catch { /* ignore */ }
                setRequestedAiMode(prev => ({ mode, nonce: (prev?.nonce ?? 0) + 1, owner: currentUser.email }));
              }
              closeAiPanel();
              selectModule("ai", undefined, "assistant");
            }}
          /> : isAiChat && (
            !authReady || !shellLocationReady ? (
              <ModuleLoadingState title="正在打开 AI 对话">正在校验登录状态与会话工作区…</ModuleLoadingState>
            ) : (
              <section className="panel" role="status" style={{ maxWidth: 460, margin: "72px auto", padding: 28, textAlign: "center" }}>
                <h2 style={{ margin: "0 0 8px", fontSize: 18 }}>请先登录以使用 AI 对话</h2>
                <p style={{ margin: "0 0 18px", color: "var(--color-text-secondary)" }}>当前未检测到有效登录会话，登录后即可恢复历史对话与智能体任务。</p>
                <button
                  type="button"
                  className="primary-button"
                  onClick={() => { window.location.assign("/signin-with-chatgpt?return_to=%2F%3Fmodule%3Dai%26view%3Dassistant"); }}
                >
                  管理员登录
                </button>
              </section>
            )
          )}
          {!isAiChat && <footer className="page-footer"><span>智能管理系统 · 业务数据中心</span><span>销售分析以最近成功导入批次为准</span></footer>}
        </div>
      </AppShell>

      <TableColumnFilters />

      {!isStaffMode && searchOpen && <GlobalSearchLoadBoundary resetKey={globalSearchLoadVersion} onRetry={retryGlobalSearchDialog} onClose={closeGlobalSearch} returnFocusRef={accountButtonRef}>
        <Suspense fallback={<GlobalSearchLoadingDialog onClose={closeGlobalSearch} returnFocusRef={accountButtonRef} />}>
        <GlobalSearchDialogView
          open={searchOpen}
          query={globalSearchQuery}
          result={globalSearchResult}
          loading={globalSearchLoading}
          error={globalSearchError}
          loadingGroup={globalSearchLoadingGroup}
          loadMoreError={globalSearchGroupError}
          onQueryChange={updateGlobalSearchQuery}
          onClose={closeGlobalSearch}
          returnFocusRef={accountButtonRef}
          onSelectItem={(item) => void selectGlobalSearchItem(item)}
          onSelectQuickModule={(module) => {
            if (!isModuleKey(module)) return;
            selectModule(module);
            closeGlobalSearch();
          }}
          onLoadMoreGroup={(groupKey, nextPage) => void loadMoreGlobalSearchGroup(groupKey, nextPage)}
        />
        </Suspense>
      </GlobalSearchLoadBoundary>}
    </>
  );
}
