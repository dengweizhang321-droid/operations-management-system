import routeConfig from "@/config/staff-entry-routes.json";

export const STAFF_SESSION_COOKIE_NAME = "__Host-teruisi_staff";
export const STAFF_NONCE_COOKIE_NAME = "__Host-teruisi_staff_nonce";
export const STAFF_GATE_HEADER = "x-teruisi-staff-gate";
export const STAFF_IP_HEADER = "x-teruisi-staff-ip";

export type StaffRouteEnv = {
  TERUISI_ENTRY_MODE?: unknown;
  TERUISI_LOCAL_DIRECT_ACCESS?: unknown;
  VITE_TERUISI_LOCAL_BUILD?: unknown;
  TERUISI_STAFF_GATE_SECRET?: unknown;
  TERUISI_STAFF_PUBLIC_ORIGIN?: unknown;
};

type ExactRoute = { method: string; path: string };
type PrefixRoute = { method: string; pathPrefix: string; cacheable?: boolean };

const exactRoutes: readonly ExactRoute[] = [
  ...(routeConfig.exactRoutes as ExactRoute[]),
  ...(routeConfig.reservedBatch53Routes as ExactRoute[]),
];
const prefixRoutes: readonly PrefixRoute[] = routeConfig.prefixRoutes as PrefixRoute[];

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

export function isStaffEntryMode(env: StaffRouteEnv): boolean {
  return text(env.TERUISI_ENTRY_MODE).toLowerCase() === "staff";
}

export function isStaffEntryMisconfigured(env: StaffRouteEnv, viteLocalBuild = false): boolean {
  const localDirect = text(env.TERUISI_LOCAL_DIRECT_ACCESS).toLowerCase() === "true";
  const localBuild = viteLocalBuild || text(env.VITE_TERUISI_LOCAL_BUILD).toLowerCase() === "true";
  return localDirect || localBuild;
}

export function getStaffPublicOrigin(env: StaffRouteEnv): string | null {
  const raw = text(env.TERUISI_STAFF_PUBLIC_ORIGIN);
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.search || parsed.hash) {
      return null;
    }
    if (parsed.pathname !== "/" && parsed.pathname !== "") return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

/**
 * Reject path traversal, duplicate slashes, encoded slashes/backslashes,
 * double encoding, null bytes, or control characters before allowlist checks.
 */
export function normalizeStaffPath(rawTarget: string): string | null {
  const qIndex = rawTarget.indexOf("?");
  const rawPath = qIndex >= 0 ? rawTarget.slice(0, qIndex) : rawTarget;
  if (!rawPath.startsWith("/") || rawPath.length > 512) return null;
  if (/[\\\0\r\n\t]/.test(rawPath)) return null;
  if (rawPath.includes("//")) return null;
  if (/%2f|%5c|%25|%00/i.test(rawPath)) return null;
  if (rawPath.includes("..")) return null;
  let decoded: string;
  try {
    decoded = decodeURIComponent(rawPath);
  } catch {
    return null;
  }
  if (decoded !== rawPath && (decoded.includes("..") || decoded.includes("//") || /[\\\0\r\n\t]/.test(decoded))) {
    return null;
  }
  if (/[\x00-\x1f\x7f]/.test(decoded)) return null;
  if (rawPath.length > 1 && rawPath.endsWith("/")) return rawPath.slice(0, -1);
  return rawPath;
}

const ALLOWED_STAFF_POST_PATHS = new Set([
  "/api/auth/logout",
  "/api/access-control/access-events",
]);

export function matchStaffRoute(method: string, rawTarget: string): { allowed: boolean; cacheable: boolean; path: string | null } {
  const upperMethod = method.toUpperCase();
  const path = normalizeStaffPath(rawTarget);
  if (!path) return { allowed: false, cacheable: false, path: null };
  // Staff entry permits only GET and explicitly allowlisted POST routes.
  if (upperMethod !== "GET" && !(upperMethod === "POST" && ALLOWED_STAFF_POST_PATHS.has(path))) {
    return { allowed: false, cacheable: false, path };
  }
  for (const route of exactRoutes) {
    if (route.method.toUpperCase() === upperMethod && route.path === path) {
      return { allowed: true, cacheable: false, path };
    }
  }
  for (const route of prefixRoutes) {
    if (route.method.toUpperCase() === upperMethod && path.startsWith(route.pathPrefix) && path.length > route.pathPrefix.length) {
      return { allowed: true, cacheable: Boolean(route.cacheable), path };
    }
  }
  return { allowed: false, cacheable: false, path };
}

function timingSafeEqualString(a: string, b: string): boolean {
  const encoder = new TextEncoder();
  const bytesA = encoder.encode(a);
  const bytesB = encoder.encode(b);
  if (bytesA.byteLength !== bytesB.byteLength || bytesA.byteLength === 0) return false;
  let diff = 0;
  for (let i = 0; i < bytesA.byteLength; i += 1) diff |= bytesA[i] ^ bytesB[i];
  return diff === 0;
}

export function verifyStaffGateHeader(request: Request, env: StaffRouteEnv): boolean {
  const expected = text(env.TERUISI_STAFF_GATE_SECRET);
  if (expected.length < 16) return false;
  const supplied = request.headers.get(STAFF_GATE_HEADER)?.trim() ?? "";
  return timingSafeEqualString(supplied, expected);
}

export function readCookieValue(cookieHeader: string | null | undefined, name: string): string | null {
  if (!cookieHeader) return null;
  for (const part of cookieHeader.split(";")) {
    const idx = part.indexOf("=");
    if (idx <= 0) continue;
    const key = part.slice(0, idx).trim();
    if (key === name) {
      const value = part.slice(idx + 1).trim();
      return value ? value : null;
    }
  }
  return null;
}

export function applyStaffSecurityHeaders(headers: Headers, cacheable: boolean): void {
  headers.set("strict-transport-security", "max-age=31536000; includeSubDomains");
  headers.set("x-content-type-options", "nosniff");
  headers.set("x-frame-options", "DENY");
  headers.set("referrer-policy", "no-referrer");
  if (!cacheable) headers.set("cache-control", "no-store");
}
