/**
 * What a store number is called in each business module. The two store
 * registries under config/ are the only list of bindable stores; names are
 * matched exactly and anything unknown, disabled or unmapped is an error.
 * Keep in step with backend/access_control/store_scope.py.
 */
import jdStoreRegistry from "@/config/jd-store-accounts.json";
import tmallStoreRegistry from "@/config/tmall-store-accounts.json";
import { resolveNetshopSalesOutletMatches } from "@/lib/netshop/sales-shop-aliases";

export type StorePlatform = "京东" | "天猫";

export type StoreRef = {
  storeKey: string;
  platform: StorePlatform;
  netshopShopName: string;
  salesChannel: string;
};

export class StoreScopeError extends Error {}

type RegistryRow = { storeKey: string; platform: string; shopName: string; enabled: boolean };

function registeredStores(): Map<string, RegistryRow> {
  const rows = new Map<string, RegistryRow>();
  const registries: Array<[StorePlatform, readonly RegistryRow[]]> = [
    ["京东", jdStoreRegistry.stores],
    ["天猫", tmallStoreRegistry.stores],
  ];
  for (const [platform, stores] of registries) {
    for (const row of stores) {
      if (rows.has(row.storeKey) || row.platform !== platform) {
        throw new StoreScopeError("店铺名单里有重复或平台不符的编号");
      }
      rows.set(row.storeKey, row);
    }
  }
  return rows;
}

function storeRef(row: RegistryRow): StoreRef {
  const platform = row.platform as StorePlatform;
  const shopName = row.shopName?.trim();
  if (!shopName) throw new StoreScopeError(`店铺缺少店名：${row.storeKey}`);
  const salesChannel = platform === "京东"
    ? resolveNetshopSalesOutletMatches(platform, shopName)[0]?.rawChannel
    : shopName;
  if (!salesChannel) throw new StoreScopeError(`京东店铺缺少吉客云渠道对照：${row.storeKey}`);
  return { storeKey: row.storeKey, platform, netshopShopName: shopName, salesChannel };
}

export function resolveStore(storeKey: string): StoreRef {
  const row = registeredStores().get(storeKey);
  if (!row) throw new StoreScopeError(`店铺名单里没有这个编号：${String(storeKey).slice(0, 64)}`);
  if (row.enabled !== true) throw new StoreScopeError(`这个店铺已停用：${storeKey}`);
  return storeRef(row);
}

/**
 * The stores a bound account can currently see. A disabled store drops out; an
 * unknown number is an error; nothing left to see is an error.
 */
export function resolvePrincipalStores(storeKeys: readonly string[]): StoreRef[] {
  const rows = registeredStores();
  const result: StoreRef[] = [];
  for (const key of storeKeys) {
    const row = rows.get(key);
    if (!row) throw new StoreScopeError("账号绑定了店铺名单里没有的编号，请联系管理员");
    if (row.enabled === true) result.push(storeRef(row));
  }
  if (result.length === 0) throw new StoreScopeError("你负责的店已停用，请联系管理员");
  return result;
}

/** Every registered store for the permission settings page; disabled ones are marked, not hidden. */
export function listRegisteredStores(): Array<{ storeKey: string; platform: StorePlatform; name: string; enabled: boolean }> {
  return [...registeredStores().values()].map((row) => ({
    storeKey: row.storeKey, platform: row.platform as StorePlatform, name: row.shopName?.trim() || row.storeKey, enabled: row.enabled === true,
  }));
}
