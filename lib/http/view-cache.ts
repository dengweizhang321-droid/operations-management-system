/**
 * 受控客户端有界内存 SWR 快照池（仅限只读展示复用，不替代服务端新鲜度与权限校验）。
 * 严格按完整账号身份 + 命名空间 + 查询键隔离；身份变化时自动失效并清空旧身份数据。
 */

type CacheEntry<T> = {
  principalKey: string;
  value: T;
  savedAt: number;
  expiresAt: number;
};

const MAX_ENTRIES = 24;
const DEFAULT_TTL_MS = 90_000;

let activePrincipalKey = "";
const store = new Map<string, CacheEntry<unknown>>();

function compositeKey(principalKey: string, namespace: string, scopeKey: string): string {
  return `${principalKey}\u001f${namespace}\u001f${scopeKey}`;
}

function purgeExpired(now: number): void {
  for (const [key, entry] of store) {
    if (entry.expiresAt <= now) {
      store.delete(key);
    }
  }
}

/** 切换登录账号或权限范围变化时立即清空上一身份的全部只读快照。 */
export function syncViewCachePrincipal(principalKey: string): void {
  if (principalKey === activePrincipalKey) return;
  activePrincipalKey = principalKey;
  store.clear();
}

export function clearViewCache(namespace?: string): void {
  if (!namespace) {
    store.clear();
    return;
  }
  const marker = `\u001f${namespace}\u001f`;
  for (const key of store.keys()) {
    if (key.includes(marker)) store.delete(key);
  }
}

export function readViewSnapshot<T>(
  principalKey: string,
  namespace: string,
  scopeKey: string,
): { value: T; savedAt: number; ageMs: number } | null {
  if (!principalKey) return null;
  syncViewCachePrincipal(principalKey);
  const now = Date.now();
  purgeExpired(now);
  const key = compositeKey(principalKey, namespace, scopeKey);
  const entry = store.get(key);
  if (!entry || entry.principalKey !== principalKey || entry.expiresAt <= now) {
    if (entry) store.delete(key);
    return null;
  }
  // LRU 刷新位置
  store.delete(key);
  store.set(key, entry);
  return {
    value: entry.value as T,
    savedAt: entry.savedAt,
    ageMs: Math.max(0, now - entry.savedAt),
  };
}

export function writeViewSnapshot<T>(
  principalKey: string,
  namespace: string,
  scopeKey: string,
  value: T,
  ttlMs = DEFAULT_TTL_MS,
): void {
  if (!principalKey || value == null) return;
  syncViewCachePrincipal(principalKey);
  const now = Date.now();
  purgeExpired(now);
  const key = compositeKey(principalKey, namespace, scopeKey);
  store.delete(key);
  while (store.size >= MAX_ENTRIES) {
    const oldest = store.keys().next().value;
    if (oldest === undefined) break;
    store.delete(oldest);
  }
  store.set(key, {
    principalKey,
    value,
    savedAt: now,
    expiresAt: now + Math.max(5_000, Math.min(300_000, ttlMs)),
  });
}

export function formatSnapshotAge(savedAt: number | null | undefined): string {
  if (!savedAt) return "";
  const seconds = Math.max(0, Math.round((Date.now() - savedAt) / 1000));
  if (seconds < 5) return "刚刚更新";
  if (seconds < 60) return `${seconds} 秒前`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} 分钟前`;
}
