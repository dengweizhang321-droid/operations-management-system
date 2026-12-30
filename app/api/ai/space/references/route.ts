import { authorizationErrorResponse, requireAppPrincipal } from "@/lib/auth/authorization";
import { createDjangoNetshopService, NETSHOP_PRODUCTS_PATH } from "@/lib/django/netshop-service";
import { MARKET_QUERIES_PATH, requestDjangoMarketService } from "@/lib/django/market-service";
import { safeApiErrorResponse } from "@/lib/http/api-error";
import { normalizeAllowedJdProductImageUrl } from "@/lib/netshop/product-image-assets";

type ReferenceItem = {
  id: string;
  source: "own_sku" | "market_competitor";
  sku: string;
  productName: string;
  brand: string;
  imageUrl: string;
  cached: boolean;
};

const OWN_BRAND_PATTERNS = [/志高/i, /chigo/i, /特睿思/i, /teruisi/i];
const CACHED_NETSHOP_RE = /^\/api\/netshop\/product-images\/[a-f0-9]{64}$/;
const CACHED_MARKET_RE = /^\/api\/market\/images\/[a-f0-9]{64}$/;

function isOwnBrand(brand: string, title: string): boolean {
  const text = `${brand} ${title}`;
  return OWN_BRAND_PATTERNS.some((re) => re.test(text));
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    const params = new URL(request.url).searchParams;
    const rawKind = params.get("kind") || "all";
    const kind = rawKind === "own_sku" || rawKind === "market_competitor" ? rawKind : "all";
    const q = (params.get("q") || "").trim().slice(0, 120);
    const limit = Math.max(1, Math.min(30, Number(params.get("limit") || 12) || 12));

    const ownItems: ReferenceItem[] = [];
    const compItems: ReferenceItem[] = [];
    const warnings: string[] = [];
    const seen = new Set<string>();

    if (kind === "all" || kind === "own_sku") {
      try {
        const netParams = new URLSearchParams({ page: "1", pageSize: "60" });
        if (q) netParams.set("q", q);
        const netRes = await createDjangoNetshopService().request<{
          items?: Array<Record<string, unknown>>;
        }>(
          principal,
          { method: "GET", path: NETSHOP_PRODUCTS_PATH, query: netParams, service: "reader" },
          { signal: request.signal },
        );
        for (const row of netRes.data?.items ?? []) {
          const rawUrl = typeof row.imageUrl === "string" ? row.imageUrl.trim() : "";
          let url = "";
          if (CACHED_NETSHOP_RE.test(rawUrl)) {
            url = rawUrl;
          } else if (row.platform === "京东") {
            const normalizedJd = normalizeAllowedJdProductImageUrl(rawUrl);
            if (normalizedJd) url = normalizedJd;
          }
          if (!url || seen.has(url)) continue;
          seen.add(url);
          ownItems.push({
            id: `own-${String(row.skuId || row.spuId || ownItems.length)}`,
            source: "own_sku",
            sku: String(row.skuId || row.productCode || ""),
            productName: String(row.productName || row.skuId || "自家商品"),
            brand: String(row.brand || "自家"),
            imageUrl: url,
            cached: true,
          });
          if (ownItems.length >= limit) break;
        }
      } catch (err) {
        warnings.push(`自家商品参考图读取异常：${err instanceof Error ? err.message : "请稍后重试"}`);
      }
    }

    if ((kind === "all" || kind === "market_competitor") && principal.scope === null) {
      try {
        const mktRes = await requestDjangoMarketService<{
          items?: Array<Record<string, unknown>>;
          masterData?: { items?: Array<Record<string, unknown>> };
        }>(
          principal,
          {
            path: MARKET_QUERIES_PATH,
            service: "reader",
            payload: {
              operation: "master",
              view: "master",
              params: {
                section: "data",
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
                pageSize: 60,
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
        const rows = mktRes.data?.items ?? mktRes.data?.masterData?.items ?? [];
        for (const row of rows) {
          if (row.imageCacheStatus !== "ready") continue;
          const display = typeof row.displayImageUrl === "string" ? row.displayImageUrl.trim() : "";
          if (!CACHED_MARKET_RE.test(display) || seen.has(display)) continue;
          const brand = String(row.brand || "");
          const title = String(row.productName || "市场竞品参考图");
          if (isOwnBrand(brand, title)) continue;
          seen.add(display);
          compItems.push({
            id: `mkt-${String(row.skuCode || row.id || compItems.length)}`,
            source: "market_competitor",
            sku: String(row.skuCode || ""),
            productName: title,
            brand: brand || "竞品",
            imageUrl: display,
            cached: true,
          });
          if (compItems.length >= limit) break;
        }
      } catch (err) {
        warnings.push(`市场竞品参考图读取异常：${err instanceof Error ? err.message : "请稍后重试"}`);
      }
    }

    let items: ReferenceItem[];
    if (kind === "own_sku") {
      items = ownItems.slice(0, limit);
    } else if (kind === "market_competitor") {
      items = compItems.slice(0, limit);
    } else {
      const half = Math.ceil(limit / 2);
      const pickedOwn = ownItems.slice(0, half);
      const pickedComp = compItems.slice(0, limit - pickedOwn.length);
      const extraOwn = ownItems.slice(pickedOwn.length, pickedOwn.length + Math.max(0, limit - pickedOwn.length - pickedComp.length));
      const extraComp = compItems.slice(pickedComp.length, pickedComp.length + Math.max(0, limit - pickedOwn.length - pickedComp.length - extraOwn.length));
      items = [...pickedOwn, ...pickedComp, ...extraOwn, ...extraComp].slice(0, limit);
    }

    return Response.json(
      { items, kind, query: q, warnings },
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
