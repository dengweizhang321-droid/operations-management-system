"use client";

import type { ComponentType } from "react";
import type { CurrentUser } from "../../module-view-shared";
import type { ImportSourceKey, ModuleKey } from "../../shell/navigation-catalog";
import type { ShopLocationContext, ShopDrillScope } from "../../shell/shop-context";
import type { NetshopView } from "./navigation";
import type { ProductIdentity } from "@/lib/netshop/insights-contract";
import { createReloadableLazy, resetReloadableLazyScope } from "../../shell/reloadable-lazy";
import { createNavigationPreloader } from "../../shell/navigation-preload";

export type NetshopColumnProps = {
  startDate: string; endDate: string; periodKind: string;
  context: ShopLocationContext; currentUser: CurrentUser | null;
  /** Pre-fetched authorized active storefront shop keys (avoids extra directory waterfall & single-shop strip collapse). */
  authorizedShops?: readonly string[];
  onContextChange: (next: Partial<ShopLocationContext>) => void;
  onModuleViewChange: (view: NetshopView) => void;
  onDrill: (view: NetshopView, product: ProductIdentity | null, section?: string, scopePatch?: ShopDrillScope) => void;
  onReturn: () => void;
  onApplyPeriod?: (startDate: string, endDate: string, intent?: "rolling" | "quarter") => void;
  onNavigate: (key: ModuleKey, source?: ImportSourceKey) => void;
  /** Enabled by I only after the actual promotion exact-product reader/UI pair is verified. */
  supportsPromotionProductDrill?: boolean;
};

const { Component: ProductsColumn, controller: productsCode } = createReloadableLazy<NetshopColumnProps>(
  "shop-column-products",
  () => import("../products/ProductsColumn"),
);
const { Component: PromotionInsightsView, controller: promotionCode } = createReloadableLazy<NetshopColumnProps>(
  "shop-column-promotion",
  () => import("../promotion/PromotionInsightsView"),
);
const { Component: ComparisonColumn, controller: platformsCode } = createReloadableLazy<NetshopColumnProps>(
  "shop-column-platforms",
  () => import("../comparison/ComparisonColumn"),
);
const { Component: StorePanoramaView, controller: analysisCode } = createReloadableLazy<NetshopColumnProps>(
  "shop-column-analysis",
  () => import("../panorama/StorePanoramaView"),
);

export const preloadNetshopColumn = createNavigationPreloader({
  products: productsCode.preload,
  promotion: promotionCode.preload,
  platforms: platformsCode.preload,
  analysis: analysisCode.preload,
});

export function resetNetshopColumnScope(view: Exclude<NetshopView, "outlets">): number {
  return resetReloadableLazyScope(`shop-column-${view}`);
}

/** I's single registration point after each real column and its API are merged.
 * Only implemented columns with their reader API are registered. O keeps the
 * separate classic/balanced path, so outlets cannot be replaced here.
 */
export const netshopColumnModules: Partial<Record<Exclude<NetshopView, "outlets">, ComponentType<NetshopColumnProps>>> = {
  products: ProductsColumn,
  promotion: PromotionInsightsView,
  platforms: ComparisonColumn,
  analysis: StorePanoramaView,
};
// The candidate contains A's exact productIdentity reader and its real UI.
// I publishes this capability only together with the independently verified M4 combination.
export const netshopColumnCapabilities = { supportsPromotionProductDrill: true };
