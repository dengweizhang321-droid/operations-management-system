export type ProxyHeaderGuardMode = "off" | "observe" | "enforce";

export type ProxyHeaderGuardLogger = {
  warn(message: string, detail?: string): void;
};

const VALID_MODES = new Set<ProxyHeaderGuardMode>(["off", "observe", "enforce"]);

const EXACT_PROXY_HEADERS = new Set<string>([
  "forwarded",
  "x-real-ip",
  "via",
]);

const PROXY_HEADER_PREFIX = "x-forwarded-";
const MAX_INVALID_MODE_WARNINGS = 64;
const warnedInvalidModes = new Set<string>();

/** Clear invalid-mode warning deduplication state (intended for unit tests). */
export function resetProxyHeaderGuardWarningsForTests(): void {
  warnedInvalidModes.clear();
}

/**
 * Determine the active proxy-header guard mode from TERUISI_PROXY_HEADER_GUARD.
 *
 * Invalid values fail safe to "off" so a typo never locks the local operator
 * out of the 3000 desktop portal; a warning is logged once per invalid value
 * without echoing raw text.
 */
export function resolveProxyHeaderGuardMode(
  rawValue: string | undefined,
  logger: ProxyHeaderGuardLogger = console,
): ProxyHeaderGuardMode {
  if (rawValue === undefined || rawValue === null) return "off";
  const normalized = String(rawValue).trim().toLowerCase();
  if (normalized === "") return "off";
  if (VALID_MODES.has(normalized as ProxyHeaderGuardMode)) {
    return normalized as ProxyHeaderGuardMode;
  }
  if (!warnedInvalidModes.has(normalized) && warnedInvalidModes.size < MAX_INVALID_MODE_WARNINGS) {
    warnedInvalidModes.add(normalized);
    logger.warn(
      "[proxy-header-guard] invalid TERUISI_PROXY_HEADER_GUARD value; falling back to off",
      JSON.stringify({
        reason: "invalid_mode",
        fallback: "off",
        allowed: ["off", "observe", "enforce"],
      }),
    );
  }
  return "off";
}

/**
 * Match only standard forwarding proxy headers.
 *
 * IMPORTANT: Never match `cf-connecting-ip` or any `cf-*` header. The local
 * Miniflare/workerd runtime injects `cf-connecting-ip: 127.0.0.1` even when
 * no proxy is present; rejecting on `cf-*` would lock out local access.
 */
export function isProxyForwardingHeader(name: string): boolean {
  const normalized = name.trim().toLowerCase();
  if (normalized === "" || normalized.startsWith("cf-")) return false;
  return EXACT_PROXY_HEADERS.has(normalized) || normalized.startsWith(PROXY_HEADER_PREFIX);
}

/**
 * Return sorted, deduplicated lowercase forwarding header names present on a
 * request. Header values are never inspected, stored, or logged.
 */
export function detectProxyForwardingHeaders(headers: Headers): string[] {
  const matched = new Set<string>();
  headers.forEach((_value, name) => {
    const normalized = name.trim().toLowerCase();
    if (isProxyForwardingHeader(normalized)) {
      matched.add(normalized);
    }
  });
  return [...matched].sort();
}

/**
 * Guard the local 3000 anonymous-admin portal against accidental reverse-proxy
 * forwarding.
 *
 * - "off": allow through immediately.
 * - "observe": log matched header names + pathname (never values) and allow.
 * - "enforce": log matched header names + pathname (never values) and return 404.
 */
export function evaluateProxyHeaderGuard(
  request: Request,
  rawMode: string | undefined,
  logger: ProxyHeaderGuardLogger = console,
): Response | null {
  const mode = resolveProxyHeaderGuardMode(rawMode, logger);
  if (mode === "off") return null;

  const matchedHeaders = detectProxyForwardingHeaders(request.headers);
  if (matchedHeaders.length === 0) return null;

  const pathname = new URL(request.url).pathname;
  logger.warn(
    mode === "enforce"
      ? "[proxy-header-guard] rejected request with forwarding headers"
      : "[proxy-header-guard] observed request with forwarding headers",
    JSON.stringify({
      mode,
      pathname,
      headers: matchedHeaders,
    }),
  );

  if (mode === "observe") return null;

  return new Response(null, {
    status: 404,
    headers: { "cache-control": "no-store" },
  });
}
