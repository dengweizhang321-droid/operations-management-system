/**
 * 首页缓存预热：本地每分钟定时触发时顺带检查，白天（上海时间 07:00–23:59）每 5 分钟最多一次，
 * 以与浏览器完全相同的路由、参数和本机身份读取首页默认的 BI 驾驶舱、网店流量和库存卡片。
 * 这些读取在 Django 端按数据版本缓存；数据导入改变版本后，下一轮预热就先把新结果算好，
 * 用户打开首页时直接命中缓存。预热只读、失败静默，不影响定时任务的其他队列。
 */
export const HOME_WARMUP_INTERVAL_MS = 5 * 60 * 1000;
export const HOME_WARMUP_TIMEOUT_MS = 60 * 1000;

// 与 app/bi-cockpit-view.tsx 默认“本月”首屏请求逐字一致，才能命中同一组缓存键。
export const HOME_WARMUP_PATHS = [
  "/api/bi/cockpit?range=month&mine=0&deferFlow=1&deferInventory=1",
  "/api/bi/flow?range=month&deferFlow=1&deferInventory=1",
  "/api/bi/inventory?range=month",
] as const;

let lastWarmupStartedAt = 0;

export function shanghaiHour(now: number): number {
  return new Date(now + 8 * 60 * 60 * 1000).getUTCHours();
}

export function shouldWarmHome(now: number, lastStartedAt: number, bootWarmup: boolean): boolean {
  if (bootWarmup) return false;
  if (shanghaiHour(now) < 7) return false;
  return now - lastStartedAt >= HOME_WARMUP_INTERVAL_MS;
}

export async function warmHomeCaches(
  scheduledRequest: Request,
  fetcher: (request: Request) => Promise<Response>,
  options: { now?: number; bootWarmup?: boolean } = {},
): Promise<{ warmed: number } | { skipped: true }> {
  const now = options.now ?? Date.now();
  if (!shouldWarmHome(now, lastWarmupStartedAt, options.bootWarmup === true)) return { skipped: true };
  lastWarmupStartedAt = now;
  const origin = new URL(scheduledRequest.url).origin;
  const host = scheduledRequest.headers.get("host") ?? new URL(origin).host;
  let warmed = 0;
  // 依次读取，避免与用户请求同时并发压库；单个失败不影响后续。
  for (const path of HOME_WARMUP_PATHS) {
    try {
      const response = await fetcher(new Request(origin + path, {
        method: "GET",
        headers: { host, accept: "application/json" },
        signal: AbortSignal.timeout(HOME_WARMUP_TIMEOUT_MS),
      }));
      await response.body?.cancel();
      if (response.ok) warmed += 1;
    } catch {
      // 预热失败不报错：用户真实打开时仍按原流程读取。
    }
  }
  return { warmed };
}

/** 仅供测试重置节流状态。 */
export function resetHomeWarmupForTest() {
  lastWarmupStartedAt = 0;
}
