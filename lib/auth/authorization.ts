import { getChatGPTUser } from "@/app/chatgpt-auth";
import { env } from "cloudflare:workers";
import { headers } from "next/headers";
import {
  ACCESS_CONTROL_RESOLVE_PATH,
  AccessControlServiceError,
  createDjangoAccessControlService,
} from "@/lib/django/access-control-service";
import {
  decideLocalDirectAccess,
  isLoopbackRequestHost,
} from "@/lib/auth/local-direct-access";
import { isPageId, type PageId } from "@/lib/auth/page-catalog";
import {
  STAFF_SESSION_COOKIE_NAME,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  readCookieValue,
} from "@/lib/auth/staff-entry";

export const BOOTSTRAP_ADMIN_EMAIL = "dengweizhang321@gmail.com";

const LOCAL_DIRECT_ACCESS_PRINCIPAL: AppPrincipal = {
  email: "local-admin@teruisi.local",
  displayName: "本地管理员",
  role: "admin",
  scope: null,
};

export const appRoles = ["viewer", "analyst", "operator", "admin"] as const;
export type AppRole = (typeof appRoles)[number];

export type AppDataScope = {
  warehouses: string[];
  channels: string[];
  platforms: string[];
  /** Present only on store-bound accounts, whose three other lists are empty. */
  stores?: string[];
} | null;

export type AppPrincipal = {
  email: string;
  displayName: string;
  role: AppRole;
  scope: AppDataScope;
  /** Set only on store-bound accounts; every other account is not limited by them. */
  pages?: PageId[];
  canViewCost?: boolean;
};

export type AppPrincipalRequirement = {
  /**
   * How a route opens itself to store-bound accounts. A route that sets it must
   * also limit what it reads to `resolvePrincipalStores(principal.scope.stores)`;
   * `scope.stores` itself still lists stores disabled since. Without it they get 403.
   */
  storeScoped?: { page: PageId | readonly PageId[] };
};

function hasGrantedStorePage(granted: readonly PageId[], required: PageId | readonly PageId[] | undefined): boolean {
  if (!required) return false;
  if (typeof required === "string") return granted.includes(required);
  return required.some((page) => granted.includes(page));
}

export class AuthorizationError extends Error {
  readonly status: 401 | 403 | 503;
  readonly code: "authentication_required" | "access_denied" | "insufficient_role" | "service_unavailable";

  constructor(
    status: 401 | 403 | 503,
    code: AuthorizationError["code"],
    message: string,
  ) {
    super(message);
    this.name = "AuthorizationError";
    this.status = status;
    this.code = code;
  }
}

export async function requireAppPrincipal(
  allowedRoles: readonly AppRole[] = appRoles,
  requirement: AppPrincipalRequirement = {},
): Promise<AppPrincipal> {
  const viteEnvironment = (
    import.meta as ImportMeta & {
      readonly env?: {
        readonly DEV?: boolean;
        readonly PROD?: boolean;
        readonly VITE_TERUISI_LOCAL_BUILD?: string;
      };
    }
  ).env;
  const viteLocalBuild =
    viteEnvironment?.VITE_TERUISI_LOCAL_BUILD?.trim().toLowerCase() === "true"
    || (typeof env.VITE_TERUISI_LOCAL_BUILD === "string"
      && env.VITE_TERUISI_LOCAL_BUILD.trim().toLowerCase() === "true");

  // Staff entry: strictly session-cookie only; local direct access and oai-* headers are unreachable.
  if (isStaffEntryMode(env)) {
    if (isStaffEntryMisconfigured(env, viteLocalBuild)) {
      throw new AuthorizationError(503, "service_unavailable", "员工入口配置不安全，已暂停服务");
    }
    const requestHeaders = await headers();
    const sessionToken = readCookieValue(requestHeaders.get("cookie"), STAFF_SESSION_COOKIE_NAME);
    if (!sessionToken) {
      throw new AuthorizationError(401, "authentication_required", "请先使用钉钉扫码登录");
    }
    let row: ResolvedUser;
    try {
      const result = await createDjangoAccessControlService().request<{ user?: unknown }>(
        { email: "staff-session@teruisi.internal", displayName: "Staff Session", role: "viewer", scope: null },
        {
          method: "POST",
          path: "/api/access-control/session/resolve",
          service: "reader",
          payload: { token: sessionToken },
          staffAuth: true,
        },
      );
      row = parseResolvedStaffUser(result.data.user);
    } catch (error) {
      if (error instanceof AccessControlServiceError && (error.status === 401 || error.status === 403)) {
        throw new AuthorizationError(401, "authentication_required", "登录已失效，请重新扫码登录");
      }
      throw new AuthorizationError(503, "service_unavailable", "登录验证服务暂时不可用，请稍后重试");
    }
    if (row.role !== "viewer" || !row.scope?.stores?.length) {
      throw new AuthorizationError(403, "access_denied", "员工入口仅支持已分配店铺的只读账号");
    }
    if (!allowedRoles.includes("viewer")) {
      throw new AuthorizationError(403, "insufficient_role", "当前账号没有执行此操作的权限");
    }
    if (!hasGrantedStorePage(row.pages, requirement.storeScoped?.page)) {
      throw new AuthorizationError(403, "access_denied", "当前账号只能访问已开放的本店页面");
    }
    const { resolvePrincipalStores, StoreScopeError } = await import("@/lib/auth/store-scope");
    try {
      resolvePrincipalStores(row.scope.stores);
    } catch (error) {
      if (error instanceof StoreScopeError) throw new AuthorizationError(403, "access_denied", error.message);
      throw new AuthorizationError(503, "service_unavailable", "店铺名单暂时不可用，请稍后重试");
    }
    return {
      email: row.email,
      displayName: row.displayName,
      role: "viewer",
      scope: row.scope,
      pages: row.pages,
      canViewCost: row.canViewCost,
    };
  }

  const localAccess = decideLocalDirectAccess(allowedRoles, {
    enabled:
      typeof env.TERUISI_LOCAL_DIRECT_ACCESS === "string"
        ? env.TERUISI_LOCAL_DIRECT_ACCESS
        : undefined,
    runtimeEnvironment:
      typeof env.TERUISI_RUNTIME_ENV === "string"
        ? env.TERUISI_RUNTIME_ENV
        : undefined,
    viteDevelopment: viteEnvironment?.DEV === true,
    viteProduction: viteEnvironment?.PROD === true,
    nodeEnvironment: process.env.NODE_ENV,
    localBuild: viteLocalBuild,
  });

  if (localAccess === "allowed") {
    const requestHeaders = await headers();
    if (!isLoopbackRequestHost(requestHeaders.get("host"))) {
      throw new AuthorizationError(
        403,
        "access_denied",
        "本地直连仅允许通过回环地址访问",
      );
    }
    return LOCAL_DIRECT_ACCESS_PRINCIPAL;
  }
  if (localAccess === "role_denied") {
    throw new AuthorizationError(
      403,
      "insufficient_role",
      "本地直连身份没有执行此操作的权限",
    );
  }

  const identity = await getChatGPTUser();
  if (!identity) {
    throw new AuthorizationError(
      401,
      "authentication_required",
      "请先使用 ChatGPT 账号登录",
    );
  }

  const normalizedEmail = identity.email.trim().toLowerCase();
  const identityDisplayName = identity.fullName ?? identity.displayName ?? normalizedEmail;
  const edgeIdentity: AppPrincipal = {
    email: normalizedEmail,
    displayName: identityDisplayName,
    role: "viewer",
    scope: null,
  };
  let row: ResolvedUser;
  try {
    const result = await createDjangoAccessControlService().request<{ user?: unknown }>(
      edgeIdentity,
      {
        method: "POST",
        path: ACCESS_CONTROL_RESOLVE_PATH,
        service: "reader",
        payload: { email: normalizedEmail, displayName: identityDisplayName },
      },
    );
    row = parseResolvedUser(result.data.user, normalizedEmail);
  } catch (error) {
    if (error instanceof AccessControlServiceError && error.status === 403) {
      throw new AuthorizationError(403, "access_denied", error.message);
    }
    throw new AuthorizationError(503, "service_unavailable", "用户权限服务暂时不可用，请稍后重试");
  }

  if (row.status !== "active" || !isAppRole(row.role)) {
    throw new AuthorizationError(403, "access_denied", "当前账号未获得智能管理系统访问权限");
  }

  if (!allowedRoles.includes(row.role)) {
    throw new AuthorizationError(
      403,
      "insufficient_role",
      "当前账号没有执行此操作的权限",
    );
  }

  const principal: AppPrincipal = {
    email: row.email,
    displayName: row.displayName,
    role: row.role,
    scope: row.scope,
  };
  if (!row.scope?.stores) return principal;

  if (row.role !== "viewer" || !hasGrantedStorePage(row.pages, requirement.storeScoped?.page)) {
    throw new AuthorizationError(403, "access_denied", "当前账号只能访问已开放的本店页面");
  }
  // Loaded only for store accounts, so a registry problem cannot affect anyone else.
  const { resolvePrincipalStores, StoreScopeError } = await import("@/lib/auth/store-scope");
  try {
    resolvePrincipalStores(row.scope.stores);
  } catch (error) {
    if (error instanceof StoreScopeError) throw new AuthorizationError(403, "access_denied", error.message);
    throw new AuthorizationError(503, "service_unavailable", "店铺名单暂时不可用，请稍后重试");
  }
  return { ...principal, pages: row.pages, canViewCost: row.canViewCost };
}

/**
 * Legacy aggregate endpoints must not silently ignore a restricted principal.
 * Keep them fail-closed until their domain query accepts and applies AppDataScope.
 */
export function requireUnrestrictedDataScope(
  principal: AppPrincipal,
  resourceLabel: string,
  operationLabel = "读取",
): void {
  if (principal.scope === null) return;
  throw new AuthorizationError(
    403,
    "access_denied",
    `当前账号的数据范围暂不支持${operationLabel}${resourceLabel}`,
  );
}

export function authorizationErrorResponse(error: unknown): Response | null {
  if (!(error instanceof AuthorizationError)) return null;
  return Response.json(
    { error: error.message, code: error.code },
    { status: error.status, headers: { "cache-control": "no-store" } },
  );
}

function isAppRole(value: string): value is AppRole {
  return appRoles.includes(value as AppRole);
}

type ResolvedUser = {
  email: string;
  displayName: string;
  role: string;
  status: string;
  scope: AppDataScope;
  pages: PageId[];
  canViewCost: boolean;
};

function parseResolvedStaffUser(value: unknown): ResolvedUser {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("invalid access-control staff session response");
  }
  const row = value as Record<string, unknown>;
  if (typeof row.email !== "string" || !row.email.trim()) {
    throw new Error("invalid access-control staff session response");
  }
  return parseResolvedUser(value, row.email.trim().toLowerCase());
}

function parseResolvedUser(value: unknown, expectedEmail: string): ResolvedUser {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("invalid access-control principal response");
  }
  const row = value as Record<string, unknown>;
  if (row.email !== expectedEmail || typeof row.displayName !== "string"
    || typeof row.role !== "string" || row.status !== "active") {
    throw new Error("invalid access-control principal response");
  }
  return {
    email: expectedEmail,
    displayName: row.displayName,
    role: row.role,
    status: row.status,
    scope: parseScope(row.scope),
    // Missing grants mean none.
    pages: Array.isArray(row.pages) ? row.pages.filter(isPageId) : [],
    canViewCost: row.canViewCost === true,
  };
}

function parseScope(value: unknown): AppDataScope {
  if (value === null) return null;
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("invalid access-control scope response");
  }
  const record = value as Record<string, unknown>;
  const storeBound = "stores" in record;
  if (Object.keys(record).length !== (storeBound ? 4 : 3)
    || !("warehouses" in record) || !("channels" in record) || !("platforms" in record)) {
    throw new Error("invalid access-control scope response");
  }
  const dimensions = {
    warehouses: strictStringArray(record.warehouses),
    channels: strictStringArray(record.channels),
    platforms: strictStringArray(record.platforms),
  };
  if (!storeBound) return dimensions;
  const stores = strictStringArray(record.stores);
  if (stores.length === 0 || Object.values(dimensions).some((items) => items.length > 0)) {
    throw new Error("invalid access-control scope response");
  }
  return { ...dimensions, stores };
}

function strictStringArray(value: unknown): string[] {
  if (!Array.isArray(value) || value.length > 500
    || !value.every((item) => typeof item === "string" && item.trim() && item.length <= 100)) {
    throw new Error("invalid access-control scope response");
  }
  return [...new Set(value.map((item) => item.trim()).filter(Boolean))];
}
