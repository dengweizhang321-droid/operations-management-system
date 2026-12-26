import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  detectProxyForwardingHeaders,
  evaluateProxyHeaderGuard,
  isProxyForwardingHeader,
  resetProxyHeaderGuardWarningsForTests,
  resolveProxyHeaderGuardMode,
  type ProxyHeaderGuardLogger,
} from "../worker/proxy-header-guard.ts";
import { decideLocalDirectAccess } from "../lib/auth/local-direct-access.ts";

function createCaptureLogger() {
  const entries: Array<{ message: string; detail?: string }> = [];
  const logger: ProxyHeaderGuardLogger = {
    warn(message: string, detail?: string) {
      entries.push({ message, detail });
    },
  };
  return { entries, logger };
}

function makeRequest(pathname: string, headers: Record<string, string> = {}) {
  return new Request(`http://127.0.0.1:3000${pathname}`, { headers });
}

test("mode resolution defaults to off and safely falls back with deduplicated warning on invalid values", () => {
  resetProxyHeaderGuardWarningsForTests();
  const { entries, logger } = createCaptureLogger();
  assert.equal(resolveProxyHeaderGuardMode(undefined, logger), "off");
  assert.equal(resolveProxyHeaderGuardMode("", logger), "off");
  assert.equal(resolveProxyHeaderGuardMode("   ", logger), "off");
  assert.equal(resolveProxyHeaderGuardMode("off", logger), "off");
  assert.equal(resolveProxyHeaderGuardMode(" OBSERVE ", logger), "observe");
  assert.equal(resolveProxyHeaderGuardMode("Enforce", logger), "enforce");
  assert.equal(entries.length, 0);

  for (const invalid of ["invalid", "true", "1", "enfoce", "secret-token-value-123"]) {
    const cap = createCaptureLogger();
    assert.equal(resolveProxyHeaderGuardMode(invalid, cap.logger), "off", invalid);
    assert.equal(resolveProxyHeaderGuardMode(` ${invalid.toUpperCase()} `, cap.logger), "off", `${invalid} repeat`);
    assert.equal(cap.entries.length, 1, `expected deduplicated single warning for ${invalid}`);
    const combined = `${cap.entries[0].message} ${cap.entries[0].detail ?? ""}`;
    assert.doesNotMatch(combined, /secret-token-value-123/i);
    assert.match(combined, /off/);
  }
});

test("only forwarding headers are matched and cf-* headers are strictly ignored", () => {
  const matched = [
    "forwarded",
    "Forwarded",
    "x-real-ip",
    "X-Real-IP",
    "via",
    "Via",
    "x-forwarded-for",
    "X-Forwarded-For",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-forwarded-port",
    "x-forwarded-prefix",
    "x-forwarded-server",
    "x-forwarded-ssl",
    "x-forwarded-custom",
  ];
  for (const name of matched) {
    assert.equal(isProxyForwardingHeader(name), true, `should match ${name}`);
  }

  const ignored = [
    "cf-connecting-ip",
    "CF-Connecting-IP",
    "cf-connecting-ipv6",
    "cf-ray",
    "cf-ipcountry",
    "cf-visitor",
    "cf-worker",
    "cf-ew-via",
    "host",
    "user-agent",
    "accept",
    "origin",
    "sec-fetch-site",
    "x-teruisi-local-health",
    "x-teruisi-local-scheduled",
    "x-forwarded",
  ];
  for (const name of ignored) {
    assert.equal(isProxyForwardingHeader(name), false, `must ignore ${name}`);
  }
});

test("off mode allows forwarding headers without logging", () => {
  const { entries, logger } = createCaptureLogger();
  const req = makeRequest("/api/auth/me?secret=query", {
    "x-forwarded-for": "203.0.113.9",
    forwarded: "for=203.0.113.9",
    "x-real-ip": "203.0.113.9",
    via: "1.1 tunnel",
  });
  assert.equal(evaluateProxyHeaderGuard(req, "off", logger), null);
  assert.equal(evaluateProxyHeaderGuard(req, undefined, logger), null);
  assert.equal(entries.length, 0);
});

test("observe mode logs header names and pathname only (never values or query) and allows through", () => {
  const { entries, logger } = createCaptureLogger();
  const sensitiveIp = "203.0.113.77";
  const sensitiveVia = "1.1 private-frp-proxy-secret";
  const sensitiveQuery = "token=DO_NOT_LOG_THIS";
  const req = makeRequest(`/api/sales/overview?${sensitiveQuery}`, {
    "cf-connecting-ip": "127.0.0.1",
    "cf-ray": "abc123-LAX",
    Via: sensitiveVia,
    "X-Forwarded-Host": "public.example.com",
    "X-Forwarded-For": sensitiveIp,
    "X-Real-IP": sensitiveIp,
    Forwarded: `for=${sensitiveIp};proto=https`,
  });

  const response = evaluateProxyHeaderGuard(req, "observe", logger);
  assert.equal(response, null);
  assert.equal(entries.length, 1);

  const combined = `${entries[0].message} ${entries[0].detail ?? ""}`;
  assert.doesNotMatch(combined, new RegExp(sensitiveIp));
  assert.doesNotMatch(combined, /private-frp-proxy-secret/);
  assert.doesNotMatch(combined, /public\.example\.com/);
  assert.doesNotMatch(combined, /DO_NOT_LOG_THIS/);
  assert.doesNotMatch(combined, /cf-connecting-ip/i);
  assert.doesNotMatch(combined, /cf-ray/i);

  const detail = JSON.parse(entries[0].detail ?? "{}");
  assert.deepEqual(detail, {
    mode: "observe",
    pathname: "/api/sales/overview",
    headers: ["forwarded", "via", "x-forwarded-for", "x-forwarded-host", "x-real-ip"],
  });
});

test("observe mode stays completely silent for normal local requests carrying cf-* headers", () => {
  const { entries, logger } = createCaptureLogger();
  const req = makeRequest("/", {
    "cf-connecting-ip": "127.0.0.1",
    "cf-ray": "1234567890-LOCAL",
    "cf-ipcountry": "CN",
    "cf-visitor": '{"scheme":"http"}',
  });
  assert.equal(evaluateProxyHeaderGuard(req, "observe", logger), null);
  assert.equal(entries.length, 0);
});

test("enforce mode allows normal local requests carrying cf-connecting-ip: 127.0.0.1 and other cf-* headers", () => {
  const { entries, logger } = createCaptureLogger();
  const req = makeRequest("/api/auth/me", {
    host: "127.0.0.1:3000",
    "cf-connecting-ip": "127.0.0.1",
    "cf-connecting-ipv6": "::1",
    "cf-ray": "local-ray-id",
    "cf-worker": "teruisi-local",
  });
  assert.equal(evaluateProxyHeaderGuard(req, "enforce", logger), null);
  assert.equal(entries.length, 0);
});

test("enforce mode returns 404 with no-store for every forwarding header variant without logging values", async () => {
  const variants: Array<[string, string]> = [
    ["forwarded", "for=198.51.100.1"],
    ["x-forwarded-for", "198.51.100.2"],
    ["x-forwarded-host", "evil.example"],
    ["x-forwarded-proto", "https"],
    ["x-forwarded-port", "443"],
    ["x-forwarded-prefix", "/admin"],
    ["x-forwarded-server", "nginx-1"],
    ["x-forwarded-ssl", "on"],
    ["x-real-ip", "198.51.100.3"],
    ["via", "1.1 caddy"],
    ["x-forwarded-for", ""],
  ];

  for (const [headerName, headerValue] of variants) {
    const { entries, logger } = createCaptureLogger();
    const req = makeRequest("/api/auth/me?secret=nope", {
      "cf-connecting-ip": "127.0.0.1",
      [headerName]: headerValue,
    });
    const response = evaluateProxyHeaderGuard(req, "enforce", logger);
    assert.ok(response, `expected 404 for ${headerName}`);
    assert.equal(response.status, 404);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.equal(await response.text(), "");
    assert.equal(entries.length, 1);

    const detail = JSON.parse(entries[0].detail ?? "{}");
    assert.deepEqual(detail, {
      mode: "enforce",
      pathname: "/api/auth/me",
      headers: [headerName.toLowerCase()],
    });
    if (headerValue) {
      assert.ok(!(entries[0].detail ?? "").includes(headerValue), `value leaked for ${headerName}`);
    }
    assert.ok(!(entries[0].detail ?? "").includes("secret=nope"));
  }
});

test("detectProxyForwardingHeaders returns sorted unique lowercase names", () => {
  const headers = new Headers();
  headers.append("X-Forwarded-For", "1.1.1.1");
  headers.append("x-forwarded-for", "2.2.2.2");
  headers.append("Via", "1.1 p");
  headers.append("CF-Connecting-IP", "127.0.0.1");
  headers.append("Forwarded", "for=1.1.1.1");
  assert.deepEqual(detectProxyForwardingHeaders(headers), ["forwarded", "via", "x-forwarded-for"]);
});

test("worker/index.ts wires proxy guard after loopback check, before routes, and preserves local direct access", async () => {
  const source = await readFile(new URL("../worker/index.ts", import.meta.url), "utf8");
  const dts = await readFile(new URL("../cloudflare-runtime.d.ts", import.meta.url), "utf8");

  assert.match(source, /import \{ evaluateProxyHeaderGuard \} from "\.\/proxy-header-guard";/);
  assert.match(source, /TERUISI_PROXY_HEADER_GUARD\?: string;/);
  assert.match(dts, /TERUISI_PROXY_HEADER_GUARD\?: string;/);

  const loopbackAt = source.indexOf("!allowsLoopbackDevelopmentRequest(request, env)");
  const guardAt = source.indexOf("evaluateProxyHeaderGuard(request, env.TERUISI_PROXY_HEADER_GUARD)");
  const livenessAt = source.indexOf("if (url.pathname === localLivenessPath)");
  const handlerAt = source.indexOf("await handler.fetch(request, env, ctx);");

  assert.ok(loopbackAt >= 0, "loopback guard must stay intact");
  assert.ok(guardAt > loopbackAt, "proxy header guard must run after loopback guard");
  assert.ok(livenessAt > guardAt, "proxy header guard must run before local health/scheduled endpoints");
  assert.ok(handlerAt > guardAt, "proxy header guard must run before app router handler");
  assert.match(source, /if \(proxyHeaderRejection\) return proxyHeaderRejection;/);
  assert.match(source, /localDirectAccessRequested\(env\)/);
});

test("staff/production/compiled modes can never reach LOCAL_DIRECT_ACCESS_PRINCIPAL", async () => {
  const allRoles = ["viewer", "analyst", "operator", "admin"];
  const staffContexts = [
    { enabled: "false", runtimeEnvironment: "development", viteDevelopment: false, viteProduction: true, localBuild: false },
    { enabled: "false", runtimeEnvironment: "production", viteDevelopment: false, viteProduction: true, localBuild: false },
    { enabled: undefined, runtimeEnvironment: "production", viteDevelopment: false, viteProduction: true, localBuild: false },
    { enabled: "true", runtimeEnvironment: "production", viteDevelopment: false, viteProduction: true, localBuild: true },
    { enabled: "true", runtimeEnvironment: "development", viteDevelopment: false, viteProduction: true, localBuild: false },
    { enabled: "true", runtimeEnvironment: "development", viteDevelopment: true, viteProduction: true, localBuild: false },
  ];

  for (const ctx of staffContexts) {
    assert.equal(decideLocalDirectAccess(allRoles, ctx), "disabled");
  }

  const authSource = await readFile(new URL("../lib/auth/authorization.ts", import.meta.url), "utf8");
  assert.doesNotMatch(authSource, /export\s+const\s+LOCAL_DIRECT_ACCESS_PRINCIPAL/);
  const returnMatches = [...authSource.matchAll(/return\s+LOCAL_DIRECT_ACCESS_PRINCIPAL;/g)];
  assert.equal(returnMatches.length, 1, "LOCAL_DIRECT_ACCESS_PRINCIPAL must only be returned at one guarded site");
  const returnIndex = returnMatches[0].index ?? -1;
  const gateIndex = authSource.lastIndexOf('if (localAccess === "allowed")', returnIndex);
  const hostCheckIndex = authSource.lastIndexOf("isLoopbackRequestHost(", returnIndex);
  assert.ok(gateIndex >= 0 && hostCheckIndex > gateIndex && returnIndex > hostCheckIndex);

  const workerSource = await readFile(new URL("../worker/index.ts", import.meta.url), "utf8");
  assert.doesNotMatch(workerSource, /LOCAL_DIRECT_ACCESS_PRINCIPAL/);
});
