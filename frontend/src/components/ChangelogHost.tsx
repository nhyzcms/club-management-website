import { useCallback, useEffect, useState } from "react";
import type { ChangelogEntry } from "../api/version";
import ChangelogModal from "./ChangelogModal";
import { loadChangelog, loadChangelogHistory } from "../hooks/useBuildInfo";

/** 上次看过的**发行说明版本**存在这里（不是构建版本号）。
 *  清缓存不会让弹窗重来（localStorage 是持久的）。 */
export const SEEN_VERSION_KEY = "club.seenVersion";

/** 页脚「更新日志」用事件打开，省得把弹窗状态提到 AppShell。 */
export const OPEN_CHANGELOG_EVENT = "club:open-changelog";

/** 「更新日志」展示最近几版；与后端 /changelog/history/ 的默认 limit 一致。 */
export const CHANGELOG_HISTORY_LIMIT = 5;

export interface OpenChangelogOptions {
  /** true = 页脚「更新日志」（最近几版）；省略 = 「这一次的更新」。 */
  history?: boolean;
}

export function openChangelog(options: OpenChangelogOptions = {}) {
  window.dispatchEvent(new CustomEvent(OPEN_CHANGELOG_EVENT, { detail: options }));
}

function readSeen(): string | null {
  try {
    return window.localStorage.getItem(SEEN_VERSION_KEY);
  } catch {
    return null; // 隐私模式 / 禁用存储：当作没见过，但也不打扰
  }
}

function writeSeen(version: string) {
  try {
    window.localStorage.setItem(SEEN_VERSION_KEY, version);
  } catch {
    /* 存不了就算了，下次可能再弹一次，比报错好 */
  }
}

/**
 * 版本更新提示。
 *
 * 触发条件：**发行说明的版本变了，而且这个人见过上一版**。
 *
 * 为什么不再按 channel 判（曾经要求 channel === "release"）：
 * 构建脚本只有在「构建 ref 正好是 tag」或「这个提交自己改了 pyproject 版本」
 * 时才把 channel 标成 release。而 main 在发布之后还要进 hotfix、回流，
 * 生产实际跑的永远是 tag 之后的 dev 构建——那条规则让弹窗在线上从不出现，
 * 功能等于没做。
 *
 * changelog.json 只在发版时变（它由 CHANGELOG.md 生成，开发分支不动这个文件），
 * 所以按「发行说明版本」判，更贴近这里真正想表达的东西：
 * 不是「这是个 tag 构建」，而是「这一版改了什么，你看过没有」。
 *
 * 另外两条保留：首次访问只记录不弹；没有正文不弹空窗。
 */
export default function ChangelogHost() {
  const [entry, setEntry] = useState<ChangelogEntry | null>(null);
  /** 「更新日志」点开后的最近几版；null = 还没取到（或取失败）。 */
  const [history, setHistory] = useState<ChangelogEntry[] | null>(null);
  const [mode, setMode] = useState<"latest" | "history">("latest");
  const [open, setOpen] = useState(false);

  useEffect(() => {
    let alive = true;
    loadChangelog().then((log) => {
      if (!alive) return;
      setEntry(log);

      const version = log?.version;
      if (!version) return; // 没有发行说明，就没有「更新」可讲

      const seen = readSeen();
      if (seen === null) {
        // 第一次来：把当前版本记下，不弹。下一次发版才是真正的「更新」。
        // 记版本不受「这一版有没有写说明」影响——否则这一版没写说明，
        // 等以后补上时，同一版又会对着老用户弹一次。
        writeSeen(version);
        return;
      }
      // 没写说明就不弹空窗。「更新日志」按钮那边也会因此不出现。
      if (seen !== version && log.sections.length) setOpen(true);
    });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    const handler = (event: Event) => {
      const options =
        ((event as CustomEvent<OpenChangelogOptions>).detail ?? {}) as OpenChangelogOptions;
      // 版本号按钮 = 这一次；「更新日志」= 最近几版。两个入口共用一个弹窗，
      // 但内容长度不同，所以把「哪个入口」记在状态里，不靠调用方自己塞数据。
      setMode(options.history ? "history" : "latest");
      setOpen(true);
      if (!options.history) return;
      loadChangelogHistory(CHANGELOG_HISTORY_LIMIT).then((entries) => {
        if (entries) setHistory(entries);
      });
    };
    window.addEventListener(OPEN_CHANGELOG_EVENT, handler);
    return () => window.removeEventListener(OPEN_CHANGELOG_EVENT, handler);
  }, []);

  const close = useCallback(() => {
    setOpen(false);
    if (entry?.version) writeSeen(entry.version);
  }, [entry]);

  // 历史列表取不到时退回「这一次」，别开一个空窗；两边都没有就干脆不弹。
  const entries =
    mode === "history"
      ? history?.length
        ? history
        : entry?.sections.length
          ? [entry]
          : []
      : entry?.sections.length
        ? [entry]
        : [];
  if (!open || !entries.length) return null;
  return (
    <ChangelogModal entries={entries} history={mode === "history"} onClose={close} />
  );
}
