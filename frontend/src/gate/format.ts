/** 倒计时文案格式化（纯函数，单测见 format.test.ts）。 */
export function formatRemaining(totalSeconds: number): string {
  const sec = Math.max(0, Math.floor(totalSeconds));
  if (sec < 60) return `${sec} 秒`;
  const minutes = Math.floor(sec / 60);
  const rest = sec % 60;
  if (minutes < 60) return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m ? `${hours} 小时 ${m} 分钟` : `${hours} 小时`;
}
