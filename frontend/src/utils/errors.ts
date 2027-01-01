/**
 * 前端统一错误文案 / 错误类型判定（无 React 依赖，单测可直接覆盖）。
 *
 * 约定：`catch` 捕获到的一律当作 `unknown`，用这里的函数收口，
 * 不直接在页面里写 `catch (e) { errMessage(e) }`。
 */

interface ErrorLike {
  message?: unknown;
  status?: unknown;
  apiError?: { kind?: unknown } | null;
}

/** 取错误对象的结构（不假设它是 Error 实例）。 */
function asErrorLike(e: unknown): ErrorLike {
  return e && typeof e === "object" ? (e as ErrorLike) : {};
}

/** 校验：拿到的是有效对象（用来做非 any 的细粒度字段读取）。 */
export function apiErrorOf<T>(e: unknown): T | undefined {
  const apiError = asErrorLike(e).apiError;
  return apiError && typeof apiError === "object" ? (apiError as T) : undefined;
}

export function errKind(e: unknown): string | undefined {
  const kind = asErrorLike(e).apiError?.kind;
  return typeof kind === "string" ? kind : undefined;
}

export function errName(e: unknown): string {
  return e && typeof e === "object" && "name" in e && typeof (e as { name?: unknown }).name === "string"
    ? (e as { name: string }).name
    : "";
}

export function isNetworkError(e: unknown): boolean {
  return asErrorLike(e).apiError?.kind === "network";
}

export function isForbidden(e: unknown): boolean {
  return asErrorLike(e).apiError?.kind === "forbidden";
}

/**
 * 统一错误文案：后端 detail / 校验字段错误 / 网络异常都能落成一句人话。
 * 支持字符串、Error 实例、fetch 包装错误（`{ message, status, apiError }`）。
 */
export function errMessage(e: unknown, fallback = "操作失败，请稍后重试。"): string {
  if (typeof e === "string" && e.trim()) return e.trim();
  const err = asErrorLike(e);
  if (err.apiError?.kind === "network") return "网络异常，请稍后重试。";
  if (err.apiError?.kind === "forbidden") return "没有权限执行该操作。";
  if (typeof err.message === "string" && err.message.trim()) return err.message;
  if (typeof err.status === "number" && err.status > 0) return `请求失败（${err.status}）`;
  return fallback;
}

/** 取 HTTP 状态码（没有则 undefined）。 */
export function errStatus(e: unknown): number | undefined {
  const status = asErrorLike(e).status;
  return typeof status === "number" ? status : undefined;
}
