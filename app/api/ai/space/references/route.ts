import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoNetshopService, NETSHOP_PRODUCTS_PATH } from "@/lib/django/netshop-service";
import { MARKET_QUERIES_PATH, requestDjangoMarketService } from "@/lib/django/market-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";

type ReferenceItem = {
  id: string;
  source: "own_sku" | "market_competitor";
  sku: string;
  productName: string;
  brand: string;
  imageUrl: string;
};

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    const params = new URL(request.url).searchParams;
    const rawKind = params.get("kind") || "all";
    const kind = rawKind === "own_sku" || rawKind === "market_competitor" ? rawKind : "all";
    const q = (params.get("q") || "").trim().slice(0, 120);
    const limit = Math.max(1, Math.min(30, Number(params.get("limit") || 12) || 12));

    const items: ReferenceItem[] = [];
    const seen = new Set<string>();

    if (kind === "all" || kind === "own_sku") {
      try {
        const netParams = new URLSearchParams({ page: "1", pageSize: "50" });
        if (q) netParams.set("search", q);
        const netRes = await createDjangoNetshopService().request<{
          items?: Array<Record<string, unknown>>;
        }>(
          principal,
          { method: "GET", path: NETSHOP_PRODUCTS_PATH, query: netParams, service: "reader" },
          { signal: request.signal },
        );
        for (const row of netRes.data?.items ?? []) {
          const url = typeof row.imageUrl === "string" ? row.imageUrl.trim() : "";
          if (!url || seen.has(url)) continue;
          seen.add(url);
          items.push({
            id: `own-${String(row.skuId || row.spuId || items.length)}`,
            source: "own_sku",
            sku: String(row.skuId || row.productCode || ""),
            productName: String(row.productName || row.skuId || "自家商品"),
            brand: String(row.brand || ""),
            imageUrl: url,
          });
          if (items.length >= limit) break;
        }
      } catch {
        // Keep market competitor references available even if netshop reader has no matching snapshot.
      }
    }

    if ((kind === "all" || kind === "market_competitor") && principal.scope === null && items.length < limit) {
      try {
        const mktRes = await requestDjangoMarketService<{
          masterData?: { items?: Array<Record<string, unknown>> };
        }>(
          principal,
          {
            path: MARKET_QUERIES_PATH,
            service: "reader",
            payload: {
              operation: "master",
              view: "all",
              params: {
                section: "all",
                q,
                category: "",
                categories: [],
                scopes: [],
                rankingDimensions: [],
                operationModes: [],
                brands: [],
                subcategories: [],
                priceStatuses: [],
                candidatePriceSources: [],
                annotationStatuses: [],
                page: 1,
                pageSize: 30,
                pendingPriceCategories: [],
                pendingPriceSources: [],
                pendingPricePage: 1,
                pendingPricePageSize: 20,
                skuCodes: [],
                priceBands: [],
                startDate: "",
                endDate: "",
              },
            },
          },
          { signal: request.signal },
        );
        for (const row of mktRes.data?.masterData?.items ?? []) {
          const display = typeof row.displayImageUrl === "string" ? row.displayImageUrl.trim() : "";
          const rawUrl = typeof row.imageUrl === "string" ? row.imageUrl.trim() : "";
          const url = display || rawUrl;
          if (!url || seen.has(url)) continue;
          seen.add(url);
          items.push({
            id: `mkt-${String(row.skuCode || row.id || items.length)}`,
            source: "market_competitor",
            sku: String(row.skuCode || ""),
            productName: String(row.productName || "市场竞品参考图"),
            brand: String(row.brand || ""),
            imageUrl: url,
          });
          if (items.length >= limit) break;
        }
      } catch {
        // Keep own SKU references available if market reader is empty or unavailable.
      }
    }

    return Response.json(
      { items: items.slice(0, limit), kind, query: q },
      { headers: { "cache-control": "no-store" } },
    );
  } catch (error) {
    const auth = authorizationErrorResponse(error);
    if (auth) return auth;
    return safeApiErrorResponse(error, "拉取参考图失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
