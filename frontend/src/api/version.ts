// 版本与发行说明：让页脚能说出「现在跑的是哪一版」。
//
// 数据由 CI 在构建镜像前写进 build_info.json / changelog.json，运行时由
// /version/ 与 /changelog/ 暴露。前端不猜版本号，也不读构建时间。

import { createRequest } from "./shared";

const request = createRequest("");

export interface BuildInfo {
  version: string;
  base_version: string;
  /** release = 打过 tag 的发布版本；dev = 分支构建 */
  channel: string;
  tag: string | null;
  commit: string;
  commit_short: string;
  commits_since_tag: number | null;
  built_at: string;
  built_by: string;
  source: string;
  /** 运行环境：production / test。test 时前端显示横幅；旧后端没有这个字段。 */
  environment?: string;
}

export interface ChangelogSection {
  title: string;
  items: string[];
}

export interface ChangelogEntry {
  /** 人写的一句话摘要（CHANGELOG 该节的引用块）。自动生成的部分是 commit 原文，
   *  只有这句是「和你有什么关系」。 */
  summary?: string | null;
  version: string | null;
  released: string | null;
  sections: ChangelogSection[];
}

export interface ChangelogHistory {
  /** 最近几次发版，新的在前；空数组表示这一版没写任何发行说明。 */
  entries: ChangelogEntry[];
}

export const versionApi = {
  get: () => request("/version/") as Promise<BuildInfo>,
  changelog: () => request("/changelog/") as Promise<ChangelogEntry>,
  /** 页脚「更新日志」：最近 limit 次发版（后端上限 20）。 */
  changelogHistory: (limit = 5) =>
    request(`/changelog/history/?limit=${limit}`) as Promise<ChangelogHistory>,
};
