import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { register } from "node:module";
import path from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

// A store-bound account is capped at its stores: everything not opened is refused.

const state = {
  email: "clerk@example.test",
  user: {} as Record<string, unknown>,
  outbound: [] as string[],
  identityChecks: 0,
};
(globalThis as typeof globalThis & { __storeScope?: unknown }).__storeScope = { env: { TERUISI_RUNTIME_ENV: "production" }, state };

// `register`, not `registerHooks`: CI runs Node 22.13, which only has the former.
const stubs = {
  "cloudflare:workers": "data:text/javascript,export const env=globalThis.__storeScope.env;",
  "next/headers": "data:text/javascript,export async function headers(){return new Headers({host:'localhost:3000','oai-authenticated-user-email':globalThis.__storeScope.state.email});}export async function cookies(){return {get(){},getAll(){return []}};}",
};
register(`data:text/javascript,${encodeURIComponent(`
  const stubs = ${JSON.stringify(stubs)};
  export async function resolve(specifier, context, nextResolve) {
    return Object.hasOwn(stubs, specifier) ? { url: stubs[specifier], shortCircuit: true } : nextResolve(specifier, context);
  }
`)}`);

const reader = "http://127.0.0.1:18101";
process.env.TERUISI_DJANGO_ACCESS_CONTROL_READER_BASE_URL = reader;
process.env.TERUISI_DJANGO_ACCESS_CONTROL_WRITER_BASE_URL = "http://127.0.0.1:18102";
process.env.TERUISI_DJANGO_INTERNAL_SECRET = "store-scope-test-transport-secret-32-bytes";
globalThis.fetch = async (input: string | URL | Request) => {
  const url = String(input instanceof Request ? input.url : input);
  if (url !== `${reader}/api/access-control/principal/resolve`) {
    state.outbound.push(url);
    return Response.json({ error: "unexpected" }, { status: 503 });
  }
  state.identityChecks += 1;
  return Response.json({ user: state.user }, { headers: { "x-access-control-revision": "1:aaaaaaaaaaaa" } });
};

const expected = JSON.parse(readFileSync(new URL("./fixtures/store-scope.json", import.meta.url), "utf8")) as {
  stores: Array<[string, string, string, string]>;
  disabled: string[];
};
const STORE_A = "jd-maidehao-operator1";
const STORE_B = "jd-chudian-weizhang";
const none = { warehouses: [], channels: [], platforms: [] };

function account(overrides: Record<string, unknown> = {}) {
  state.user = {
    email: state.email, displayName: "店员", role: "viewer", status: "active",
    scope: { ...none, stores: [STORE_A] }, pages: ["store-panorama"], canViewCost: false, ...overrides,
  };
}

const denied = { status: 403, code: "access_denied" };

test("both languages map every enabled store to the same names", async () => {
  const { resolveStore, resolvePrincipalStores, StoreScopeError } = await import("../lib/auth/store-scope");
  const registries = ["jd-store-accounts.json", "tmall-store-accounts.json"].flatMap((name) =>
    (JSON.parse(readFileSync(new URL(`../config/${name}`, import.meta.url), "utf8")) as { stores: Array<{ storeKey: string; enabled: boolean }> }).stores);
  assert.deepEqual(registries.filter((row) => row.enabled).map((row) => row.storeKey).sort(), expected.stores.map((row) => row[0]).sort());
  for (const [storeKey, platform, netshopShopName, salesChannel] of expected.stores) {
    assert.deepEqual(resolveStore(storeKey), { storeKey, platform, netshopShopName, salesChannel });
  }
  for (const key of ["jd-unknown", "", `${STORE_A} `, STORE_A.toUpperCase(), ...expected.disabled]) {
    assert.throws(() => resolveStore(key), StoreScopeError, key);
  }
  assert.deepEqual(resolvePrincipalStores([STORE_A, expected.disabled[0]]).map((store) => store.storeKey), [STORE_A]);
  for (const keys of [[expected.disabled[0]], [], [STORE_A, "jd-unknown"]]) {
    assert.throws(() => resolvePrincipalStores(keys), StoreScopeError);
  }
});

test("a store account gets only a granted page on a route that opened itself", async () => {
  const { requireAppPrincipal, requireUnrestrictedDataScope } = await import("../lib/auth/authorization");
  const open = { storeScoped: { page: "store-panorama" as const } };
  account();
  const principal = await requireAppPrincipal(undefined, open);
  assert.deepEqual(principal.scope?.stores, [STORE_A]);
  assert.deepEqual([principal.pages, principal.canViewCost], [["store-panorama"], false]);
  assert.throws(() => requireUnrestrictedDataScope(principal, "x"), denied);
  await assert.rejects(requireAppPrincipal(), denied);
  await assert.rejects(requireAppPrincipal(undefined, { storeScoped: { page: "cs-manager" } }), denied);
  await assert.rejects(requireAppPrincipal(["admin"], open), { status: 403 });
  for (const overrides of [
    { pages: [] }, { pages: undefined }, { role: "admin" },
    { scope: { ...none, stores: ["jd-unknown"] } }, { scope: { ...none, stores: [expected.disabled[0]] } },
  ]) {
    account(overrides);
    await assert.rejects(requireAppPrincipal(undefined, open), denied, JSON.stringify(overrides));
  }
  // A scope that mixes stores with anything else is not trusted at all.
  for (const scope of [{ ...none, platforms: ["京东"], stores: [STORE_A] }, { ...none, stores: [] }]) {
    account({ scope });
    await assert.rejects(requireAppPrincipal(undefined, open), { status: 503 });
  }
});

test("rebinding applies to the next request", async () => {
  const { requireAppPrincipal } = await import("../lib/auth/authorization");
  const open = { storeScoped: { page: "store-panorama" as const } };
  account();
  assert.deepEqual((await requireAppPrincipal(undefined, open)).scope?.stores, [STORE_A]);
  account({ scope: { ...none, stores: [STORE_B] } });
  assert.deepEqual((await requireAppPrincipal(undefined, open)).scope?.stores, [STORE_B]);
  account({ scope: { ...none, stores: [STORE_B] }, pages: [] });
  await assert.rejects(requireAppPrincipal(undefined, open), denied);
});

test("older accounts are unchanged, on the wire too", async () => {
  const { requireAppPrincipal } = await import("../lib/auth/authorization");
  const { createSalesGatewayAuthHeaders } = await import("../lib/django/sales-gateway");
  const envelope = async (principal: Parameters<typeof createSalesGatewayAuthHeaders>[0]["principal"]) => {
    const headers = await createSalesGatewayAuthHeaders({
      secret: process.env.TERUISI_DJANGO_INTERNAL_SECRET!, principal, method: "GET", path: "/api/sales/x",
      rawQuery: "", timestamp: 1, requestId: "r",
    });
    return Buffer.from(headers.get("x-teruisi-principal")!, "base64url").toString("utf8");
  };
  for (const [role, scope] of [["admin", null], ["viewer", { ...none, platforms: ["京东"] }]] as const) {
    account({ role, scope, pages: undefined, canViewCost: undefined });
    const principal = await requireAppPrincipal();
    assert.deepEqual(Object.keys(principal), ["email", "displayName", "role", "scope"]);
    assert.equal(await envelope(principal), JSON.stringify({ email: principal.email, displayName: principal.displayName, role, scope }));
  }
  account();
  const principal = await requireAppPrincipal(undefined, { storeScoped: { page: "store-panorama" } });
  assert.deepEqual(JSON.parse(await envelope(principal)), {
    email: state.email, displayName: "店员", role: "viewer",
    scope: { ...none, stores: [STORE_A] }, pages: ["store-panorama"], canViewCost: false,
  });
});

const root = path.resolve(import.meta.dirname, "..");

function routeFiles(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(directory, entry.name);
    if (entry.isDirectory()) return routeFiles(file);
    return entry.name === "route.ts" ? [file] : [];
  });
}

// Machine callbacks with their own credential: they never read a user identity.
const OWN_CREDENTIAL = new Set(["app/mcp", "app/api/market/annotations/worker", "app/api/ai/webhooks/[channelId]", "app/api/ai/internal/edge"]);
// Staff DingTalk login/logout lifecycle routes (5-2B): only active in staff-entry mode and handle unauthenticated login handshakes.
const STAFF_AUTH_ROUTES = new Set(["app/api/auth/dingtalk/start", "app/api/auth/dingtalk/callback", "app/api/auth/logout"]);
// Routes deliberately opened to store-scoped accounts in 5-3 (with strict storeKey + page gating).
const OPENED_53_ROUTES = new Set([
  "app/api/netshop/cs-manager",
  "app/api/netshop/insights-context",
  "app/api/netshop/product-insights",
  "app/api/netshop/product-insights/detail",
  "app/api/netshop/product-performance",
  "app/api/netshop/products",
  "app/api/netshop/promotion-insights",
  "app/api/netshop/promotion-insights/detail",
  "app/api/netshop/promotion-performance",
  "app/api/netshop/promotion-performance/items",
  "app/api/netshop/promotion-performance/overview",
  "app/api/netshop/store-panorama",
  "app/api/sales/category-analysis",
  "app/api/sales/category-analysis/detail",
  "app/api/sales/category-analysis/subdivisions",
  "app/api/sales/shop-detail",
]);
// Routes that check the shape of a parameter or a header first: a placeholder would
// be turned away as malformed before anyone asked who is calling.
const PARAMETERS: Record<string, string> = { ledgerId: "a".repeat(64), format: "html", volumeIndex: "0", seq: "0" };
const HEADERS: Record<string, Record<string, string>> = { "app/api/market/maintenance": { "x-teruisi-market-maintenance": "1" } };
// Routes that reject an unknown operation name before the identity; probe their real ones.
const OPERATIONS: Record<string, string[]> = {
  "app/api/inventory/guangdong-monitor/[operation]": ["watchlist", "products", "suppliers", "category-rules", "export", "template", "preview", "import", "file-preview", "items"],
  "app/api/workflow/autoimport/[action]": ["trial-state", "enqueue", "claim", "start", "heartbeat", "finish", "requeue"],
};

test("no unopened route serves a store account, and opened 5-3 routes refuse ungranted pages", { timeout: 120_000 }, async () => {
  const files = routeFiles(path.join(root, "app")).sort();
  assert.ok(files.length > 200, `only ${files.length} routes found`);
  const problems: string[] = [];
  let refused = 0;
  for (const file of files) {
    const route = path.relative(root, path.dirname(file));
    const loaded = await import(pathToFileURL(file).href) as Record<string, unknown>;
    const template = `http://localhost:3000/${route.replace(/^app\//, "")}`;
    const checksBefore = state.identityChecks;
    // For unopened routes, grant all 5 store pages + cost so we prove default-deny regardless of granted pages.
    // For opened 5-3 routes, grant zero pages so we prove ungranted pages are still refused with 403.
    account(
      OPENED_53_ROUTES.has(route)
        ? { pages: [], canViewCost: false }
        : { pages: ["store-panorama", "cs-manager", "product-performance", "promotion", "sales-category"], canViewCost: true },
    );
    for (const operation of OPERATIONS[route] ?? ["x"]) {
      for (const method of ["GET", "POST", "PUT", "PATCH", "DELETE"]) {
        const handler = loaded[method] as ((request: Request, context: unknown) => Promise<Response>) | undefined;
        if (!handler) continue;
        state.outbound = [];
        const request = new Request(template.replace(/\[([^\]]+)\]/g, (_, name: string) => PARAMETERS[name] ?? operation), {
          method,
          headers: {
            "content-type": "application/json",
            // The maintenance tool is not a browser: that route refuses anything sent from a page.
            ...(HEADERS[route] ?? { origin: "http://localhost:3000", "sec-fetch-site": "same-origin" }),
          },
          ...(method === "GET" ? {} : { body: "{}" }),
        });
        const params = Promise.resolve(new Proxy({}, { get: (_, key) => key === "then" ? undefined : PARAMETERS[String(key)] ?? operation }));
        const { status } = await handler(request, { params });
        const label = `${method} ${route} (${operation}) -> ${status}`;
        if (status === 403) refused += 1;
        if (state.outbound.length) problems.push(`${label} called ${state.outbound[0]}`);
        if (status >= 200 && status < 300) problems.push(`${label} answered`);
        // 404/405 means the request was rejected as malformed (or disabled outside staff-entry mode) before anything was read.
        else if (status !== 403 && status !== 404 && status !== 405 && !OWN_CREDENTIAL.has(route) && !STAFF_AUTH_ROUTES.has(route)) problems.push(label);
      }
    }
    // A route that only ever answered "malformed" was never shown to check who is asking.
    if (state.identityChecks === checksBefore && !OWN_CREDENTIAL.has(route) && !STAFF_AUTH_ROUTES.has(route)) problems.push(`${route} never checked the identity`);
  }
  assert.ok(refused > 300, `only ${refused} requests reached the identity check`);
  assert.deepEqual(problems, []);
});

test("the internal AI entry refuses a correctly signed store identity", async () => {
  const { verifyAiEdgeEnvelope } = await import("../lib/ai/django-edge");
  const secret = process.env.TERUISI_DJANGO_INTERNAL_SECRET!;
  const hex = (bytes: ArrayBuffer) => Buffer.from(bytes).toString("hex");
  const signed = async (principal: Record<string, unknown>) => {
    const raw = "{}";
    const sha = hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(raw)));
    const encoded = Buffer.from(JSON.stringify(principal)).toString("base64url");
    const timestamp = String(Math.floor(Date.now() / 1000));
    const canonical = ["v1", timestamp, "r1", "POST", "/api/ai/internal/edge", "", sha, encoded].join("\n");
    const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const request = new Request("http://localhost:3000/api/ai/internal/edge", {
      method: "POST", body: raw,
      headers: {
        "x-teruisi-timestamp": timestamp, "x-teruisi-request-id": "r1", "x-teruisi-principal": encoded,
        "x-teruisi-content-sha256": sha, "x-teruisi-signature": `v1=${hex(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(canonical)))}`,
      },
    });
    return verifyAiEdgeEnvelope(request, raw, secret);
  };
  const identity = { email: state.email, displayName: "店员", role: "viewer" };
  await signed({ ...identity, scope: null });
  const store = { ...none, stores: [STORE_A] };
  await assert.rejects(signed({ ...identity, scope: store }));
  await assert.rejects(signed({ ...identity, scope: store, pages: ["store-panorama"], canViewCost: false }));
});

// Opening a page is a deliberate act: only the audited 5-3 files may declare `storeScoped`.
const EXPECTED_STORE_SCOPED_FILES = [
  "app/api/netshop/insights-context/route.ts",
  "app/api/netshop/product-performance/route.ts",
  "app/api/netshop/products/route.ts",
  "app/api/netshop/promotion-insights/detail/route.ts",
  "app/api/netshop/promotion-insights/route.ts",
  "app/api/netshop/promotion-performance/items/route.ts",
  "app/api/netshop/promotion-performance/overview/route.ts",
  "app/api/netshop/promotion-performance/route.ts",
  "app/api/sales/category-analysis/detail/route.ts",
  "app/api/sales/category-analysis/route.ts",
  "app/api/sales/category-analysis/subdivisions/route.ts",
  "app/api/sales/shop-detail/route.ts",
  "app/netshop/panorama/api.ts",
  "app/netshop/products/api.ts",
  "lib/netshop/jd-batch3-read.ts",
];

test("only deliberately audited 5-3 files declare storeScoped", () => {
  const sources = (directory: string): string[] => readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const file = path.join(directory, entry.name);
    if (entry.isDirectory()) return sources(file);
    return /\.tsx?$/.test(entry.name) ? [file] : [];
  });
  const opened = ["app", "lib", "worker"].flatMap((directory) => sources(path.join(root, directory)))
    .filter((file) => /storeScoped\s*:/.test(readFileSync(file, "utf8")))
    .map((file) => path.relative(root, file))
    .sort();
  assert.deepEqual(opened, EXPECTED_STORE_SCOPED_FILES);
});

test("the store list for the settings page is read-only and for an unrestricted admin", () => {
  const route = readFileSync(new URL("../app/api/access-control/stores/route.ts", import.meta.url), "utf8");
  assert.match(route, /requireAppPrincipal\(\["admin"\]\);\n\s+requireUnrestrictedDataScope\(principal, "用户权限"\);/);
  assert.doesNotMatch(route, /export async function (POST|PUT|PATCH|DELETE)/);
});

