/**
 * 适用于顶栏和公开概览等短时可复用的数据。
 *
 * AppShell 目前由各页面分别包裹；路由切换会重新挂载，但顶栏数据没必要每次重发。
 * 该模块把同一会话版本内的并发/短时间重复请求合并为一次；主动事件（WS）可 force 刷新。
 */

interface CacheEntry<T> {
  hasValue: boolean;
  value?: T;
  at: number;
  inflight?: Promise<T>;
}

const store = new Map<string, CacheEntry<unknown>>();

export function peekCached<T>(key: string, ttlMs = 30_000): T | undefined {
  const entry = store.get(key) as CacheEntry<T> | undefined;
  if (!entry?.hasValue) return undefined;
  if (Date.now() - entry.at >= ttlMs) return undefined;
  return entry.value as T;
}

export function cachedRequest<T>(
  key: string,
  load: () => Promise<T>,
  options: { ttlMs?: number; force?: boolean } = {},
): Promise<T> {
  const { ttlMs = 30_000, force = false } = options;
  const entry = store.get(key) as CacheEntry<T> | undefined;
  const now = Date.now();
  if (!force && entry?.hasValue && now - entry.at < ttlMs) {
    return Promise.resolve(entry.value as T);
  }
  if (entry?.inflight) return entry.inflight;

  const pending: CacheEntry<T> = {
    hasValue: entry?.hasValue ?? false,
    value: entry?.value,
    at: entry?.at ?? 0,
  };
  const inflight = load().then(
    (value) => {
      if (store.get(key) === pending) {
        store.set(key, { hasValue: true, value, at: Date.now() });
      }
      return value;
    },
    (err) => {
      if (store.get(key) === pending) {
        if (entry?.hasValue) store.set(key, entry);
        else store.delete(key);
      }
      throw err;
    },
  );
  pending.inflight = inflight;
  store.set(key, pending);
  return inflight;
}

export function invalidateCachedRequest(key: string): void {
  store.delete(key);
}

export function clearAppShellDataCache(): void {
  store.clear();
}
