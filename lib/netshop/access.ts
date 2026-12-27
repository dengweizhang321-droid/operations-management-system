import { AuthorizationError, type AppPrincipal } from "@/lib/auth/authorization";
import { resolvePrincipalStores, StoreScopeError, type StoreRef } from "@/lib/auth/store-scope";
import { NetshopQueryError, type NetshopOutletFilter } from "@/lib/netshop/query-contract";

export const NETSHOP_SUPPORTED_PLATFORMS = ["京东", "天猫"] as const;

export function netshopAuthorizedStoresForPrincipal(principal: AppPrincipal): StoreRef[] | null {
  if (!principal.scope || !("stores" in principal.scope) || !principal.scope.stores?.length) {
    return null;
  }
  try {
    return resolvePrincipalStores(principal.scope.stores);
  } catch (error) {
    if (error instanceof StoreScopeError) {
      throw new AuthorizationError(403, "access_denied", error.message);
    }
    throw new AuthorizationError(503, "service_unavailable", "店铺名单暂时不可用，请稍后重试");
  }
}

/** Netshop facts have no verified warehouse/ERP-channel scope attribution. */
export function requireSupportedInsightScope(principal: AppPrincipal) {
  if (!principal.scope) return;
  const keys = Object.keys(principal.scope).sort().join();
  if (keys === "channels,platforms,stores,warehouses") {
    if (
      principal.scope.channels.length
      || principal.scope.warehouses.length
      || principal.scope.platforms.length
      || !principal.scope.stores?.length
    ) {
      throw new AuthorizationError(403, "access_denied", "共享网店读取店铺范围格式无效");
    }
    netshopAuthorizedStoresForPrincipal(principal);
    return;
  }
  if (keys !== "channels,platforms,warehouses" || principal.scope.channels.length || principal.scope.warehouses.length) {
    throw new AuthorizationError(403, "access_denied", "共享网店读取尚不支持渠道或仓库限制范围");
  }
}

export function netshopPlatformOptionsForPrincipal(principal: AppPrincipal) {
  if (principal.scope === null) return [...NETSHOP_SUPPORTED_PLATFORMS];
  const stores = netshopAuthorizedStoresForPrincipal(principal);
  if (stores !== null) {
    const allowed = new Set<string>(stores.map((store) => store.platform));
    return NETSHOP_SUPPORTED_PLATFORMS.filter((platform) => allowed.has(platform));
  }
  const allowed = new Set(principal.scope.platforms.map((value) => value.trim()).filter(Boolean));
  return NETSHOP_SUPPORTED_PLATFORMS.filter((platform) => allowed.has(platform));
}

export function netshopPlatformsForPrincipal(principal: AppPrincipal, requestedValues: readonly string[]) {
  const stores = netshopAuthorizedStoresForPrincipal(principal);
  if (stores !== null) {
    const allowed = new Set<string>(stores.map((store) => store.platform));
    // Reject whitespace/case/all variants strictly without normalizing foreign tokens away.
    const requested = [...new Set(requestedValues)].slice(0, 20);
    if (requested.some((platform) => !allowed.has(platform))) {
      throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的网店平台");
    }
    return requested.length > 0 ? requested : NETSHOP_SUPPORTED_PLATFORMS.filter((p) => allowed.has(p));
  }
  const requested = [...new Set(requestedValues.map((value) => value.trim()).filter(Boolean))].slice(0, 20);
  if (principal.scope === null) return requested;
  const allowed = new Set(principal.scope.platforms.map((value) => value.trim()).filter(Boolean));
  if (allowed.size === 0) {
    throw new AuthorizationError(403, "access_denied", "当前账号没有可读取的网店平台范围");
  }
  if (requested.some((platform) => !allowed.has(platform))) {
    throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的网店平台");
  }
  return requested.length > 0 ? requested : [...allowed];
}

export function netshopOutletsForPrincipal(
  principal: AppPrincipal,
  requestedOutlets: readonly NetshopOutletFilter[],
  requestedPlatforms: readonly string[] = [],
) {
  const supported = new Set<string>(NETSHOP_SUPPORTED_PLATFORMS);
  if (requestedOutlets.some((outlet) => !supported.has(outlet.platform))) {
    throw new NetshopQueryError("invalid_outlet_filter", "outlet 包含不支持的网店平台");
  }
  const explicitPlatforms = new Set(requestedPlatforms.map((value) => value.trim()).filter(Boolean));
  if (explicitPlatforms.size > 0 && requestedOutlets.some((outlet) => !explicitPlatforms.has(outlet.platform))) {
    throw new NetshopQueryError("invalid_outlet_filter", "outlet 平台必须属于当前 platform 筛选");
  }
  const stores = netshopAuthorizedStoresForPrincipal(principal);
  if (stores !== null) {
    const allowedSet = new Set(stores.map((store) => `${store.platform}\x1f${store.netshopShopName}`));
    const matchingStores = stores
      .filter((store) => explicitPlatforms.size === 0 || explicitPlatforms.has(store.platform))
      .map((store) => ({ platform: store.platform, shopName: store.netshopShopName }));
    if (requestedOutlets.some((outlet) => !allowedSet.has(`${outlet.platform}\x1f${outlet.shopName}`))) {
      throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的店铺");
    }
    return requestedOutlets.length > 0 ? [...requestedOutlets] : matchingStores;
  }
  if (principal.scope === null) return [...requestedOutlets];
  const allowed = new Set(principal.scope.platforms.map((value) => value.trim()).filter(Boolean));
  if (allowed.size === 0) {
    throw new AuthorizationError(403, "access_denied", "当前账号没有可读取的网店平台范围");
  }
  if (requestedOutlets.some((outlet) => !allowed.has(outlet.platform))) {
    throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的网店平台");
  }
  return [...requestedOutlets];
}

/** Strict exact-match store filter for single-shop query parameters (e.g. cs-manager `shop`). */
export function netshopShopParamForPrincipal(
  principal: AppPrincipal,
  requestedShop: string | null | undefined,
  platform: "京东" | "天猫" = "京东",
): string | null {
  const stores = netshopAuthorizedStoresForPrincipal(principal);
  if (stores === null) return requestedShop ?? null;
  const allowed = stores.filter((store) => store.platform === platform).map((store) => store.netshopShopName);
  if (allowed.length === 0) {
    throw new AuthorizationError(403, "access_denied", `当前账号没有可读取的${platform}店铺`);
  }
  const raw = requestedShop ?? "";
  if (raw === "") {
    return allowed.length === 1 ? allowed[0] : "";
  }
  if (!allowed.includes(raw)) {
    throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的店铺");
  }
  return raw;
}

/**
 * For store-bound accounts, reject raw foreign/whitespace/case/all platform & outlet params
 * and auto-fill omitted ones with authorized stores. Leaves non-store principals untouched.
 */
export function applyNetshopStoreQueryParams(principal: AppPrincipal, query: URLSearchParams): URLSearchParams {
  const authorized = netshopAuthorizedStoresForPrincipal(principal);
  if (!authorized) return query;
  const next = new URLSearchParams(query);
  const allowedPlatforms = [...new Set(authorized.map((s) => s.platform))];
  const allowedOutlets = new Set(authorized.map((s) => `${s.platform}\x1f${s.netshopShopName}`));
  for (const p of next.getAll("platform")) {
    if (!allowedPlatforms.includes(p as "京东" | "天猫")) {
      throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的网店平台");
    }
  }
  for (const o of next.getAll("outlet")) {
    if (!allowedOutlets.has(o)) {
      throw new AuthorizationError(403, "access_denied", "请求包含当前账号无权读取的店铺");
    }
  }
  if (!next.getAll("platform").length) {
    for (const p of allowedPlatforms) next.append("platform", p);
  }
  if (!next.getAll("outlet").length) {
    const effPlatforms = new Set(next.getAll("platform"));
    for (const s of authorized) {
      if (effPlatforms.has(s.platform)) next.append("outlet", `${s.platform}\x1f${s.netshopShopName}`);
    }
  }
  return next;
}
