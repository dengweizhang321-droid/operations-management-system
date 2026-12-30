import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { register } from "node:module";
import test from "node:test";

const state = {
  email: "admin@example.test",
  user: {} as Record<string, unknown>,
};
(globalThis as typeof globalThis & { __importShopsTest?: unknown }).__importShopsTest = {
  env: { TERUISI_RUNTIME_ENV: "production" },
  state,
};

const stubs = {
  "cloudflare:workers": "data:text/javascript,export const env=globalThis.__importShopsTest.env;",
  "next/headers": "data:text/javascript,export async function headers(){return new Headers({host:'localhost:3000','oai-authenticated-user-email':globalThis.__importShopsTest.state.email});}export async function cookies(){return {get(){},getAll(){return []}};}",
};
register(`data:text/javascript,${encodeURIComponent(`
  const stubs = ${JSON.stringify(stubs)};
  export async function resolve(specifier, context, nextResolve) {
    return Object.hasOwn(stubs, specifier) ? { url: stubs[specifier], shortCircuit: true } : nextResolve(specifier, context);
  }
`)}`);

const reader = "http://127.0.0.1:18199";
process.env.TERUISI_DJANGO_ACCESS_CONTROL_READER_BASE_URL = reader;
process.env.TERUISI_DJANGO_ACCESS_CONTROL_WRITER_BASE_URL = "http://127.0.0.1:18200";
process.env.TERUISI_DJANGO_INTERNAL_SECRET = "import-shops-test-transport-secret-32-bytes";
globalThis.fetch = async (input: string | URL | Request) => {
  const url = String(input instanceof Request ? input.url : input);
  assert.equal(url, `${reader}/api/access-control/principal/resolve`);
  return Response.json(
    { user: state.user },
    { headers: { "x-access-control-revision": "1:aaaaaaaaaaaa" } },
  );
};

test("GET /api/netshop/import/shops returns only enabled whitelist fields with no local paths", async () => {
  state.user = {
    email: state.email,
    displayName: "管理员",
    role: "admin",
    status: "active",
    scope: null,
  };
  const { GET } = await import("../app/api/netshop/import/shops/route");
  const response = await GET();
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");

  const rawText = await response.text();
  assert.doesNotMatch(rawText, /\/Users\/|WorkflowVault|userDataDir|downloadDir|executablePath|profileDir|debugPort|browser/);

  const body = JSON.parse(rawText) as {
    jd: Array<{ storeKey: string; shopName: string; label: string }>;
    tmall: Array<{ storeKey: string; shopName: string; label: string }>;
  };

  const jdConfig = JSON.parse(readFileSync(new URL("../config/jd-store-accounts.json", import.meta.url), "utf8")) as {
    stores: Array<{ storeKey: string; shopName: string; enabled: boolean }>;
  };
  const tmallConfig = JSON.parse(readFileSync(new URL("../config/tmall-store-accounts.json", import.meta.url), "utf8")) as {
    stores: Array<{ storeKey: string; shopName: string; enabled: boolean }>;
  };

  assert.deepEqual(
    body.jd,
    jdConfig.stores
      .filter((row) => row.enabled)
      .map((row) => ({ storeKey: row.storeKey, shopName: row.shopName, label: row.shopName })),
  );
  assert.deepEqual(
    body.tmall,
    tmallConfig.stores
      .filter((row) => row.enabled)
      .map((row) => ({
        storeKey: row.storeKey,
        shopName: row.shopName,
        label: row.shopName.replace(/^天猫-/, ""),
      })),
  );
  for (const item of [...body.jd, ...body.tmall]) {
    assert.deepEqual(Object.keys(item).sort(), ["label", "shopName", "storeKey"]);
  }
});

test("GET /api/netshop/import/shops rejects non-admin and scoped accounts with 403", async () => {
  const { GET } = await import("../app/api/netshop/import/shops/route");

  state.user = {
    email: state.email,
    displayName: "运营员",
    role: "operator",
    status: "active",
    scope: null,
  };
  const operatorResp = await GET();
  assert.equal(operatorResp.status, 403);
  assert.equal(operatorResp.headers.get("cache-control"), "no-store");

  state.user = {
    email: state.email,
    displayName: "受限管理员",
    role: "admin",
    status: "active",
    scope: { warehouses: [], channels: [], platforms: ["京东"] },
  };
  const scopedAdminResp = await GET();
  assert.equal(scopedAdminResp.status, 403);
  assert.equal(scopedAdminResp.headers.get("cache-control"), "no-store");
});
