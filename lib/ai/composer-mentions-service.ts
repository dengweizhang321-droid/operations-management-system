import type { AppPrincipal } from "../auth/authorization";
import type { AiComposerMentionItem, AiMentionSearchResponse } from "./model-generation";

export type MentionKind = "all" | "shop" | "product" | "project" | "file";

export interface RegisteredMentionStore {
  storeKey: string;
  platform: string;
  shopName: string;
  enabled: boolean;
  salesChannel?: string;
}

export interface SearchComposerMentionsInput {
  q?: string;
  kind?: string;
  conversationId?: string;
  limit?: number;
}

export interface SearchComposerMentionsOptions {
  signal?: AbortSignal;
  /** Optional store catalog override for deterministic unit tests. */
  stores?: readonly RegisteredMentionStore[];
  /** Optional authorized product mention candidates (already scope-filtered by caller/tests). */
  products?: readonly AiComposerMentionItem[];
  /** Optional Django /api/ai/mentions reader override for deterministic unit tests. */
  fetchBackendMentions?: (params: {
    q: string;
    kind: "all" | "project" | "file" | "product";
    conversationId?: string;
    limit: number;
  }) => Promise<AiMentionSearchResponse>;
}

const VALID_KINDS = new Set<MentionKind>(["all", "shop", "product", "project", "file"]);

export function normalizeMentionKind(raw: string | null | undefined): MentionKind {
  const value = (raw ?? "all").trim().toLowerCase();
  if (VALID_KINDS.has(value as MentionKind)) return value as MentionKind;
  return "all";
}

function formatShopDisplayLabel(platform: string, rawShopName: string): string {
  const plat = platform.trim() || "店铺";
  const trimmed = rawShopName.trim();
  for (const sep of ["-", "·", "—", " ", ":"]) {
    const prefix = `${plat}${sep}`;
    if (trimmed.startsWith(prefix) && trimmed.length > prefix.length) {
      return `${plat}·${trimmed.slice(prefix.length).trim()}`;
    }
  }
  return `${plat}·${trimmed}`;
}

function formatShopMentionItem(store: RegisteredMentionStore): AiComposerMentionItem {
  const platformLabel = store.platform.trim() || "店铺";
  const label = formatShopDisplayLabel(platformLabel, store.shopName || store.storeKey);
  return {
    id: `shop:${store.storeKey}`,
    kind: "shop",
    label,
    insertText: `@${label} `,
    subtitle: `${platformLabel} · 已授权店铺`,
    platform: platformLabel,
    storeId: store.storeKey,
    refId: store.storeKey,
  };
}

/**
 * Filter registered stores strictly by the live `principal.scope`.
 * - Unrestricted principal (`scope === null`): all enabled stores across platforms.
 * - Store-bound principal (`scope.stores` non-empty): ONLY enabled stores whose
 *   `storeKey` is explicitly in `scope.stores`. Revoked or disabled stores vanish
 *   immediately on the next request.
 * - Legacy dimension-scoped principal (`platforms` / `channels` / `warehouses`):
 *   filter enabled stores strictly by exact `platform` and exact `salesChannel`
 *   (or exact `shopName` when `salesChannel` matches). Never guesses stripped aliases.
 */
export function filterAuthorizedShopMentions(
  principal: AppPrincipal,
  stores: readonly RegisteredMentionStore[],
  query = "",
): AiComposerMentionItem[] {
  const enabledStores = stores.filter((s) => s.enabled === true);
  let permitted: RegisteredMentionStore[] = [];

  if (principal.scope === null) {
    permitted = enabledStores;
  } else if (Array.isArray(principal.scope.stores) && principal.scope.stores.length > 0) {
    const allowedKeys = new Set(principal.scope.stores);
    permitted = enabledStores.filter((s) => allowedKeys.has(s.storeKey));
  } else {
    const platforms = principal.scope.platforms ?? [];
    const channels = principal.scope.channels ?? [];
    if (platforms.length > 0 || channels.length > 0) {
      const platformSet = new Set(platforms);
      const channelSet = new Set(channels);
      permitted = enabledStores.filter((s) => {
        const platOk = platformSet.size === 0 || platformSet.has(s.platform);
        const chanOk =
          channelSet.size === 0
          || (typeof s.salesChannel === "string" && s.salesChannel.length > 0
            ? channelSet.has(s.salesChannel)
            : channelSet.has(s.shopName));
        return platOk && chanOk;
      });
    } else {
      permitted = [];
    }
  }

  const q = query.trim().toLowerCase();
  const matched = q
    ? permitted.filter((s) => {
        const label = formatShopDisplayLabel(s.platform, s.shopName);
        const combined = `${label} ${s.shopName} ${s.salesChannel ?? ""} ${s.storeKey}`.toLowerCase();
        return combined.includes(q);
      })
    : permitted;

  return matched.map(formatShopMentionItem);
}

function isModuleResolutionError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const code = (error as { code?: unknown }).code;
  return code === "ERR_MODULE_NOT_FOUND" || code === "MODULE_NOT_FOUND";
}

async function makeApiError(
  status: 403 | 503,
  code: "access_denied" | "service_unavailable",
  message: string,
): Promise<Error> {
  try {
    const { PublicApiError } = await import("@/lib/http/api-error");
    return new PublicApiError(status, code, message);
  } catch {
    const err = new Error(message) as Error & { status: number; code: string };
    err.status = status;
    err.code = code;
    return err;
  }
}

async function loadAuthorizedStoresForPrincipal(
  principal: AppPrincipal,
  overrideStores?: readonly RegisteredMentionStore[],
): Promise<RegisteredMentionStore[]> {
  if (overrideStores) return [...overrideStores];

  let storeScope: typeof import("../auth/store-scope");
  try {
    storeScope = await import("@/lib/auth/store-scope");
  } catch (error) {
    if (!isModuleResolutionError(error)) {
      throw await makeApiError(503, "service_unavailable", "店铺范围模块加载失败，请稍后重试。");
    }
    // Only fall back when running under bare Node `--experimental-strip-types` without `@/` alias.
    const { readFile } = await import("node:fs/promises");
    const jdUrl = new URL("../../config/jd-store-accounts.json", import.meta.url);
    const tmallUrl = new URL("../../config/tmall-store-accounts.json", import.meta.url);
    const [jdRaw, tmallRaw] = await Promise.all([
      readFile(jdUrl, "utf8"),
      readFile(tmallUrl, "utf8"),
    ]);
    const jdParsed = JSON.parse(jdRaw) as { stores?: RegisteredMentionStore[] };
    const tmallParsed = JSON.parse(tmallRaw) as { stores?: RegisteredMentionStore[] };
    return [...(jdParsed.stores ?? []), ...(tmallParsed.stores ?? [])];
  }

  try {
    if (principal.scope?.stores?.length) {
      return storeScope.resolvePrincipalStores(principal.scope.stores).map((ref) => ({
        storeKey: ref.storeKey,
        platform: ref.platform,
        shopName: ref.netshopShopName,
        salesChannel: ref.salesChannel,
        enabled: true,
      }));
    }
    const enabledRows = storeScope.listRegisteredStores().filter((row) => row.enabled);
    return enabledRows.map((row) => {
      const resolved = storeScope.resolveStore(row.storeKey);
      return {
        storeKey: resolved.storeKey,
        platform: resolved.platform,
        shopName: resolved.netshopShopName,
        salesChannel: resolved.salesChannel,
        enabled: true,
      };
    });
  } catch (error) {
    if (error instanceof storeScope.StoreScopeError) {
      throw await makeApiError(403, "access_denied", error.message);
    }
    throw await makeApiError(503, "service_unavailable", "店铺名单校验失败，请稍后重试。");
  }
}

async function defaultFetchBackendMentions(
  principal: AppPrincipal,
  params: {
    q: string;
    kind: "all" | "project" | "file" | "product";
    conversationId?: string;
    limit: number;
  },
  signal?: AbortSignal,
): Promise<AiMentionSearchResponse> {
  const { requestDjangoAi } = await import("@/lib/django/ai-service");
  const query = new URLSearchParams();
  if (params.q) query.set("q", params.q);
  query.set("kind", params.kind);
  query.set("limit", String(params.limit));
  if (params.conversationId) query.set("conversationId", params.conversationId);
  const res = await requestDjangoAi<AiMentionSearchResponse>(
    principal,
    { path: "/api/ai/mentions", method: "GET", query, service: "reader" },
    { signal },
  );
  return {
    items: Array.isArray(res.data?.items) ? res.data.items : [],
    scoped: Boolean(res.data?.scoped ?? principal.scope !== null),
  };
}

export async function searchComposerMentions(
  principal: AppPrincipal,
  input: SearchComposerMentionsInput,
  options: SearchComposerMentionsOptions = {},
): Promise<AiMentionSearchResponse> {
  const q = (input.q ?? "").replace(/[\x00-\x1f\x7f]+/g, " ").trim().slice(0, 80);
  const kind = normalizeMentionKind(input.kind);
  const limit = Math.max(1, Math.min(30, Math.trunc(input.limit ?? 16)));
  const conversationId = input.conversationId?.trim() || undefined;
  const scoped = principal.scope !== null;

  const shopPromise =
    kind === "all" || kind === "shop"
      ? loadAuthorizedStoresForPrincipal(principal, options.stores).then((stores) =>
          filterAuthorizedShopMentions(principal, stores, q),
        )
      : Promise.resolve<AiComposerMentionItem[]>([]);

  const backendPromise =
    kind === "shop"
      ? Promise.resolve<AiMentionSearchResponse>({ items: [], scoped })
      : (options.fetchBackendMentions
          ? options.fetchBackendMentions({
              q,
              kind: kind as "all" | "project" | "file" | "product",
              conversationId,
              limit,
            })
          : defaultFetchBackendMentions(
              principal,
              { q, kind: kind as "all" | "project" | "file" | "product", conversationId, limit },
              options.signal,
            ));

  const [shopItems, backendResp] = await Promise.all([shopPromise, backendPromise]);

  const extraProducts: AiComposerMentionItem[] =
    (kind === "all" || kind === "product") && Array.isArray(options.products)
      ? options.products.filter((item) => {
          if (item.kind !== "product") return false;
          if (!q) return true;
          return `${item.label} ${item.subtitle}`.toLowerCase().includes(q.toLowerCase());
        })
      : [];

  const seen = new Set<string>();
  const merged: AiComposerMentionItem[] = [];
  const pushUnique = (list: readonly AiComposerMentionItem[]) => {
    for (const item of list) {
      if (merged.length >= limit) break;
      if (!item || typeof item.id !== "string" || seen.has(item.id)) continue;
      // Never leak unauthorized shop items from any secondary source.
      if (item.kind === "shop" && !shopItems.some((s) => s.id === item.id)) continue;
      // Never leak unscoped global product candidates to scoped accounts unless explicitly scope-verified.
      if (scoped && item.kind === "product" && !extraProducts.some((p) => p.id === item.id)) continue;
      seen.add(item.id);
      merged.push(item);
    }
  };

  if (kind === "shop") {
    pushUnique(shopItems);
  } else if (kind === "product") {
    pushUnique(extraProducts);
    if (!scoped) pushUnique(backendResp.items.filter((i) => i.kind === "product"));
  } else if (kind === "all") {
    const backendAndProducts = [...extraProducts, ...backendResp.items];
    const maxShops = backendAndProducts.length > 0 ? Math.min(shopItems.length, Math.max(4, Math.ceil(limit / 2))) : limit;
    pushUnique(shopItems.slice(0, maxShops));
    pushUnique(backendAndProducts);
    if (merged.length < limit && maxShops < shopItems.length) {
      pushUnique(shopItems.slice(maxShops));
    }
  } else {
    pushUnique(backendResp.items);
  }

  return {
    items: merged.slice(0, limit),
    scoped,
  };
}
