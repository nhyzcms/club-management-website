/** 点歌管理台共用的小工具。 */

export function errMessage(err: unknown): string {
  const value = err as { message?: string } | null;
  return value?.message || "操作失败，请稍后重试";
}

export function fmtTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(
    d.getDate(),
  ).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(
    d.getMinutes(),
  ).padStart(2, "0")}`;
}

export function jsonPreview(value: unknown, limit = 120): string {
  try {
    const text = JSON.stringify(value ?? {});
    return text.length > limit ? `${text.slice(0, limit)}…` : text;
  } catch {
    return "";
  }
}
