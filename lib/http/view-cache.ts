/**
 * 受控客户端有界 SWR 快照池（内存 + 同会话 sessionStorage 镜像）。
 * 仅限只读展示复用，不替代服务端新鲜度与权限校验。
 * 严格按完整账号身份 + 命名空间 + 查询键隔离；切换账号或退出登录时立即清空旧身份数据。
 */

type CacheEntry<T> = {
  principalKey: string;
  namespace: string;
  scopeKey: string;
  value: T;
  savedAt: number;
  expiresAt: number;
};

const MAX_ENTRIES = 24;
const MAX_SESSION_ENTRIES = 6;
const MAX_SESSION_ENTRY_CHARS = 384 * 1024;
const DEFAULT_TTL_MS = 90_000;
const SESSION_PREFIX = "teruisi.viewcache.v1:";

let activePrincipalKey = "";
const store = new Map<string, CacheEntry<unknown>>();

function compositeKey(principalKey: string, namespace: string, scopeKey: string): string {
  return `${principalKey}\u001f${namespace}\u001f${scopeKey}`;
}

function getSessionStorage(): Storage | null {
  try {
    if (typeof window === "undefined" || !window.sessionStorage) return null;
    return window.sessionStorage;
  } catch {
    return null;
  }
}

function hashKey(input: string): string {
  let h1 = 0x811c9dc5;
  let h2 = 0x01000193;
  for (let i = 0; i < input.length; i += 1) {
    const code = input.charCodeAt(i);
    h1 ^= code;
    h1 = Math.imul(h1, 0x01000193);
    h2 ^= code + i;
    h2 = Math.imul(h2, 0x85ebca6b);
  }
  return `${(h1 >>> 0).toString(36)}_${(h2 >>> 0).toString(36)}`;
}

function sessionKeyFor(principalKey: string, namespace: string, scopeKey: string): string {
  return `${SESSION_PREFIX}${hashKey(compositeKey(principalKey, namespace, scopeKey))}`;
}

function listSessionCacheKeys(storage: Storage): string[] {
  const keys: string[] = [];
  for (let i = 0; i < storage.length; i += 1) {
    const key = storage.key(i);
    if (key && key.startsWith(SESSION_PREFIX)) keys.push(key);
  }
  return keys;
}

function purgeSessionStorage(predicate?: (entry: CacheEntry<unknown> | null) => boolean): void {
  const storage = getSessionStorage();
  if (!storage) return;
  try {
    for (const key of listSessionCacheKeys(storage)) {
      if (!predicate) {
        storage.removeItem(key);
        continue;
      }
      let parsed: CacheEntry<unknown> | null = null;
      try {
        const raw = storage.getItem(key);
        parsed = raw ? (JSON.parse(raw) as CacheEntry<unknown>) : null;
      } catch {
        parsed = null;
      }
      if (predicate(parsed)) {
        storage.removeItem(key);
      }
    }
  } catch {
    // 浏览器隐私模式或配额受限时静默忽略。
  }
}

function enforceSessionCapacity(storage: Storage, now: number): void {
  const items: Array<{ key: string; savedAt: number }> = [];
  for (const key of listSessionCacheKeys(storage)) {
    try {
      const raw = storage.getItem(key);
      if (!raw) {
        storage.removeItem(key);
        continue;
      }
      const parsed = JSON.parse(raw) as Partial<CacheEntry<unknown>>;
      if (
        !parsed
        || typeof parsed.principalKey !== "string"
        || typeof parsed.expiresAt !== "number"
        || typeof parsed.savedAt !== "number"
        || parsed.expiresAt <= now
      ) {
        storage.removeItem(key);
        continue;
      }
      items.push({ key, savedAt: parsed.savedAt });
    } catch {
      storage.removeItem(key);
    }
  }
  if (items.length <= MAX_SESSION_ENTRIES) return;
  items.sort((a, b) => a.savedAt - b.savedAt);
  for (let i = 0; i < items.length - MAX_SESSION_ENTRIES; i += 1) {
    storage.removeItem(items[i].key);
  }
}

function readFromSession<T>(
  principalKey: string,
  namespace: string,
  scopeKey: string,
  now: number,
): CacheEntry<T> | null {
  const storage = getSessionStorage();
  if (!storage) return null;
  const sKey = sessionKeyFor(principalKey, namespace, scopeKey);
  try {
    const raw = storage.getItem(sKey);
    if (!raw) return null;
    const entry = JSON.parse(raw) as CacheEntry<T>;
    if (
      !entry
      || entry.principalKey !== principalKey
      || entry.namespace !== namespace
      || entry.scopeKey !== scopeKey
      || typeof entry.expiresAt !== "number"
      || typeof entry.savedAt !== "number"
      || entry.expiresAt <= now
    ) {
      storage.removeItem(sKey);
      return null;
    }
    return entry;
  } catch {
    try {
      storage.removeItem(sKey);
    } catch {
      // ignore
    }
    return null;
  }
}

function writeToSession<T>(entry: CacheEntry<T>, now: number): void {
  const storage = getSessionStorage();
  if (!storage) return;
  try {
    const encoded = JSON.stringify(entry);
    if (encoded.length > MAX_SESSION_ENTRY_CHARS) return;
    const sKey = sessionKeyFor(entry.principalKey, entry.namespace, entry.scopeKey);
    try {
      storage.setItem(sKey, encoded);
    } catch {
      // 配额不足时先清掉所有旧快照再尝试一次
      purgeSessionStorage();
      storage.setItem(sKey, encoded);
    }
    enforceSessionCapacity(storage, now);
  } catch {
    // 静默降级为纯内存缓存，不影响主流程。
  }
}

function purgeExpired(now: number): void {
  for (const [key, entry] of store) {
    if (entry.expiresAt <= now) {
      store.delete(key);
    }
  }
}

/** 切换登录账号或权限范围变化时立即清空上一身份的全部只读快照（含 sessionStorage 镜像）。 */
export function syncViewCachePrincipal(principalKey: string): void {
  const now = Date.now();
  if (!principalKey) {
    activePrincipalKey = "";
    store.clear();
    purgeSessionStorage();
    return;
  }
  if (principalKey === activePrincipalKey) return;
  activePrincipalKey = principalKey;
  store.clear();
  // 仅保留属于当前已验证账号且未过期的同会话快照，彻底清除其他账号或损坏残留。
  purgeSessionStorage(
    (entry) => !entry || entry.principalKey !== principalKey || entry.expiresAt <= now,
  );
}

export function clearViewCache(namespace?: string): void {
  if (!namespace) {
    store.clear();
    purgeSessionStorage();
    return;
  }
  const marker = `\u001f${namespace}\u001f`;
  for (const key of store.keys()) {
    if (key.includes(marker)) store.delete(key);
  }
  purgeSessionStorage((entry) => !entry || entry.namespace === namespace);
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
  let entry = store.get(key) as CacheEntry<T> | undefined;
  if (!entry || entry.principalKey !== principalKey || entry.expiresAt <= now) {
    if (entry) store.delete(key);
    const restored = readFromSession<T>(principalKey, namespace, scopeKey, now);
    if (!restored) return null;
    entry = restored;
  }
  // LRU 刷新位置并回填内存池
  store.delete(key);
  store.set(key, entry);
  return {
    value: entry.value,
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
  const entry: CacheEntry<T> = {
    principalKey,
    namespace,
    scopeKey,
    value,
    savedAt: now,
    expiresAt: now + Math.max(5_000, Math.min(300_000, ttlMs)),
  };
  store.set(key, entry);
  writeToSession(entry, now);
}

export function formatSnapshotAge(savedAt: number | null | undefined): string {
  if (!savedAt) return "";
  const seconds = Math.max(0, Math.round((Date.now() - savedAt) / 1000));
  if (seconds < 5) return "刚刚更新";
  if (seconds < 60) return `${seconds} 秒前`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} 分钟前`;
}
