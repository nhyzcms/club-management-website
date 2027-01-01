/**
 * AppShell 顶栏数据（收件箱/未读/通知/横幅）的短 TTL 单飞缓存。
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

  const inflight = load().then(
    (value) => {
      store.set(key, { hasValue: true, value, at: Date.now() });
      return value;
    },
    (err) => {
      if (entry?.hasValue) {
        store.set(key, { hasValue: true, value: entry.value, at: entry.at });
      } else {
        store.delete(key);
      }
      throw err;
    },
  );
  store.set(key, {
    hasValue: entry?.hasValue ?? false,
    value: entry?.value,
    at: entry?.at ?? 0,
    inflight,
  });
  return inflight;
}

export function clearAppShellDataCache(): void {
  store.clear();
}
