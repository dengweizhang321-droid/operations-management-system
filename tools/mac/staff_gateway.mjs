#!/usr/bin/env node
/**
 * Isolated HTTPS reverse-proxy gateway for the TERUISI staff entry.
 * Uses only Node built-in modules (zero third-party dependencies).
 *
 * Security invariants:
 * - Listens strictly on the configured LAN IP (never 0.0.0.0 or ::).
 * - Checks source IP against configured office CIDR blocks.
 * - Checks Host header matches configured publicHost (otherwise 421).
 * - Strictly normalizes request path and allows only config/staff-entry-routes.json.
 * - Strips all caller headers except a small allowlist (drops oai-*, x-teruisi-*,
 *   x-forwarded-*, forwarded, cf-*, via, x-real-ip, etc.), then injects
 *   x-teruisi-staff-gate and x-teruisi-staff-ip.
 * - Enforces 20 req/min/IP rate limit on login endpoints, 16 KB body cap, 95s timeout.
 * - Logs method, sanitized path (no query string), source IP, status, duration.
 */

import fs from "node:fs";
import http from "node:http";
import https from "node:https";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_ROUTES_PATH = path.resolve(HERE, "../../config/staff-entry-routes.json");
const MAX_BODY_BYTES = 16 * 1024;
const UPSTREAM_TIMEOUT_MS = 95_000;
const RATE_LIMIT_WINDOW_MS = 60_000;
const RATE_LIMIT_MAX_DEFAULT = 20;

const ALLOWED_HEADER_EXACT = new Set([
  "cookie",
  "content-type",
  "content-length",
  "user-agent",
  "if-none-match",
  "origin",
]);

function isAllowedIncomingHeader(name) {
  const lower = name.toLowerCase();
  if (ALLOWED_HEADER_EXACT.has(lower)) return true;
  if (lower.startsWith("accept")) return true;
  if (lower.startsWith("sec-fetch-")) return true;
  return false;
}

export function loadStaffRoutes(routesPath = DEFAULT_ROUTES_PATH) {
  const data = JSON.parse(fs.readFileSync(routesPath, "utf8"));
  return {
    exactRoutes: [...(data.exactRoutes ?? []), ...(data.reservedBatch53Routes ?? [])],
    prefixRoutes: data.prefixRoutes ?? [],
    rateLimitedPaths: new Set(data.rateLimitedPaths ?? []),
  };
}

export function normalizeGatewayPath(rawUrl) {
  if (typeof rawUrl !== "string" || !rawUrl.startsWith("/")) return null;
  const qIndex = rawUrl.indexOf("?");
  const rawPath = qIndex >= 0 ? rawUrl.slice(0, qIndex) : rawUrl;
  const hashIndex = rawPath.indexOf("#");
  if (hashIndex >= 0) return null;
  if (rawPath.length > 512) return null;
  if (/[\\\0\r\n\t]/.test(rawPath)) return null;
  if (rawPath.includes("//")) return null;
  if (/%2f|%5c|%25|%00/i.test(rawPath)) return null;
  if (rawPath.includes("..")) return null;
  let decoded;
  try {
    decoded = decodeURIComponent(rawPath);
  } catch {
    return null;
  }
  if (decoded.includes("..") || decoded.includes("//") || /[\\\0\r\n\t]/.test(decoded)) return null;
  if (/[\x00-\x1f\x7f]/.test(decoded)) return null;
  if (rawPath.length > 1 && rawPath.endsWith("/")) return rawPath.slice(0, -1);
  return rawPath;
}

const ALLOWED_STAFF_POST_PATHS = new Set([
  "/api/auth/logout",
  "/api/access-control/access-events",
]);

export function matchGatewayRoute(method, rawUrl, routes) {
  const upperMethod = String(method || "").toUpperCase();
  const normalized = normalizeGatewayPath(rawUrl);
  if (!normalized) return { allowed: false, cacheable: false, path: null };
  if (upperMethod !== "GET" && !(upperMethod === "POST" && ALLOWED_STAFF_POST_PATHS.has(normalized))) {
    return { allowed: false, cacheable: false, path: normalized };
  }
  for (const route of routes.exactRoutes) {
    if (route.method.toUpperCase() === upperMethod && route.path === normalized) {
      return { allowed: true, cacheable: false, path: normalized };
    }
  }
  for (const route of routes.prefixRoutes) {
    if (
      route.method.toUpperCase() === upperMethod
      && normalized.startsWith(route.pathPrefix)
      && normalized.length > route.pathPrefix.length
    ) {
      return { allowed: true, cacheable: Boolean(route.cacheable), path: normalized };
    }
  }
  return { allowed: false, cacheable: false, path: normalized };
}

function normalizeRemoteIp(rawIp) {
  if (!rawIp) return "";
  const trimmed = String(rawIp).trim();
  return trimmed.startsWith("::ffff:") ? trimmed.slice(7) : trimmed;
}

function ipv4ToInt(ip) {
  const parts = ip.split(".");
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return null;
    const n = Number(part);
    if (n < 0 || n > 255) return null;
    value = ((value << 8) | n) >>> 0;
  }
  return value;
}

function isAllZeroIp(ip) {
  const family = net.isIP(ip);
  if (family === 4) return ip === "0.0.0.0";
  if (family === 6) {
    // Handles ::, ::0, 0:0:0:0:0:0:0:0, 0000::0000, and ::ffff:0.0.0.0
    const normalized = normalizeRemoteIp(ip).toLowerCase();
    if (normalized === "0.0.0.0") return true;
    const stripped = normalized.split("%")[0];
    return /^[0:]+$/.test(stripped);
  }
  return true;
}

export function ipMatchesCidr(rawIp, cidr) {
  const ip = normalizeRemoteIp(rawIp);
  if (typeof cidr !== "string" || !cidr.trim()) return false;
  const slash = cidr.indexOf("/");
  const base = normalizeRemoteIp(slash >= 0 ? cidr.slice(0, slash) : cidr);
  if (net.isIPv4(ip) && net.isIPv4(base)) {
    if (slash < 0) return ip === base;
    const maskText = cidr.slice(slash + 1);
    if (!/^\d{1,2}$/.test(maskText)) return false;
    const bits = Number(maskText);
    if (!Number.isInteger(bits) || bits < 1 || bits > 32) return false;
    const mask = (0xffffffff << (32 - bits)) >>> 0;
    return (ipv4ToInt(ip) & mask) === (ipv4ToInt(base) & mask);
  }
  // Exact match fallback for IPv6 loopback/addresses (/128 or no slash).
  if (net.isIPv6(ip) && net.isIPv6(base)) {
    if (slash >= 0) {
      const maskText = cidr.slice(slash + 1);
      if (!/^\d{1,3}$/.test(maskText) || Number(maskText) !== 128) return false;
    }
    return ip.toLowerCase() === base.toLowerCase();
  }
  return false;
}

export function isIpAllowed(rawIp, allowedCidrs) {
  return allowedCidrs.some((cidr) => ipMatchesCidr(rawIp, cidr));
}

export function scrubHeaders(rawHeaders, { publicHost, gateSecret, clientIp }) {
  const out = {};
  for (const [key, value] of Object.entries(rawHeaders ?? {})) {
    if (value === undefined) continue;
    const lower = key.toLowerCase();
    if (!isAllowedIncomingHeader(lower)) continue;
    out[lower] = value;
  }
  out.host = publicHost;
  out["x-teruisi-staff-gate"] = gateSecret;
  out["x-teruisi-staff-ip"] = clientIp;
  return out;
}

function setSecurityHeaders(res, cacheable = false) {
  res.setHeader("Strict-Transport-Security", "max-age=31536000; includeSubDomains");
  res.setHeader("X-Content-Type-Options", "nosniff");
  res.setHeader("X-Frame-Options", "DENY");
  res.setHeader("Referrer-Policy", "no-referrer");
  if (!cacheable) {
    res.setHeader("Cache-Control", "no-store");
  }
}

function sendPlain(res, status, message, logFn) {
  setSecurityHeaders(res, false);
  res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
  res.end(JSON.stringify({ error: message }));
  if (logFn) logFn(status);
}

class SlidingWindowLimiter {
  constructor(limit, windowMs = RATE_LIMIT_WINDOW_MS) {
    this.limit = limit;
    this.windowMs = windowMs;
    this.hits = new Map();
  }

  allow(key, now = Date.now()) {
    const cutoff = now - this.windowMs;
    const entries = (this.hits.get(key) ?? []).filter((ts) => ts > cutoff);
    if (entries.length >= this.limit) {
      this.hits.set(key, entries);
      return false;
    }
    entries.push(now);
    this.hits.set(key, entries);
    if (this.hits.size > 10_000) {
      for (const [k, v] of this.hits) {
        const fresh = v.filter((ts) => ts > cutoff);
        if (fresh.length === 0) this.hits.delete(k);
        else this.hits.set(k, fresh);
      }
    }
    return true;
  }
}

export function validateGatewayConfig(config) {
  if (!config || typeof config !== "object") throw new Error("gateway config must be an object");
  const listenHost = String(config.listenHost ?? "").trim();
  if (!listenHost || net.isIP(listenHost) === 0 || isAllZeroIp(listenHost)) {
    throw new Error("listenHost must be an explicit non-wildcard IP address");
  }
  const listenPort = Number(config.listenPort ?? 8443);
  if (!Number.isInteger(listenPort) || listenPort < 1 || listenPort > 65535) {
    throw new Error("invalid listenPort");
  }
  const publicHost = String(config.publicHost ?? "").trim().toLowerCase();
  if (!publicHost) throw new Error("publicHost is required");
  const allowedCidrs = Array.isArray(config.allowedCidrs) ? config.allowedCidrs.map(String).filter(Boolean) : [];
  if (!allowedCidrs.length) throw new Error("allowedCidrs must be non-empty");
  const gateSecret = String(config.gateSecret ?? "");
  if (gateSecret.length < 32) throw new Error("gateSecret must be at least 32 characters");
  const upstreamHost = String(config.upstreamHost ?? "127.0.0.1").trim();
  const upstreamPort = Number(config.upstreamPort ?? 3100);
  if (!Number.isInteger(upstreamPort) || upstreamPort < 1 || upstreamPort > 65535) {
    throw new Error("invalid upstreamPort");
  }
  return {
    ...config,
    listenHost,
    listenPort,
    publicHost,
    allowedCidrs,
    gateSecret,
    upstreamHost,
    upstreamPort,
    maxBodyBytes: Number(config.maxBodyBytes ?? MAX_BODY_BYTES),
    upstreamTimeoutMs: Number(config.upstreamTimeoutMs ?? UPSTREAM_TIMEOUT_MS),
    rateLimitPerMinute: Number(config.rateLimitPerMinute ?? RATE_LIMIT_MAX_DEFAULT),
    routesPath: config.routesPath ?? DEFAULT_ROUTES_PATH,
    plainHttpForTests: Boolean(config.plainHttpForTests),
  };
}

export function createStaffGateway(rawConfig) {
  const config = validateGatewayConfig(rawConfig);
  const routes = loadStaffRoutes(config.routesPath);
  const limiter = new SlidingWindowLimiter(config.rateLimitPerMinute);
  const log = typeof config.log === "function"
    ? config.log
    : (record) => process.stdout.write(`${JSON.stringify(record)}\n`);

  const handleRequest = (req, res) => {
    const started = Date.now();
    const clientIp = normalizeRemoteIp(req.socket.remoteAddress ?? "");
    const rawUrl = String(req.url ?? "/");
    const method = String(req.method ?? "GET").toUpperCase();
    const safePathForLog = (() => {
      const idx = rawUrl.indexOf("?");
      const p = idx >= 0 ? rawUrl.slice(0, idx) : rawUrl;
      return p.replace(/[\r\n\t\x00-\x1f]/g, "").slice(0, 200);
    })();
    const emitLog = (status) => {
      log({
        at: new Date().toISOString(),
        ip: clientIp,
        method,
        path: safePathForLog,
        status,
        ms: Date.now() - started,
      });
    };

    if (!isIpAllowed(clientIp, config.allowedCidrs)) {
      return sendPlain(res, 403, "不在允许访问的办公室网段内", emitLog);
    }

    const requestHost = String(req.headers.host ?? "").trim().toLowerCase();
    if (requestHost !== config.publicHost) {
      return sendPlain(res, 421, "访问域名不匹配", emitLog);
    }

    const match = matchGatewayRoute(method, rawUrl, routes);
    if (!match.allowed) {
      return sendPlain(res, 404, "页面或接口不存在", emitLog);
    }

    if (routes.rateLimitedPaths.has(match.path) && !limiter.allow(clientIp)) {
      res.setHeader("Retry-After", "60");
      return sendPlain(res, 429, "请求过于频繁，请稍后再试", emitLog);
    }

    const declaredLength = Number(req.headers["content-length"] ?? 0);
    if (Number.isFinite(declaredLength) && declaredLength > config.maxBodyBytes) {
      return sendPlain(res, 413, "请求体超出上限", emitLog);
    }

    const chunks = [];
    let totalBytes = 0;
    let aborted = false;

    req.on("data", (chunk) => {
      if (aborted) return;
      totalBytes += chunk.length;
      if (totalBytes > config.maxBodyBytes) {
        aborted = true;
        sendPlain(res, 413, "请求体超出上限", emitLog);
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });

    req.on("error", () => {
      if (!res.headersSent) sendPlain(res, 400, "请求读取失败", emitLog);
    });

    req.on("end", () => {
      if (aborted || res.writableEnded) return;
      const body = chunks.length ? Buffer.concat(chunks) : undefined;
      const upstreamHeaders = scrubHeaders(req.headers, {
        publicHost: config.publicHost,
        gateSecret: config.gateSecret,
        clientIp,
      });
      if (body) upstreamHeaders["content-length"] = String(body.length);
      else delete upstreamHeaders["content-length"];

      const upstreamReq = http.request(
        {
          hostname: config.upstreamHost,
          port: config.upstreamPort,
          method,
          path: rawUrl,
          headers: upstreamHeaders,
          timeout: config.upstreamTimeoutMs,
        },
        (upstreamRes) => {
          setSecurityHeaders(res, match.cacheable);
          const headersOut = {};
          for (const [k, v] of Object.entries(upstreamRes.headers)) {
            if (v === undefined) continue;
            const lower = k.toLowerCase();
            if (lower === "connection" || lower === "transfer-encoding") continue;
            if (!match.cacheable && lower === "cache-control") continue;
            if (
              lower === "strict-transport-security"
              || lower === "x-content-type-options"
              || lower === "x-frame-options"
              || lower === "referrer-policy"
            ) {
              continue;
            }
            headersOut[k] = v;
          }
          const status = upstreamRes.statusCode ?? 502;
          res.writeHead(status, headersOut);
          upstreamRes.pipe(res);
          upstreamRes.on("end", () => emitLog(status));
        },
      );

      upstreamReq.on("timeout", () => {
        upstreamReq.destroy();
        if (!res.headersSent) sendPlain(res, 504, "上游服务响应超时", emitLog);
      });

      upstreamReq.on("error", () => {
        if (!res.headersSent) sendPlain(res, 502, "员工入口暂时不可用", emitLog);
      });

      if (body) upstreamReq.write(body);
      upstreamReq.end();
    });
  };

  if (config.plainHttpForTests) {
    return http.createServer(handleRequest);
  }
  const tlsOptions = {
    cert: fs.readFileSync(config.tlsCertPath),
    key: fs.readFileSync(config.tlsKeyPath),
    minVersion: "TLSv1.2",
  };
  return https.createServer(tlsOptions, handleRequest);
}

function readCliConfig() {
  const idx = process.argv.indexOf("--config");
  const configPath = idx >= 0 ? process.argv[idx + 1] : process.env.TERUISI_STAFF_GATEWAY_CONFIG;
  if (!configPath) throw new Error("Provide --config <path> or TERUISI_STAFF_GATEWAY_CONFIG");
  return JSON.parse(fs.readFileSync(configPath, "utf8"));
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  const config = validateGatewayConfig(readCliConfig());
  const server = createStaffGateway(config);
  server.on("error", (err) => {
    process.stderr.write(`${JSON.stringify({ at: new Date().toISOString(), event: "gateway_error", error: err.message })}\n`);
    process.exit(1);
  });
  server.listen(config.listenPort, config.listenHost, () => {
    process.stdout.write(`${JSON.stringify({
      at: new Date().toISOString(),
      event: "gateway_listening",
      host: config.listenHost,
      port: config.listenPort,
      publicHost: config.publicHost,
    })}\n`);
  });
}
