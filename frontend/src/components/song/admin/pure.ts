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

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${fmtTime(iso)}:${String(d.getSeconds()).padStart(2, "0")}`;
}

export function jsonPreview(value: unknown, limit = 120): string {
  try {
    const text = JSON.stringify(value ?? {});
    return text.length > limit ? `${text.slice(0, limit)}…` : text;
  } catch {
    return "";
  }
}

/** 详情弹窗用：完整、带缩进的 JSON；不可序列化时退回空对象。 */
export function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value ?? {}, null, 2);
  } catch {
    return "{}";
  }
}

function scalarText(value: unknown): string {
  if (value === null) return "null";
  if (value === undefined) return "undefined";
  if (typeof value === "string") return value === "" ? "（空字符串）" : value;
  if (typeof value === "boolean") return value ? "true" : "false";
  return String(value);
}

/**
 * 把审计 detail 展平成「字段 → 值」行，供详情弹窗的可读表格展示。
 * 嵌套对象用 `before.submit_count` 这样的路径，数组用 `reasons[0]`。
 * 空对象 / 空数组也保留一行，避免看起来像没记录。
 */
export function detailFields(value: unknown): Array<[string, string]> {
  const rows: Array<[string, string]> = [];
  const walk = (node: unknown, path: string) => {
    if (Array.isArray(node)) {
      if (node.length === 0) {
        if (path) rows.push([path, "[]"]);
        return;
      }
      node.forEach((item, index) => walk(item, `${path}[${index}]`));
      return;
    }
    if (node !== null && typeof node === "object") {
      const entries = Object.entries(node as Record<string, unknown>);
      if (entries.length === 0) {
        if (path) rows.push([path, "{}"]);
        return;
      }
      entries.forEach(([key, child]) => walk(child, path ? `${path}.${key}` : key));
      return;
    }
    if (path) rows.push([path, scalarText(node)]);
  };
  walk(value, "");
  return rows;
}
