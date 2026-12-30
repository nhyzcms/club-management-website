export function startVisibleInterval(callback: () => void, delay: number, immediate = false) {
  let timer: number | undefined;

  function pause() {
    window.clearInterval(timer);
    timer = undefined;
  }

  function resume(runImmediately: boolean) {
    if (document.hidden || timer !== undefined) return;
    timer = window.setInterval(callback, delay);
    if (runImmediately) callback();
  }

  function visibilityChanged() {
    if (document.hidden) pause();
    else resume(true);
  }

  document.addEventListener("visibilitychange", visibilityChanged);
  resume(immediate);
  return () => {
    pause();
    document.removeEventListener("visibilitychange", visibilityChanged);
  };
}
