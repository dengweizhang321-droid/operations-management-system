import jdStoreRegistry from "@/config/jd-store-accounts.json" with { type: "json" };
import tmallStoreRegistry from "@/config/tmall-store-accounts.json" with { type: "json" };
import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import { safeApiErrorResponse } from "@/lib/http/api-error";

export type ControlledImportShopOption = {
  storeKey: string;
  shopName: string;
  label: string;
};

type RawStoreEntry = {
  storeKey?: unknown;
  shopName?: unknown;
  enabled?: unknown;
};

function toControlledOptions(
  stores: readonly RawStoreEntry[],
  platform: "jd" | "tmall",
): ControlledImportShopOption[] {
  const options: ControlledImportShopOption[] = [];
  for (const row of stores) {
    if (row.enabled !== true) continue;
    const storeKey = typeof row.storeKey === "string" ? row.storeKey.trim() : "";
    const shopName = typeof row.shopName === "string" ? row.shopName.trim() : "";
    if (!storeKey || !shopName) continue;
    const label = platform === "tmall" && shopName.startsWith("天猫-")
      ? shopName.slice("天猫-".length)
      : shopName;
    options.push({ storeKey, shopName, label });
  }
  return options;
}

export async function GET() {
  try {
    const principal = await requireAppPrincipal(["admin"]);
    requireUnrestrictedDataScope(principal, "网店手工补数店铺清单");
    return Response.json(
      {
        jd: toControlledOptions(jdStoreRegistry.stores, "jd"),
        tmall: toControlledOptions(tmallStoreRegistry.stores, "tmall"),
      },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (error) {
    const authResponse = authorizationErrorResponse(error);
    if (authResponse) return authResponse;
    return safeApiErrorResponse(error, "读取网店启用店铺清单失败。", {
      headers: { "cache-control": "no-store" },
    });
  }
}
