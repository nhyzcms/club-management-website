import { useEffect, useRef, useState } from "react";
import { songApi, type SongSubmission } from "../api/song";
import { errMessage } from "../components/song/admin/pure";

/** 每张卡片单独轮询，切换学期、离开审核队列或任务被替换后忽略旧响应。 */
export function useSongRereview(
  sub: SongSubmission,
  update: (row: SongSubmission) => void,
  reload: () => void,
) {
  const [starting, setStarting] = useState(false);
  const [message, setMessage] = useState("");
  const mounted = useRef(false);
  const id = sub.id;
  const jobId = sub.ai_rereview?.job_id;

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (!jobId) return;
    let disposed = false;
    let failures = 0;
    setMessage("正在重审，当前显示上次结果。");
    async function poll() {
      if (!jobId) return;
      try {
        const task = await songApi.getSubmissionRereview(id, jobId);
        if (disposed || task.job_id !== jobId || task.submission_id !== id) return;
        failures = 0;
        if (task.status !== "running") {
          setMessage(task.detail);
          if (task.status === "skipped") reload();
          else update({ ...(task.result ?? sub), ai_rereview: null });
          return;
        }
        setMessage("正在重审，当前显示上次结果。");
      } catch (err) {
        if (disposed) return;
        const status = (err as { status?: number }).status;
        if (status === 404 || status === 403 || status === 401) {
          setMessage(errMessage(err));
          update({ ...sub, ai_rereview: null });
          return;
        }
        failures += 1;
        setMessage("暂时无法获取进度，稍后自动重试。");
      }
      timer = window.setTimeout(poll, Math.min(15000, 2000 * 2 ** failures));
    }
    let timer = window.setTimeout(poll, 2000);
    return () => { disposed = true; window.clearTimeout(timer); };
  }, [id, jobId, sub, reload, update]);

  async function start() {
    if (starting || jobId) return;
    setStarting(true);
    setMessage("");
    try {
      const job = await songApi.startSubmissionRereview(id);
      if (mounted.current) update({ ...sub, ai_rereview: job });
    } catch (err) {
      if (mounted.current) setMessage(errMessage(err));
    } finally {
      if (mounted.current) setStarting(false);
    }
  }

  return { busy: starting || !!jobId, message, start };
}
