import assert from "node:assert/strict";
import http from "node:http";
import test from "node:test";

import {
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  matchStaffRoute,
  verifyStaffGateHeader,
} from "@/lib/auth/staff-entry";
import { isSameOriginWriteRequest } from "@/lib/http/same-origin";
import {
  createStaffGateway,
  ipMatchesCidr,
  normalizeGatewayPath,
  scrubHeaders,
  validateGatewayConfig,
} from "@/tools/mac/staff_gateway.mjs";

const GATE_SECRET = "g".repeat(40);
const PUBLIC_HOST = "ops.example.test:8443";

function listen(server: http.Server): Promise<number> {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      assert.ok(addr && typeof addr === "object");
      resolve(addr.port);
    });
  });
}

function close(server: http.Server): Promise<void> {
  server.closeAllConnections?.();
  return new Promise((resolve) => server.close(() => resolve()));
}

function requestRaw(port: number, opts: {
  method?: string;
  path: string;
  headers?: Record<string, string>;
  body?: string;
}): Promise<{ status: number; headers: http.IncomingHttpHeaders; body: string }> {
  return new Promise((resolve, reject) => {
    const req = http.request({
      host: "127.0.0.1",
      port,
      method: opts.method ?? "GET",
      path: opts.path,
      headers: { ...(opts.headers ?? {}), connection: "close" },
    }, (res) => {
      const chunks: Buffer[] = [];
      res.on("data", (chunk) => chunks.push(chunk));
      res.on("end", () => resolve({
        status: res.statusCode ?? 0,
        headers: res.headers,
        body: Buffer.concat(chunks).toString("utf8"),
      }));
    });
    req.on("error", reject);
    if (opts.body) req.write(opts.body);
    req.end();
  });
}

test("shared staff route allowlist matches Worker and blocks dangerous paths", () => {
  for (const [method, path] of [
    ["GET", "/"],
    ["GET", "/staff-login"],
    ["GET", "/assets/app-123.js"],
    ["GET", "/favicon.ico"],
    ["GET", "/api/auth/me"],
    ["GET", "/api/auth/dingtalk/start"],
    ["GET", "/api/auth/dingtalk/callback?code=abc&state=xyz"],
    ["POST", "/api/auth/logout"],
  ] as const) {
    assert.equal(matchStaffRoute(method, path).allowed, true, `${method} ${path}`);
  }
  assert.equal(matchStaffRoute("GET", "/assets/app-123.js").cacheable, true);
  assert.equal(matchStaffRoute("GET", "/api/auth/me").cacheable, false);

  for (const [method, path] of [
    ["GET", "/@fs/etc/passwd"],
    ["GET", "/lib/auth/authorization.ts"],
    ["GET", "/config/jd-store-accounts.json"],
    ["GET", "/cdn-cgi/explorer"],
    ["GET", "/cdn-cgi/explorer/api"],
    ["GET", "/_teruisi/local/health/live"],
    ["GET", "/mcp"],
    ["POST", "/api/sales/import"],
    ["GET", "/api/inventory/list"],
    ["GET", "/api/ai/chat"],
    ["GET", "/api/auth/logout"],
    ["POST", "/api/auth/me"],
    ["GET", "/assets/../config/jd-store-accounts.json"],
    ["GET", "/assets//app.js"],
    ["GET", "/assets/%2fsecret"],
    ["GET", "/assets/%5csecret"],
    ["GET", "/assets/a\\b"],
    ["GET", "/assets/%252e%252e"],
  ] as const) {
    assert.equal(matchStaffRoute(method, path).allowed, false, `${method} ${path}`);
    assert.equal(Boolean(normalizeGatewayPath(path) && matchStaffRoute(method, path).allowed), false, `gw ${method} ${path}`);
  }
});

test("gateway config refuses wildcard listenHost and weak gateSecret", () => {
  assert.throws(() => validateGatewayConfig({
    listenHost: "0.0.0.0", publicHost: PUBLIC_HOST, allowedCidrs: ["127.0.0.1/32"], gateSecret: GATE_SECRET,
  }));
  assert.throws(() => validateGatewayConfig({
    listenHost: "::", publicHost: PUBLIC_HOST, allowedCidrs: ["127.0.0.1/32"], gateSecret: GATE_SECRET,
  }));
  assert.throws(() => validateGatewayConfig({
    listenHost: "127.0.0.1", publicHost: PUBLIC_HOST, allowedCidrs: ["127.0.0.1/32"], gateSecret: "short",
  }));
});

test("CIDR check handles IPv4 and IPv4-mapped IPv6", () => {
  assert.equal(ipMatchesCidr("192.168.10.25", "192.168.10.0/24"), true);
  assert.equal(ipMatchesCidr("::ffff:192.168.10.25", "192.168.10.0/24"), true);
  assert.equal(ipMatchesCidr("192.168.11.25", "192.168.10.0/24"), false);
});

test("header scrubbing drops spoofed identity and proxy headers and injects gate headers", () => {
  const scrubbed = scrubHeaders({
    cookie: "__Host-teruisi_staff=tok",
    accept: "application/json",
    "oai-authenticated-user-email": "admin@example.com",
    "x-teruisi-principal": "spoof",
    "x-teruisi-staff-gate": "fake",
    "x-forwarded-for": "1.2.3.4",
    forwarded: "for=1.2.3.4",
    "cf-connecting-ip": "9.9.9.9",
    via: "proxy",
    "x-real-ip": "8.8.8.8",
  }, { publicHost: PUBLIC_HOST, gateSecret: GATE_SECRET, clientIp: "192.168.1.20" });

  assert.equal(scrubbed.cookie, "__Host-teruisi_staff=tok");
  assert.equal(scrubbed.host, PUBLIC_HOST);
  assert.equal(scrubbed["x-teruisi-staff-gate"], GATE_SECRET);
  assert.equal(scrubbed["x-teruisi-staff-ip"], "192.168.1.20");
  for (const dropped of [
    "oai-authenticated-user-email", "x-teruisi-principal", "x-forwarded-for", "forwarded", "cf-connecting-ip", "via", "x-real-ip",
  ]) {
    assert.equal(dropped in scrubbed, false, dropped);
  }
});

test("staff gateway enforces Host, allowlist, header scrubbing, security headers, rate limit, body cap, and log redaction", async () => {
  const logs: Array<Record<string, unknown>> = [];
  let seenHeaders: http.IncomingHttpHeaders = {};
  const upstream = http.createServer((req, res) => {
    seenHeaders = req.headers;
    res.writeHead(200, { "Content-Type": "application/json", "Cache-Control": "public, max-age=3600" });
    res.end(JSON.stringify({ ok: true }));
  });
  const upstreamPort = await listen(upstream);
  let gateway: http.Server | undefined;
  try {
    gateway = createStaffGateway({
      listenHost: "127.0.0.1",
      listenPort: 8443,
      publicHost: PUBLIC_HOST,
      allowedCidrs: ["127.0.0.1/32"],
      upstreamHost: "127.0.0.1",
      upstreamPort,
      gateSecret: GATE_SECRET,
      rateLimitPerMinute: 2,
      plainHttpForTests: true,
      log: (record: Record<string, unknown>) => logs.push(record),
    });
    const gwPort = await listen(gateway);
    // Host mismatch -> 421
    const badHost = await requestRaw(gwPort, { path: "/api/auth/me", headers: { host: "evil.example" } });
    assert.equal(badHost.status, 421);

    // Forbidden paths -> 404
    for (const p of ["/@fs/secret", "/cdn-cgi/explorer", "/_teruisi/local/health/live", "/mcp", "/api/sales/import"]) {
      const res = await requestRaw(gwPort, { path: p, headers: { host: PUBLIC_HOST } });
      assert.equal(res.status, 404, p);
    }

    // Valid call strips spoofed headers, sets security headers, redacts query string from logs
    const ok = await requestRaw(gwPort, {
      path: "/api/auth/dingtalk/callback?code=TOPSECRET&state=S1",
      headers: {
        host: PUBLIC_HOST,
        "oai-authenticated-user-email": "admin@example.com",
        "x-teruisi-staff-gate": "wrong-gate",
        "x-teruisi-principal": "spoof",
      },
    });
    assert.equal(ok.status, 200);
    assert.equal(seenHeaders.host, PUBLIC_HOST);
    assert.equal(seenHeaders["x-teruisi-staff-gate"], GATE_SECRET);
    assert.equal("oai-authenticated-user-email" in seenHeaders, false);
    assert.equal("x-teruisi-principal" in seenHeaders, false);
    assert.equal(ok.headers["x-frame-options"], "DENY");
    assert.equal(ok.headers["x-content-type-options"], "nosniff");
    assert.equal(ok.headers["referrer-policy"], "no-referrer");
    assert.match(String(ok.headers["strict-transport-security"]), /max-age=/);
    assert.equal(ok.headers["cache-control"], "no-store");
    assert.equal(logs.some((l) => String(l.path).includes("TOPSECRET")), false);

    // Assets keep cache-control
    const asset = await requestRaw(gwPort, { path: "/assets/main.js", headers: { host: PUBLIC_HOST } });
    assert.equal(asset.status, 200);
    assert.match(String(asset.headers["cache-control"]), /max-age=/);

    // Body over 16KB -> 413
    const tooBig = await requestRaw(gwPort, {
      method: "POST",
      path: "/api/auth/logout",
      headers: { host: PUBLIC_HOST, "content-type": "application/json" },
      body: "a".repeat(17 * 1024),
    });
    assert.equal(tooBig.status, 413);

    // Rate limit on login endpoint -> 429 on 3rd request (callback + logout already hit 2)
    const limited = await requestRaw(gwPort, { path: "/api/auth/dingtalk/start", headers: { host: PUBLIC_HOST } });
    assert.equal(limited.status, 429);
  } finally {
    if (gateway) await close(gateway);
    await close(upstream);
  }
});

test("staff entry mode checks gate header, misconfig guard, and public-origin same-origin validation", () => {
  assert.equal(isStaffEntryMode({ TERUISI_ENTRY_MODE: "staff" }), true);
  assert.equal(isStaffEntryMode({}), false);
  assert.equal(isStaffEntryMisconfigured({ TERUISI_LOCAL_DIRECT_ACCESS: "true" }), true);
  assert.equal(isStaffEntryMisconfigured({ VITE_TERUISI_LOCAL_BUILD: "true" }), true);
  assert.equal(isStaffEntryMisconfigured({ TERUISI_LOCAL_DIRECT_ACCESS: "false" }, false), false);

  const goodReq = new Request("http://127.0.0.1:3100/api/auth/logout", {
    method: "POST",
    headers: { "x-teruisi-staff-gate": GATE_SECRET, origin: "https://ops.example.test:8443", "sec-fetch-site": "same-origin" },
  });
  const badGateReq = new Request("http://127.0.0.1:3100/api/auth/logout", { method: "POST" });
  assert.equal(verifyStaffGateHeader(goodReq, { TERUISI_STAFF_GATE_SECRET: GATE_SECRET }), true);
  assert.equal(verifyStaffGateHeader(badGateReq, { TERUISI_STAFF_GATE_SECRET: GATE_SECRET }), false);

  assert.equal(isSameOriginWriteRequest(goodReq, { expectedOrigin: "https://ops.example.test:8443" }), true);
  assert.equal(isSameOriginWriteRequest(goodReq, { expectedOrigin: "https://other.example.test" }), false);
});
