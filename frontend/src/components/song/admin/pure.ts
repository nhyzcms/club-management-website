/** 点歌管理台共用的小工具。 */

import { errMessage as sharedErrorMessage } from "../../../utils/errors";

export function errMessage(err: unknown, fallback = "操作失败，请稍后重试"): string {
  return sharedErrorMessage(err, fallback);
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
