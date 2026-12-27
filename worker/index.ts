import { probeDjangoBackendReadiness } from "../lib/django/backend-readiness";
import { wakeAiQueue } from "../lib/django/ai-service";
/** Cloudflare Worker entry point for the vinext-starter template. */
import { handleImageOptimization, DEFAULT_DEVICE_SIZES, DEFAULT_IMAGE_SIZES } from "vinext/server/image-optimization";
import handler from "vinext/server/app-router-entry";
import { runScheduledDjangoMarketAnnotation } from "../lib/market/django-annotation-scheduled";
import { runDjangoMarketImageCacheBatch } from "../lib/market/django-image-cache-runner";
import { runScheduledCustomerServiceAnalysis } from "../lib/customer-service/auto-analysis-scheduled";
import { enforceDynamicCachePolicy } from "./cache-policy";
import { evaluateSameOriginWriteGate } from "./same-origin-write-gate";
import { evaluateProxyHeaderGuard } from "./proxy-header-guard";
import { bootWarmupSkipFor, isBootWarmupRequest, type BootWarmupSkip } from "./boot-warmup";
import { warmHomeCaches } from "./home-cache-warmup";
import {
  applyStaffSecurityHeaders,
  getStaffPublicOrigin,
  isStaffEntryMisconfigured,
  isStaffEntryMode,
  matchStaffRoute,
  verifyStaffGateHeader,
} from "../lib/auth/staff-entry";

interface Env {
  ASSETS: Fetcher;
  [key: string]: unknown;
  SALES_IMPORT_FILES?: R2Bucket;
  TERUISI_LOCAL_DIRECT_ACCESS?: string;
  TERUISI_PROXY_HEADER_GUARD?: string;
  TERUISI_RUNTIME_ENV?: string;
  TERUISI_ENTRY_MODE?: string;
  TERUISI_STAFF_GATE_SECRET?: string;
  TERUISI_STAFF_PUBLIC_ORIGIN?: string;
  VITE_TERUISI_LOCAL_BUILD?: string;
  IMAGES: {
    info(stream: ReadableStream): Promise<{ width?: number; height?: number }>;
    input(stream: ReadableStream): {
      transform(options: Record<string, unknown>): {
        output(options: { format: string; quality: number; anim?: boolean }): Promise<{ response(): Response }>;
      };
    };
  };
}

interface ExecutionContext {
  waitUntil(promise: Promise<unknown>): void;
  passThroughOnException(): void;
}

interface ScheduledController {
  scheduledTime: number;
  cron: string;
}

const localScheduledPath = "/_teruisi/local/market-annotation-scheduled";
const localLivenessPath = "/_teruisi/local/health/live";
const localReadinessPath = "/_teruisi/local/health/ready";

type ScheduledMarketTaskResult =
  | { ok: true; result: unknown }
  | { ok: false; error: string }
  | BootWarmupSkip;

async function runScheduledMarketTask(
  label: string,
  task: () => Promise<unknown>,
  // 仅开机预热期间传入：不执行任务，明确返回“因开机预热跳过”，既不算成功也不算失败。
  bootWarmupSkip?: BootWarmupSkip,
): Promise<ScheduledMarketTaskResult> {
  if (bootWarmupSkip) return bootWarmupSkip;
  try {
    return { ok: true, result: await task() };
  } catch (error) {
    const message = error instanceof Error ? error.message : `${label} failed`;
    console.error(`${label}: ${message.slice(0, 300)}`);
    return { ok: false, error: label };
  }
}

async function runScheduledMarketMaintenance(
  input: { marketImageBucket?: R2Bucket; signal?: AbortSignal; bootWarmup?: boolean } = {},
) {
  // 开机预热只暂缓市场标注、客服自动分析两类重任务；其余队列照常推进。
  const bootWarmupSkip = bootWarmupSkipFor(input.bootWarmup);
  const annotationsPending = runScheduledMarketTask(
    "market annotation scheduled runner failed",
    () => runScheduledDjangoMarketAnnotation(input.signal),
    bootWarmupSkip,
  );
  // 文件构建独立推进；等待大文件不得阻塞取数、Agent 或市场维护。
  const aiFilesPending = runScheduledMarketTask(
    "AI business file runner failed",
    () => wakeAiQueue("files"),
  );
  // 客服会话自动 AI 分析每次最多一批，独立推进，失败不得阻塞其余任务。
  const customerServiceAnalysisPending = runScheduledMarketTask(
    "customer service auto analysis runner failed",
    () => runScheduledCustomerServiceAnalysis(),
    bootWarmupSkip,
  );
  // 证据按时间与页数双重限制采集，不依赖浏览器页面存活。
  const aiEvidence = await runScheduledMarketTask(
    "AI evidence collection runner failed",
    () => wakeAiQueue("evidence"),
  );
  // 其他队列先于可能耗时更长的图片任务推进，避免队列饥饿。
  const aiWorkflow = await runScheduledMarketTask(
    "AI workflow scheduled runner failed",
    () => wakeAiQueue("workflow"),
  );
  // 每个 Agent 微步仍只允许一次外部调用；Django 为新版经营报告最多并行三个独立微步，普通任务保持串行。
  const aiAgent = await runScheduledMarketTask(
    "AI Agent scheduled runner failed",
    () => wakeAiQueue("agent"),
  );
  // 图片缓存每次只处理一个有界批次；任一 runner 失败都不能阻塞其余独立队列。
  const imageCache = await runScheduledMarketTask(
    "market image cache scheduled runner failed",
    () => runDjangoMarketImageCacheBatch({ bucket: input.marketImageBucket }),
  );
  const aiSpace = await runScheduledMarketTask(
    "AI space scheduled runner failed",
    () => wakeAiQueue("space"),
  );
  const annotations = await annotationsPending;
  return { aiFiles: await aiFilesPending, aiEvidence, aiWorkflow, aiAgent, imageCache, annotations, aiSpace, customerServiceAnalysis: await customerServiceAnalysisPending };
}

function allowsLoopbackDevelopmentRequest(request: Request, env: Env) {
  const hostname = new URL(request.url).hostname.toLowerCase();
  return (hostname === "127.0.0.1" || hostname === "localhost" || hostname === "[::1]" || hostname === "::1")
    && env.TERUISI_RUNTIME_ENV === "development";
}

function localDirectAccessRequested(env: Env) {
  return env.TERUISI_LOCAL_DIRECT_ACCESS?.trim().toLowerCase() === "true"
    && env.TERUISI_RUNTIME_ENV?.trim().toLowerCase() === "development";
}

function allowsLocalScheduledRequest(request: Request, env: Env) {
  return allowsLoopbackDevelopmentRequest(request, env)
    && env.TERUISI_LOCAL_DIRECT_ACCESS === "true"
    && request.headers.get("x-teruisi-local-scheduled") === "1";
}

function allowsLocalHealthRequest(request: Request, env: Env) {
  return allowsLoopbackDevelopmentRequest(request, env)
    && request.headers.get("x-teruisi-local-health") === "1";
}

// Image security config. SVG sources with .svg extension auto-skip the
// optimization endpoint on the client side (served directly, no proxy).
// To route SVGs through the optimizer (with security headers), set
// dangerouslyAllowSVG: true in next.config.js and uncomment below:
// const imageConfig: ImageConfig = { dangerouslyAllowSVG: true };

const worker = {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    if (isStaffEntryMode(env)) {
      return handleStaffEntryRequest(request, env, ctx);
    }

    const url = new URL(request.url);

    // Local anonymous admin is useful for the controlled desktop launcher, but
    // must never be reachable through a LAN address, hostile Host, or DNS rebinding.
    if (localDirectAccessRequested(env) && !allowsLoopbackDevelopmentRequest(request, env)) {
      return new Response(null, { status: 404, headers: { "cache-control": "no-store" } });
    }

    if (localDirectAccessRequested(env)) {
      const proxyHeaderRejection = evaluateProxyHeaderGuard(request, env.TERUISI_PROXY_HEADER_GUARD);
      if (proxyHeaderRejection) return proxyHeaderRejection;
    }

    if (url.pathname === localLivenessPath) {
      if (request.method !== "GET") return new Response(null, { status: 405, headers: { allow: "GET" } });
      if (!allowsLocalHealthRequest(request, env)) return new Response(null, { status: 404 });
      return Response.json(
        { ok: true, status: "live" },
        { headers: { "cache-control": "no-store" } },
      );
    }

    if (url.pathname === localReadinessPath) {
      if (request.method !== "GET") return new Response(null, { status: 405, headers: { allow: "GET" } });
      if (!allowsLocalHealthRequest(request, env)) return new Response(null, { status: 404 });
      const result = await probeDjangoBackendReadiness(env, { signal: request.signal });
      return Response.json(
        result.ok ? { ...result, status: "ready" }
          : { ...result, status: "degraded", code: "django_unavailable" },
        { status: result.ok ? 200 : 503, headers: { "cache-control": "no-store" } },
      );
    }

    if (url.pathname === localScheduledPath) {
      if (request.method !== "POST") return new Response(null, { status: 405, headers: { allow: "POST" } });
      if (!allowsLocalScheduledRequest(request, env)) return new Response(null, { status: 404 });
      try {
        // 本地触发器不会重叠执行，因此限制标注时间片，让图片缓存也能按分钟持续推进。
        const bootWarmup = isBootWarmupRequest(request.headers);
        // 首页缓存预热与后台队列独立并行，自带节流与失败静默，不拖慢也不影响队列结果。
        ctx.waitUntil(warmHomeCaches(request, (warmRequest) => handler.fetch(warmRequest, env, ctx), { bootWarmup }));
        const result = await runScheduledMarketMaintenance({
          marketImageBucket: env.SALES_IMPORT_FILES,
          signal: request.signal,
          // 标记仅在本地 scheduled 鉴权通过后读取，且只会让任务变少。
          bootWarmup,
        });
        return Response.json({ ok: true, result }, { headers: { "cache-control": "no-store" } });
      } catch (error) {
        const message = error instanceof Error ? error.message : "market maintenance local scheduler failed";
        console.error(message.slice(0, 300));
        return Response.json({ ok: false, error: "本地市场后台调度失败" }, { status: 500, headers: { "cache-control": "no-store" } });
      }
    }

    if (url.pathname === "/_vinext/image") {
      const allowedWidths = [...DEFAULT_DEVICE_SIZES, ...DEFAULT_IMAGE_SIZES];
      return handleImageOptimization(request, {
        fetchAsset: (path) => env.ASSETS.fetch(new Request(new URL(path, request.url))),
        transformImage: async (body, { width, format, quality }) => {
          const result = await env.IMAGES.input(body).transform(width > 0 ? { width } : {}).output({ format, quality });
          return result.response();
        },
      }, allowedWidths);
    }

    const crossSiteWriteRejection = evaluateSameOriginWriteGate(request);
    if (crossSiteWriteRejection) return crossSiteWriteRejection;

    const response = await handler.fetch(request, env, ctx);
    return enforceDynamicCachePolicy(request, response);
  },
  async scheduled(_controller: ScheduledController, env: Env, _ctx: ExecutionContext) {
    if (isStaffEntryMode(env)) return;
    void _ctx;
    await runScheduledMarketMaintenance({ marketImageBucket: env.SALES_IMPORT_FILES });
  },
};

export default worker;

async function handleStaffEntryRequest(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
  const viteLocalBuild = (
    import.meta as ImportMeta & { readonly env?: { readonly VITE_TERUISI_LOCAL_BUILD?: string } }
  ).env?.VITE_TERUISI_LOCAL_BUILD?.trim().toLowerCase() === "true";
  if (isStaffEntryMisconfigured(env, viteLocalBuild)) {
    return Response.json(
      { error: "员工入口配置不安全，已暂停服务", code: "service_unavailable" },
      { status: 503, headers: { "cache-control": "no-store" } },
    );
  }
  if (!verifyStaffGateHeader(request, env)) {
    return Response.json(
      { error: "请通过员工入口网关访问", code: "access_denied" },
      { status: 403, headers: { "cache-control": "no-store" } },
    );
  }
  const parsed = new URL(request.url);
  const rawTarget = `${parsed.pathname}${parsed.search}`;
  const match = matchStaffRoute(request.method, rawTarget);
  if (!match.allowed) {
    return new Response(null, { status: 404, headers: { "cache-control": "no-store" } });
  }
  if (request.method.toUpperCase() === "POST") {
    const publicOrigin = getStaffPublicOrigin(env);
    if (!publicOrigin) {
      return Response.json(
        { error: "员工入口公开地址未配置", code: "service_unavailable" },
        { status: 503, headers: { "cache-control": "no-store" } },
      );
    }
    const crossSite = evaluateSameOriginWriteGate(request, { expectedOrigin: publicOrigin, allowExempt: false });
    if (crossSite) return crossSite;
  }
  const response = await handler.fetch(request, env, ctx);
  const headers = new Headers(response.headers);
  applyStaffSecurityHeaders(headers, match.cacheable);
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}
