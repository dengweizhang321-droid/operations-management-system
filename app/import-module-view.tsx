"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ImportSourceKey, ModuleViewKey } from "./shell/navigation-catalog";
import type { QueueJumpTarget } from "./import-chain-rules-view";
import ImportAutomationQueueView from "./import-automation-queue-view";
import ImportRunRecordsView from "./import-run-records-view";
import "./import-monitor.css";
import CustomerServiceImportCard from "./customer-service-import-card";
import JdLogisticsView from "./jd-logistics-view";
import TmallWarehouseView from "./tmall-warehouse-view";
import { canonicalizeJdLogisticsLocation, readJdLogisticsLocation } from "@/lib/inventory/jd-logistics-contract";
import {
  type CurrentUser,
  type FinanceRemovedScope,
  type UnifiedImportResponse,
  type ImportFeedback,
  DIRECT_IMPORT_FILE_SIZE,
  MAX_IMPORT_FILE_SIZE,
  SALES_UPLOAD_CHUNK_SIZE,
  MAX_INVENTORY_FILE_SIZE,
  DIRECT_INVENTORY_FILE_SIZE,
  INVENTORY_UPLOAD_CHUNK_SIZE,
  MAX_FINANCE_FILE_SIZE,
  MAX_JD_SKU_FILE_SIZE,
  MAX_TMALL_PRODUCT_ASSET_FILE_SIZE,
  TMALL_PRODUCT_ASSET_CHUNK_SIZE,
  formatCount,
  formatFileSize,
  addIsoDays,
  shanghaiIsoToday,
  issueText,
} from "./module-view-shared";

type ImportTab = ModuleViewKey<"import">;
type ImportShopOption = { storeKey: string; shopName: string; label: string };
type ImportShopCatalog = { jd: ImportShopOption[]; tmall: ImportShopOption[] };

// 不含任何本机路径；仅在 /api/netshop/import/shops 暂不可用时作为受控启用店铺兜底
const FALLBACK_IMPORT_SHOPS: ImportShopCatalog = {
  jd: [
    { storeKey: "jd-yiyong-director", shopName: "志高商用设备旗舰店", label: "志高商用设备旗舰店" },
    { storeKey: "jd-chudian-weizhang", shopName: "志高商用厨电旗舰店", label: "志高商用厨电旗舰店" },
    { storeKey: "jd-maidehao-operator1", shopName: "志高切肉机旗舰店", label: "志高切肉机旗舰店" },
    { storeKey: "jd-cuizhiwang-dengweizhang", shopName: "志高商用洗碗机旗舰店", label: "志高商用洗碗机旗舰店" },
  ],
  tmall: [
    { storeKey: "tmall-yijiu", shopName: "天猫-志高亿玖专卖店", label: "志高亿玖专卖店" },
    { storeKey: "tmall-lili", shopName: "天猫-志高丽力专卖店", label: "志高丽力专卖店" },
    { storeKey: "tmall-tuofeng", shopName: "天猫-志高拓丰专卖店", label: "志高拓丰专卖店" },
    { storeKey: "tmall-yiyong", shopName: "天猫-志高亿用专卖店", label: "志高亿用专卖店" },
    { storeKey: "tmall-cuizhiwang", shopName: "天猫-志高炊之王专卖店", label: "志高炊之王专卖店" },
    { storeKey: "tmall-masitu", shopName: "天猫-志高马思图专卖店", label: "志高马思图专卖店" },
  ],
};

function sanitizeShopOptions(raw: unknown): ImportShopOption[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  const items: ImportShopOption[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const candidate = entry as Record<string, unknown>;
    const shopName = typeof candidate.shopName === "string" ? candidate.shopName.trim() : "";
    if (!shopName || seen.has(shopName)) continue;
    seen.add(shopName);
    const storeKey = typeof candidate.storeKey === "string" && candidate.storeKey.trim() ? candidate.storeKey.trim() : shopName;
    const label = typeof candidate.label === "string" && candidate.label.trim() ? candidate.label.trim() : shopName;
    items.push({ storeKey, shopName, label });
  }
  return items;
}

const financeScopeLabels: Record<string, string> = { shop: "店铺", group: "组汇总", business: "事业部合计" };

/** 每个月份、每类主体一行，例如“2026-11 少了店铺：甲、乙”。 */
function removedScopeLines(scopes: FinanceRemovedScope[]) {
  const order = Object.keys(financeScopeLabels);
  return [...new Set(scopes.map((scope) => scope.month))].sort().flatMap((month) => {
    const inMonth = scopes.filter((scope) => scope.month === month);
    return [...new Set(inMonth.map((scope) => scope.scopeType))]
      .sort((left, right) => order.indexOf(left) - order.indexOf(right))
      .map((type) => `${month} 少了${financeScopeLabels[type] ?? "范围"}：${inMonth.filter((scope) => scope.scopeType === type).map((scope) => scope.scopeName).join("、")}`);
  });
}

export default function ImportView({
  importSource,
  currentUser,
  moduleView,
  onModuleViewChange,
  queueIntent,
  onOpenAutomationCenter,
}: {
  importSource?: ImportSourceKey;
  currentUser: CurrentUser | null;
  moduleView: ImportTab;
  onModuleViewChange: (view: ImportTab) => void;
  queueIntent?: { id: number; target?: QueueJumpTarget | null } | null;
  onOpenAutomationCenter?: () => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const activeSection = moduleView;
  const [logisticsImport, setLogisticsImport] = useState(() => typeof window !== "undefined" && readJdLogisticsLocation(window.location.href).workspace === "import");
  const [tmallImport, setTmallImport] = useState(() => typeof window !== "undefined" && new URL(window.location.href).searchParams.get("tmImport") === "warehouse");
  const [queueHistory, setQueueHistory] = useState(() => Boolean(queueIntent));
  const [queueFocus, setQueueFocus] = useState<QueueJumpTarget | null>(() => queueIntent?.target ?? null);
  useEffect(() => {
    if (!queueIntent) return;
    setLogisticsImport(false);
    setTmallImport(false);
    setQueueHistory(true);
    setQueueFocus(queueIntent.target ? { ...queueIntent.target } : null);
  }, [queueIntent]);
  useEffect(() => {
    const restore = () => {
      const canonical = canonicalizeJdLogisticsLocation(window.location.href);
      const location = readJdLogisticsLocation(canonical);
      if (location.workspace === "import" && location.importView !== activeSection) { window.location.replace(canonical); return; }
      if (canonical !== `${window.location.pathname}${window.location.search}${window.location.hash}`) window.history.replaceState(window.history.state, "", canonical);
      setLogisticsImport(location.workspace === "import");
      setTmallImport(new URL(window.location.href).searchParams.get("tmImport") === "warehouse");
    };
    restore(); window.addEventListener("popstate", restore); return () => window.removeEventListener("popstate", restore);
  }, [activeSection]);
  const changeImportSection = (next: ImportTab) => {
    if (next === activeSection) return;
    onModuleViewChange(next);
    const url = new URL(window.location.href); url.searchParams.set("jdPage", "1");
    if (next === "files") { setQueueHistory(false); }
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  };
  const selectLogistics = (selected: boolean) => {
    if (selected === logisticsImport && !tmallImport && !queueHistory) return;
    const url = new URL(window.location.href); url.searchParams.set("jdPage", "1");
    if (selected) url.searchParams.set("jdImport", "logistics"); else url.searchParams.delete("jdImport");
    url.searchParams.delete("tmImport");
    window.history.pushState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`); setLogisticsImport(selected); setTmallImport(false); setQueueHistory(false);
  };
  const selectTmall = () => {
    const url = new URL(window.location.href); url.searchParams.delete("jdImport"); url.searchParams.set("tmImport", "warehouse"); url.searchParams.delete("tmPage");
    window.history.pushState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`); setLogisticsImport(false); setTmallImport(true); setQueueHistory(false);
  };
  const selectQueueHistory = (target?: QueueJumpTarget) => {
    const url = new URL(window.location.href); url.searchParams.delete("jdImport"); url.searchParams.delete("tmImport");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    setLogisticsImport(false); setTmallImport(false); setQueueHistory(true);
    setQueueFocus(target ? { ...target } : null);
    if (activeSection !== "history") onModuleViewChange("history");
  };
  const canImport = currentUser?.role === "admin";
  const isScopeRestrictedAdmin = canImport && Boolean(currentUser?.scopeRestricted);
  const canLoadImportShops = canImport && !currentUser?.scopeRestricted;
  const shopCatalogLoadedRef = useRef(false);
  const [selectedSource, setSelectedSource] = useState<ImportSourceKey>(() => importSource ?? "sales");
  const [snapshotDate, setSnapshotDate] = useState(shanghaiIsoToday);
  const [dailyStartDate, setDailyStartDate] = useState(() => addIsoDays(shanghaiIsoToday(), -1));
  const [dailyEndDate, setDailyEndDate] = useState(() => addIsoDays(shanghaiIsoToday(), -1));
  const [selectedShopName, setSelectedShopName] = useState<string>("");
  const [shopCatalog, setShopCatalog] = useState<ImportShopCatalog>({ jd: [], tmall: [] });
  const [shopCatalogLoading, setShopCatalogLoading] = useState(false);
  const [shopCatalogNotice, setShopCatalogNotice] = useState("");
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [dragging, setDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [uploadStage, setUploadStage] = useState("");
  const [feedback, setFeedback] = useState<ImportFeedback | null>(null);
  const [historyVersion, setHistoryVersion] = useState(0);
  const loadHistory = useCallback(async () => setHistoryVersion((value) => value + 1), []);

  useEffect(() => {
    if (!importSource) return;
    setSelectedSource(importSource);
    setSelectedShopName("");
    setSelectedFile(null);
    setFeedback(null);
    if (importSource === "tmall_product_master") setSnapshotDate(addIsoDays(shanghaiIsoToday(), -1));
    if (importSource === "tmall_product_assets") setSnapshotDate(shanghaiIsoToday());
  }, [importSource]);

  useEffect(() => {
    if (canImport) return;
    setSelectedFile(null);
    setDragging(false);
  }, [canImport]);

  const sourceOptions: Array<{
    key: ImportSourceKey;
    icon: string;
    label: string;
    report: string;
    directEndpoint: string;
    chunkEndpoint: string;
    directFileSize: number;
    maxFileSize: number;
    chunkSize: number;
    needsSnapshotDate: boolean;
    extensions: string[];
    accept: string;
    systemLabel: string;
    formSource?: string;
    platform?: "京东" | "天猫";
    needsShopSelection?: boolean;
    includeSnapshotDate?: boolean;
    expectedDataset?: "sku_daily" | "spu_daily";
    needsDailyRange?: boolean;
    isCustomerService?: boolean;
  }> = [
    { key: "sales", icon: "销", label: "销售明细", report: "销售单明细账", directEndpoint: "/api/imports/sales", chunkEndpoint: "/api/imports/sales/chunks", directFileSize: DIRECT_IMPORT_FILE_SIZE, maxFileSize: MAX_IMPORT_FILE_SIZE, chunkSize: SALES_UPLOAD_CHUNK_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "吉客云 ERP", needsDailyRange: true },
    { key: "inventory", icon: "库", label: "分仓库存", report: "分仓库存快照", directEndpoint: "/api/imports/inventory", chunkEndpoint: "/api/imports/inventory/chunks", directFileSize: DIRECT_INVENTORY_FILE_SIZE, maxFileSize: MAX_INVENTORY_FILE_SIZE, chunkSize: INVENTORY_UPLOAD_CHUNK_SIZE, needsSnapshotDate: true, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "吉客云 ERP" },
    { key: "products", icon: "品", label: "货品主数据", report: "货品资料", directEndpoint: "/api/imports/erp", chunkEndpoint: "/api/imports/erp/chunks", directFileSize: DIRECT_IMPORT_FILE_SIZE, maxFileSize: MAX_INVENTORY_FILE_SIZE, chunkSize: INVENTORY_UPLOAD_CHUNK_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "吉客云 ERP" },
    { key: "sku_shipping_rates", icon: "费", label: "SKU 快递费率", report: "年度利润表 · SKU累计", directEndpoint: "/api/imports/product-shipping-rates", chunkEndpoint: "/api/imports/product-shipping-rates/chunks", directFileSize: DIRECT_IMPORT_FILE_SIZE, maxFileSize: MAX_INVENTORY_FILE_SIZE, chunkSize: INVENTORY_UPLOAD_CHUNK_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "商品经营" },
    { key: "inventory_age", icon: "龄", label: "库龄", report: "库龄分析表", directEndpoint: "/api/imports/erp", chunkEndpoint: "/api/imports/erp/chunks", directFileSize: DIRECT_IMPORT_FILE_SIZE, maxFileSize: MAX_INVENTORY_FILE_SIZE, chunkSize: INVENTORY_UPLOAD_CHUNK_SIZE, needsSnapshotDate: true, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "吉客云 ERP" },
    { key: "combos", icon: "组", label: "组合装", report: "组合装及子件", directEndpoint: "/api/imports/erp", chunkEndpoint: "/api/imports/erp/chunks", directFileSize: DIRECT_IMPORT_FILE_SIZE, maxFileSize: MAX_INVENTORY_FILE_SIZE, chunkSize: INVENTORY_UPLOAD_CHUNK_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "吉客云 ERP" },
    { key: "finance", icon: "财", label: "月度财报", report: "志高事业部销售财报", directEndpoint: "/api/imports/finance", chunkEndpoint: "", directFileSize: MAX_FINANCE_FILE_SIZE, maxFileSize: MAX_FINANCE_FILE_SIZE, chunkSize: MAX_FINANCE_FILE_SIZE, needsSnapshotDate: false, extensions: [".xls", ".xlsx"], accept: ".xls,.xlsx,application/vnd.ms-excel,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "月度财报" },
    { key: "customer_service", icon: "服", label: "客服会话", report: "会话记录与聊天记录关联", directEndpoint: "/api/customer-service/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".xlsx", ".log"], accept: ".xlsx,.log,.txt", systemLabel: "客服系统", isCustomerService: true },
    { key: "jd_sku", icon: "京", label: "京东商品 SKU", report: "店铺后台 SKU 导出", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "京东店铺", formSource: "jd_product_master", platform: "京东", needsShopSelection: true, includeSnapshotDate: true },
    { key: "jd_sku_daily", icon: "日", label: "京东商品 SKU 日数据", report: "商品明细 SKU 分天下载", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "京东商智", formSource: "jd_sku_daily", platform: "京东", needsShopSelection: true, expectedDataset: "sku_daily", needsDailyRange: true },
    { key: "jd_spu_daily", icon: "日", label: "京东商品 SPU 日数据", report: "商品明细 SPU 分天下载", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "京东商智", formSource: "jd_sku_daily", platform: "京东", needsShopSelection: true, expectedDataset: "spu_daily", needsDailyRange: true },
    { key: "jd_sku_images", icon: "图", label: "京东 SKU 主图", report: "亿美/商品主图导出", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".xlsx", ".csv"], accept: ".xlsx,.csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv", systemLabel: "京东 SKU 主图", formSource: "jd_yimei_sku", platform: "京东", needsShopSelection: true },
    { key: "tmall_product_master", icon: "猫", label: "天猫店铺货品", report: "店铺商品发布模板（SKU）", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: true, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "天猫店铺", formSource: "tmall_product_master", platform: "天猫", needsShopSelection: true },
    { key: "tmall_product_assets", icon: "图", label: "天猫 SPU 商品图", report: "店透视商品下载（内嵌主图与 SPU 链接）", directEndpoint: "/api/netshop/import", chunkEndpoint: "/api/netshop/import/chunks", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_TMALL_PRODUCT_ASSET_FILE_SIZE, chunkSize: TMALL_PRODUCT_ASSET_CHUNK_SIZE, needsSnapshotDate: true, extensions: [".xlsx"], accept: ".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", systemLabel: "天猫店透视", formSource: "tmall_product_assets", platform: "天猫", needsShopSelection: true },
    { key: "tmall_product_daily", icon: "参", label: "天猫商品日数据", report: "生意参谋商品全部明细", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".xls"], accept: ".xls,application/vnd.ms-excel", systemLabel: "生意参谋", formSource: "tmall_product_daily", platform: "天猫", needsShopSelection: true, needsDailyRange: true },
    { key: "tmall_promotion", icon: "推", label: "天猫推广日数据", report: "推广商品报表 ZIP", directEndpoint: "/api/netshop/import", chunkEndpoint: "", directFileSize: MAX_JD_SKU_FILE_SIZE, maxFileSize: MAX_JD_SKU_FILE_SIZE, chunkSize: MAX_JD_SKU_FILE_SIZE, needsSnapshotDate: false, extensions: [".zip"], accept: ".zip,application/zip", systemLabel: "天猫推广", formSource: "tmall_promotion", platform: "天猫", needsShopSelection: true, needsDailyRange: true },
  ];
  const activeSource = sourceOptions.find((item) => item.key === selectedSource)!;
  const activeShopOptions: ImportShopOption[] = !canLoadImportShops
    ? []
    : activeSource.platform === "京东"
      ? shopCatalog.jd
      : activeSource.platform === "天猫"
        ? shopCatalog.tmall
        : [];
  const selectedShopOption = activeSource.needsShopSelection
    ? activeShopOptions.find((shop) => shop.shopName === selectedShopName) ?? null
    : null;
  const activeShopName = selectedShopOption?.shopName ?? "";
  const selectedShopLabel = selectedShopOption?.label ?? "";

  useEffect(() => {
    if (!canLoadImportShops) {
      shopCatalogLoadedRef.current = false;
      setSelectedShopName("");
      setShopCatalog({ jd: [], tmall: [] });
      setShopCatalogLoading(false);
      setShopCatalogNotice("");
      return;
    }
    if (activeSection !== "files" || !activeSource.needsShopSelection || shopCatalogLoadedRef.current) {
      return;
    }
    const controller = new AbortController();
    setShopCatalogLoading(true);
    setShopCatalogNotice("");
    void (async () => {
      try {
        const response = await fetch("/api/netshop/import/shops", { cache: "no-store", signal: controller.signal });
        const payload = await response.json().catch(() => null) as { jd?: unknown; tmall?: unknown; message?: string; error?: string } | null;
        if (response.status === 401 || response.status === 403) {
          if (controller.signal.aborted) return;
          shopCatalogLoadedRef.current = true;
          setSelectedShopName("");
          setShopCatalog({ jd: [], tmall: [] });
          setShopCatalogNotice(
            response.status === 401
              ? "登录状态已失效，请重新登录后再加载店铺清单。"
              : "当前账号无权读取店铺清单，请确认管理员权限与数据范围。",
          );
          return;
        }
        if (!response.ok || !payload) {
          throw new Error(payload?.message || payload?.error || `店铺清单读取失败（${response.status}）`);
        }
        const jd = sanitizeShopOptions(payload.jd);
        const tmall = sanitizeShopOptions(payload.tmall);
        if (jd.length === 0 && tmall.length === 0) {
          throw new Error("店铺清单为空");
        }
        if (controller.signal.aborted) return;
        shopCatalogLoadedRef.current = true;
        setShopCatalog({
          jd: jd.length > 0 ? jd : FALLBACK_IMPORT_SHOPS.jd,
          tmall: tmall.length > 0 ? tmall : FALLBACK_IMPORT_SHOPS.tmall,
        });
        setShopCatalogNotice(
          jd.length === 0 || tmall.length === 0
            ? "部分平台店铺列表返回为空，已补充内置启用店铺清单，请核对目标店铺。"
            : "",
        );
      } catch (requestError) {
        if (controller.signal.aborted) return;
        // 瞬时网络异常或 5xx 允许下次切换来源时重新尝试拉取最新配置
        setShopCatalog(FALLBACK_IMPORT_SHOPS);
        setShopCatalogNotice(
          `${requestError instanceof Error ? requestError.message : "店铺列表接口暂不可用"}，已回退为内置启用店铺清单，请核对目标店铺后再导入。`,
        );
      } finally {
        if (!controller.signal.aborted) setShopCatalogLoading(false);
      }
    })();
    return () => {
      controller.abort();
      setShopCatalogLoading(false);
    };
  }, [canLoadImportShops, activeSection, activeSource.needsShopSelection]);

  const acceptFile = useCallback((candidate?: File) => {
    setDragging(false);
    if (!candidate || !canImport) return;
    if (!activeSource.extensions.some((extension) => candidate.name.toLowerCase().endsWith(extension))) {
      setSelectedFile(null);
      setFeedback({
        tone: "error",
        title: "文件格式不支持",
        message: `请选择${activeSource.systemLabel}的 ${activeSource.extensions.join(" / ")} ${activeSource.report}。`,
        details: [],
      });
      return;
    }
    if (candidate.size > activeSource.maxFileSize) {
      setSelectedFile(null);
      setFeedback({
        tone: "error",
        title: `文件超过 ${formatFileSize(activeSource.maxFileSize)}`,
        message: `当前文件为 ${formatFileSize(candidate.size)}，超过${activeSource.label}单文件限制。`,
        details: [],
      });
      return;
    }
    setSelectedFile(candidate);
    setFeedback(null);
  }, [activeSource.extensions, activeSource.label, activeSource.maxFileSize, activeSource.report, activeSource.systemLabel, canImport]);

  const showImportResult = (payload: UnifiedImportResponse | null, responseStatus: number, removalConfirmed: boolean) => {
    const warnings = payload?.warnings ?? payload?.batch?.warnings ?? [];
    const errors = payload?.errors ?? [];
    if (payload?.code === "finance_scope_removal_unconfirmed" && payload.confirmRemovalToken && payload.removedScopes?.length && selectedFile) {
      setFeedback({
        tone: "warning",
        title: removalConfirmed ? "要删掉的内容变了，请重新确认，尚未导入" : "这份财报比系统里已有的数据少，尚未导入",
        message: removalConfirmed
          ? "在您确认之前，系统里这个月的数据发生了变化。下面是最新的名单。"
          : "财报按整月覆盖，继续导入会删掉下面这些数据。请先核对是不是传错了文件，或漏了工作表。",
        details: removedScopeLines(payload.removedScopes),
        confirmRemoval: { file: selectedFile, token: payload.confirmRemovalToken },
      });
      return false;
    }
    if (payload?.code === "sales_scope_removal_unconfirmed" && payload.confirmRemovalToken && payload.removedLines?.length && selectedFile) {
      setFeedback({
        tone: "warning",
        title: removalConfirmed ? "要删掉的内容变了，请重新确认，尚未导入" : "这份文件比系统里已有的数据少，尚未导入",
        message: removalConfirmed
          ? "在您确认之前，系统里这段日期的数据发生了变化。下面是最新的名单。"
          : `导入会替换 ${dailyStartDate} 至 ${dailyEndDate} 的全部销售数据，继续导入会删掉下面这些。请先核对日期范围选得对不对，或文件有没有导全。`,
        details: payload.removedLines,
        confirmRemoval: { file: selectedFile, token: payload.confirmRemovalToken, range: `${dailyStartDate}~${dailyEndDate}` },
      });
      return false;
    }
    if (!payload?.ok || payload.status === "rejected" || (activeSource.expectedDataset && (payload.batch as { dataset?: string } | undefined)?.dataset !== activeSource.expectedDataset)) {
      setFeedback({
        tone: "error",
        title: "导入未完成",
        message: payload?.message || `文件校验或导入失败（${responseStatus}）`,
        details: errors.slice(0, 8).map(issueText),
      });
      return false;
    }
    if (removalConfirmed && selectedSource === "sales" && payload.status === "imported") {
      const warningCount = payload.batch?.warningCount ?? warnings.length;
      setFeedback({
        tone: warningCount ? "warning" : "success",
        title: warningCount ? `导入完成，含 ${warningCount} 条提示` : "导入完成",
        message: `已按确认替换 ${dailyStartDate} 至 ${dailyEndDate} 的数据，成功写入 ${formatCount(payload.batch?.rowCount)} 行${activeSource.label}数据${payload.deletedRowCount === undefined ? "" : `，删掉旧数据 ${formatCount(payload.deletedRowCount)} 行`}。`,
        details: warnings.slice(0, 8).map(issueText),
      });
    } else if (removalConfirmed && payload.status === "imported") {
      const warningCount = payload.batch?.warningCount ?? warnings.length;
      setFeedback({
        tone: warningCount ? "warning" : "success",
        title: warningCount ? `导入完成，含 ${warningCount} 条提示` : "导入完成",
        message: `已按确认覆盖 ${(payload.importedMonths ?? []).join("、")}，成功写入 ${formatCount(payload.batch?.insertedCount)} 行${activeSource.label}数据。`,
        details: warnings.slice(0, 8).map(issueText),
      });
    } else if (payload.status === "duplicate") {
      setFeedback({
        tone: "duplicate",
        title: "业务内容完全一致",
        message: payload.message || `全部标准化资料与当前${activeSource.label}数据一致，系统没有重复写入。`,
        details: warnings.slice(0, 8).map(issueText),
      });
    } else if (warnings.length || (payload.batch?.warningCount ?? 0) > 0) {
      setFeedback({
        tone: "warning",
        title: `导入完成，含 ${payload.batch?.warningCount ?? warnings.length} 条提示`,
        message: payload.message || `成功写入 ${formatCount(payload.batch?.insertedCount)} 行${activeSource.label}数据。`,
        details: warnings.slice(0, 8).map(issueText),
      });
    } else {
      setFeedback({
        tone: "success",
        title: `${activeSource.label}导入成功`,
        message: payload.message || `成功写入 ${formatCount(payload.batch?.insertedCount)} 行，相关分析已更新。`,
        details: [
          ...((payload.batch?.excludedCount ?? 0) > 0 ? [`已剔除刷刷仓 ${formatCount(payload.batch?.excludedCount)} 行`] : []),
          ...(payload.verification?.verified ? [`落库回查 ${formatCount(payload.verification.readbackRowCount)} 行 · ${payload.verification.dateMin ?? payload.batch?.snapshotDate ?? "快照"}${payload.verification.dateMax && payload.verification.dateMax !== payload.verification.dateMin ? ` 至 ${payload.verification.dateMax}` : ""}`] : []),
        ],
      });
    }
    return true;
  };

  const importChunkedFile = async (file: File, confirmRemovalToken?: string): Promise<{ payload: UnifiedImportResponse | null; status: number }> => {
    const chunkCount = Math.ceil(file.size / activeSource.chunkSize);
    const fingerprint = `${selectedSource}-v1:${file.name}:${file.size}:${file.lastModified}:${activeSource.chunkSize}`;
    setUploadStage("正在检查可续传的上传进度…");
    const initResponse = await fetch(activeSource.chunkEndpoint, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        action: "init",
        source: activeSource.formSource ?? selectedSource,
        ...(activeSource.platform ? { platform: activeSource.platform } : {}),
        ...(activeShopName ? { shopName: activeShopName } : {}),
        fileName: file.name,
        fileSizeBytes: file.size,
        chunkCount,
        fingerprint,
        ...((activeSource.needsSnapshotDate || activeSource.includeSnapshotDate)
          ? { snapshotDate: activeSource.includeSnapshotDate ? shanghaiIsoToday() : snapshotDate }
          : {}),
        ...(activeSource.needsDailyRange ? { expectedStartDate: dailyStartDate, expectedEndDate: dailyEndDate } : {}),
      }),
    });
    const initPayload = await initResponse.json().catch(() => null) as UnifiedImportResponse | null;
    if (!initResponse.ok || !initPayload?.ok || !initPayload.upload) {
      throw new Error(initPayload?.message || "无法创建分片上传任务");
    }
    const uploaded = new Set(initPayload.upload.receivedChunkIndexes);
    let uploadedBytes = 0;
    for (const index of uploaded) {
      const start = index * activeSource.chunkSize;
      uploadedBytes += Math.min(activeSource.chunkSize, file.size - start);
    }
    setUploadProgress(Math.round((uploadedBytes / file.size) * 100));

    for (let index = 0; index < chunkCount; index += 1) {
      if (uploaded.has(index)) continue;
      const start = index * activeSource.chunkSize;
      const part = file.slice(start, Math.min(start + activeSource.chunkSize, file.size));
      setUploadStage(`正在上传第 ${index + 1}/${chunkCount} 个分片…`);
      const partResponse = await fetch(activeSource.chunkEndpoint, {
        method: "PUT",
        headers: { "x-upload-id": initPayload.upload.id, "x-chunk-index": String(index), "content-type": "application/octet-stream" },
        body: part,
      });
      const partPayload = await partResponse.json().catch(() => null) as UnifiedImportResponse | null;
      if (!partResponse.ok || !partPayload?.ok) throw new Error(partPayload?.message || `第 ${index + 1} 个分片上传失败`);
      uploadedBytes += part.size;
      setUploadProgress(Math.min(99, Math.round((uploadedBytes / file.size) * 100)));
    }

    setUploadProgress(100);
    setUploadStage(`分片已上传，正在合并并校验${activeSource.label}…`);
    const completeResponse = await fetch(activeSource.chunkEndpoint, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ action: "complete", source: activeSource.formSource ?? selectedSource, uploadId: initPayload.upload.id, ...(activeSource.platform ? { platform: activeSource.platform } : {}), ...(activeShopName ? { shopName: activeShopName } : {}), ...((activeSource.needsSnapshotDate || activeSource.includeSnapshotDate) ? { snapshotDate: activeSource.includeSnapshotDate ? shanghaiIsoToday() : snapshotDate } : {}), ...(activeSource.needsDailyRange ? { expectedStartDate: dailyStartDate, expectedEndDate: dailyEndDate } : {}), ...(selectedSource === "sales" ? { checkRemoval: true, ...(confirmRemovalToken ? { confirmRemovalToken } : {}) } : {}) }),
    });
    return {
      payload: await completeResponse.json().catch(() => null) as UnifiedImportResponse | null,
      status: completeResponse.status,
    };
  };

  const cancelRemoval = () => setFeedback({ tone: "warning", title: "已取消，系统数据没有变化", message: selectedSource === "sales" ? "可以重新选择正确的文件或日期范围后再导入。" : "可以重新选择正确的文件后再导入。", details: [] });
  const dropRemovalConfirmation = () => setFeedback((current) => current?.confirmRemoval ? null : current);

  const importFile = async (confirmRemovalToken?: string) => {
    if (!canImport) {
      setFeedback({ tone: "error", title: "当前账号为只读模式", message: "仅管理员可以上传和导入业务数据。", details: [] });
      return;
    }
    if (!selectedFile || uploading) return;
    if (activeSource.needsShopSelection && isScopeRestrictedAdmin) {
      setFeedback({
        tone: "error",
        title: "受限范围账号不支持跨店手工补数",
        message: "当前受限范围账号不支持跨店手工补数，请联系无范围限制管理员操作。",
        details: [],
      });
      return;
    }
    if (activeSource.needsShopSelection && !activeShopName) {
      setFeedback({
        tone: "error",
        title: "请先选择目标店铺",
        message: `导入${activeSource.label}前，必须先显式选择目标${activeSource.platform ?? ""}店铺。`,
        details: [],
      });
      return;
    }
    if (activeSource.needsSnapshotDate && !/^\d{4}-\d{2}-\d{2}$/.test(snapshotDate)) {
      setFeedback({ tone: "error", title: "请选择快照日期", message: `${activeSource.label}必须指定有效的数据快照日期。`, details: [] });
      return;
    }
    if (activeSource.needsDailyRange && (!/^\d{4}-\d{2}-\d{2}$/.test(dailyStartDate) || !/^\d{4}-\d{2}-\d{2}$/.test(dailyEndDate) || dailyStartDate > dailyEndDate)) {
      setFeedback({ tone: "error", title: "请选择有效业务日期区间", message: "该范围用于精确替换本次报表覆盖的数据，不要求每个自然日都有资料。", details: [] });
      return;
    }
    setUploading(true);
    setFeedback(null);
    setUploadProgress(0);
    try {
      let outcome: { payload: UnifiedImportResponse | null; status: number };
      if (selectedFile.size > activeSource.directFileSize) {
        outcome = await importChunkedFile(selectedFile, confirmRemovalToken);
      } else {
        setUploadStage(`正在上传并校验${activeSource.label}…`);
        let response: Response;
        if (selectedSource === "finance") {
          response = await fetch(activeSource.directEndpoint, {
            method: "POST",
            headers: {
              "content-type": "application/octet-stream",
              "x-file-name": encodeURIComponent(selectedFile.name),
              ...(confirmRemovalToken ? { "x-confirm-removal-token": confirmRemovalToken } : {}),
            },
            body: selectedFile,
          });
        } else {
          const formData = new FormData();
          formData.append("file", selectedFile);
          formData.append("source", activeSource.formSource ?? (selectedSource === "sales" ? "jky" : selectedSource));
          if (activeSource.platform) formData.append("platform", activeSource.platform);
          if (activeShopName) formData.append("shopName", activeShopName);
          if (activeSource.expectedDataset) formData.append("expectedDataset", activeSource.expectedDataset);
          if (activeSource.needsDailyRange) {
            formData.append("expectedStartDate", dailyStartDate);
            formData.append("expectedEndDate", dailyEndDate);
          }
          if (selectedSource === "sales") {
            formData.append("checkRemoval", "1");
            if (confirmRemovalToken) formData.append("confirmRemovalToken", confirmRemovalToken);
          }
          if (activeSource.needsSnapshotDate || activeSource.includeSnapshotDate) formData.append("snapshotDate", activeSource.includeSnapshotDate ? shanghaiIsoToday() : snapshotDate);
          response = await fetch(activeSource.directEndpoint, { method: "POST", body: formData });
        }
        outcome = { payload: await response.json().catch(() => null) as UnifiedImportResponse | null, status: response.status };
      }
      if (showImportResult(outcome.payload, outcome.status, Boolean(confirmRemovalToken))) await loadHistory();
    } catch (requestError) {
      setFeedback({
        tone: "error",
        title: "导入请求失败",
        message: requestError instanceof Error ? `${requestError.message}；重新选择同一文件后会自动续传已完成的分片。` : "网络异常，请稍后重试。",
        details: [],
      });
    } finally {
      setUploading(false);
      setUploadStage("");
    }
  };

  const pendingRemoval = feedback?.confirmRemoval?.file === selectedFile ? feedback?.confirmRemoval : undefined;
  const confirmRemoval = selectedSource === "finance" || (selectedSource === "sales" && pendingRemoval?.range === `${dailyStartDate}~${dailyEndDate}`) ? pendingRemoval : undefined;

  return (
    <>
      <div className="subnav" role="tablist" aria-label="数据导入工作区">
        <button type="button" role="tab" aria-selected={activeSection === "files"} className={activeSection === "files" ? "active" : ""} onClick={() => changeImportSection("files")}>文件导入</button>
        <button type="button" role="tab" aria-selected={activeSection === "history"} className={activeSection === "history" ? "active" : ""} onClick={() => changeImportSection("history")}>运行记录</button>
      </div>
      <div className="subnav outlet-subnav" role="tablist" aria-label="数据导入来源">{activeSection === "history" && <button type="button" role="tab" aria-selected={queueHistory} className={queueHistory ? "active" : ""} disabled={uploading} onClick={() => selectQueueHistory()}>任务队列运行记录</button>}<button type="button" role="tab" aria-selected={!logisticsImport && !tmallImport && !queueHistory} className={!logisticsImport && !tmallImport && !queueHistory ? "active" : ""} disabled={uploading} onClick={() => selectLogistics(false)}>业务报表</button><button type="button" role="tab" aria-selected={logisticsImport} className={logisticsImport ? "active" : ""} disabled={uploading} onClick={() => selectLogistics(true)}>京东物流</button><button type="button" role="tab" aria-selected={tmallImport} className={tmallImport ? "active" : ""} disabled={uploading} onClick={selectTmall}>天猫入仓</button></div>
      {logisticsImport && <JdLogisticsView key={`${JSON.stringify(currentUser)}:${activeSection}:logistics`} currentUser={currentUser} fixedTab="batches" presentation={activeSection === "history" ? "records" : "import"} />}
      {tmallImport && <TmallWarehouseView key={`${JSON.stringify(currentUser)}:${activeSection}:tmall`} currentUser={currentUser} presentation={activeSection === "history" ? "batches" : "import"} />}
      {activeSection === "files" && !logisticsImport && !tmallImport && <>
      <section className="import-grid">
        <article className="panel import-panel">
          <span className="eyebrow">第 1 步</span><h2>选择数据类型</h2><p>销售、库存、主数据、京东与天猫网店数据使用同一套批次校验和导入历史。</p>
          <div className="source-grid">{sourceOptions.map((item) => <button type="button" className={item.key === selectedSource ? "selected" : ""} aria-pressed={item.key === selectedSource} key={item.key} onClick={() => { setSelectedSource(item.key); setSelectedShopName(""); if (item.key === "tmall_product_master") setSnapshotDate(addIsoDays(shanghaiIsoToday(), -1)); if (item.key === "tmall_product_assets") setSnapshotDate(shanghaiIsoToday()); setSelectedFile(null); setFeedback(null); setUploadProgress(0); }}><span>{item.icon}</span><strong>{item.label}</strong><small>{item.report}</small></button>)}</div>
        </article>
        <article className="panel import-panel">
          {activeSource.isCustomerService ? <CustomerServiceImportCard canImport={canImport} onCompleted={loadHistory} /> : <>
          <span className="eyebrow">第 2 步</span><h2>上传{activeSource.label}报表</h2><p>支持 {activeSource.extensions.join(" / ")}，单文件最大 {formatFileSize(activeSource.maxFileSize)}；{selectedSource === "sku_shipping_rates" ? "固定读取“SKU累计”，按规格代码发布完整快递费率集合。" : "月度财报按月份自动去重并合并同名科目。"}</p>
          {!canImport && <div className="inventory-feedback" role="note"><span aria-hidden="true">只读</span><div><strong>当前账号仅可查看导入历史</strong><p>文件选择、拖放和正式导入仅向管理员开放。</p></div></div>}
          {activeSource.needsShopSelection && (
            <>
              <label className="import-snapshot-field">
                <span>目标{activeSource.platform}店铺<b style={{ color: "var(--red)", marginLeft: 4 }}>*</b></span>
                <select
                  value={activeShopName}
                  disabled={!canLoadImportShops || uploading}
                  aria-required="true"
                  onChange={(event) => {
                    const nextShop = event.target.value;
                    if (selectedShopName && nextShop !== selectedShopName) setSelectedFile(null);
                    setSelectedShopName(nextShop);
                    setFeedback(null);
                  }}
                >
                  <option value="">{isScopeRestrictedAdmin ? "— 受限范围账号不可选店 —" : `— 请先选择目标${activeSource.platform}店铺 —`}</option>
                  {activeShopOptions.map((shop) => <option value={shop.shopName} key={shop.storeKey}>{shop.label}</option>)}
                </select>
              </label>
              {isScopeRestrictedAdmin && <p style={{ margin: "-6px 0 10px", fontSize: "12px", color: "var(--red)" }} role="alert">当前受限范围账号不支持跨店手工补数，请联系无范围限制管理员操作</p>}
              {!isScopeRestrictedAdmin && shopCatalogLoading && <p style={{ margin: "-6px 0 10px", fontSize: "12px", color: "var(--color-text-muted)" }} role="status">正在加载最新启用{activeSource.platform}店铺清单…</p>}
              {!isScopeRestrictedAdmin && shopCatalogNotice && <p style={{ margin: "-6px 0 10px", fontSize: "12px", color: "var(--orange)" }} role="status">{shopCatalogNotice}</p>}
            </>
          )}
          {activeSource.needsSnapshotDate && <label className="import-snapshot-field"><span>数据快照日期</span><input type="date" value={snapshotDate} max={shanghaiIsoToday()} disabled={!canImport} onChange={(event) => setSnapshotDate(event.target.value)} /></label>}
          {activeSource.needsDailyRange && <div className="import-snapshot-field"><label><span>业务范围起始日期</span><input type="date" value={dailyStartDate} max={dailyEndDate} disabled={!canImport} onChange={(event) => { setDailyStartDate(event.target.value); dropRemovalConfirmation(); }} /></label><label><span>业务范围结束日期</span><input type="date" value={dailyEndDate} min={dailyStartDate} max={addIsoDays(shanghaiIsoToday(), -1)} disabled={!canImport} onChange={(event) => { setDailyEndDate(event.target.value); dropRemovalConfirmation(); }} /></label></div>}
          <input
            ref={inputRef}
            className="file-input-hidden"
            type="file"
            accept={activeSource.accept}
            disabled={!canImport}
            onChange={(event) => {
              acceptFile(event.currentTarget.files?.[0]);
              event.currentTarget.value = "";
            }}
          />
          <button
            type="button"
            className={`dropzone ${selectedFile ? "uploaded" : ""} ${dragging ? "dragging" : ""}`}
            disabled={!canImport}
            onClick={() => { if (canImport) inputRef.current?.click(); }}
            onDragEnter={(event) => { event.preventDefault(); if (canImport) setDragging(true); }}
            onDragOver={(event) => { event.preventDefault(); event.dataTransfer.dropEffect = canImport ? "copy" : "none"; if (canImport) setDragging(true); }}
            onDragLeave={(event) => { event.preventDefault(); if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false); }}
            onDrop={(event) => { event.preventDefault(); if (canImport) acceptFile(event.dataTransfer.files?.[0]); }}
          >
            <span>{selectedFile ? "✓" : "↑"}</span>
            <strong>{selectedFile ? selectedFile.name : `将 ${activeSource.extensions.join(" / ")} 文件拖到此处，或点击选择`}</strong>
            <small>{selectedFile ? `${formatFileSize(selectedFile.size)} · ${selectedFile.size > activeSource.directFileSize ? "将启用分片上传与断点续传" : "将直接上传并校验"}` : `上传后将写入${activeSource.label}正式数据`}</small>
          </button>
          {activeSource.needsShopSelection && (
            <div
              role={activeShopName ? "status" : "note"}
              style={{
                marginTop: 10,
                padding: "9px 12px",
                borderRadius: 8,
                fontSize: 13,
                border: activeShopName ? "1px solid var(--color-brand-border)" : "1px solid #f1d9b9",
                background: activeShopName ? "var(--color-brand-soft)" : "var(--orange-soft)",
                color: activeShopName ? "var(--color-brand)" : "#8a5a14",
                fontWeight: activeShopName ? 600 : 500,
              }}
            >
              {activeShopName ? `目标店铺：${activeSource.platform} · ${selectedShopLabel}` : isScopeRestrictedAdmin ? "当前受限范围账号不支持跨店手工补数，请联系无范围限制管理员操作" : "必须先选择目标店铺才可导入"}
            </div>
          )}
          <div className="import-actions">
            <span>{uploading ? uploadStage : activeSource.needsShopSelection && !activeShopName ? (isScopeRestrictedAdmin ? "当前受限范围账号不支持跨店手工补数，请联系无范围限制管理员操作" : "必须先选择目标店铺才可导入") : selectedFile ? (activeSource.needsShopSelection && selectedShopLabel ? `准备导入 ${activeSource.platform} · ${selectedShopLabel} 的 ${activeSource.label}` : `准备导入${activeSource.systemLabel} ${activeSource.label}`) : "请选择待导入文件"}</span>
            <button type="button" className="primary-button" disabled={!canImport || !selectedFile || uploading || (activeSource.needsShopSelection && !activeShopName)} onClick={() => void importFile()}>{uploading ? `${uploadProgress}%` : canImport ? "开始导入" : "仅管理员可导入"}</button>
          </div>
          {uploading && selectedFile && <div className="import-progress" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={uploadProgress} aria-label={`${activeSource.label}上传进度`}><span style={{ width: `${uploadProgress}%` }} /></div>}
          </>}
        </article>
      </section>
      {feedback && <section className={`import-feedback import-feedback-${feedback.tone}`} role={feedback.tone === "error" || feedback.confirmRemoval ? "alert" : "status"} aria-live="polite"><span className="feedback-symbol">{feedback.tone === "success" ? "✓" : feedback.tone === "duplicate" ? "≡" : feedback.tone === "warning" ? "!" : "×"}</span><div><strong>{feedback.title}</strong><p>{feedback.message}</p>{feedback.details.length > 0 && <ul>{feedback.details.map((detail, index) => <li key={`${detail}-${index}`}>{detail}</li>)}</ul>}{confirmRemoval && <div className="import-feedback-actions"><button type="button" className="secondary-button" disabled={uploading} onClick={cancelRemoval}>取消，不导入</button><button type="button" className="primary-button" disabled={!canImport || uploading} onClick={() => void importFile(confirmRemoval.token)}>确认删掉这些并导入</button></div>}</div></section>}
      </>}
      {activeSection === "history" && queueHistory && !logisticsImport && !tmallImport && <ImportAutomationQueueView currentUser={currentUser} initialFocus={queueFocus} onShowChains={onOpenAutomationCenter} onShowBatches={() => selectLogistics(false)} />}
      {activeSection === "history" && !queueHistory && !logisticsImport && !tmallImport && <ImportRunRecordsView refreshKey={historyVersion} onShowChains={onOpenAutomationCenter} onShowQueue={() => selectQueueHistory()} />}
    </>
  );
}
