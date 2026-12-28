export function loadExternalScript<T>(
  id: string,
  src: string,
  getApi: () => T | undefined,
): () => Promise<T> {
  let pending: Promise<T> | undefined;
  return () => {
    const ready = getApi();
    if (ready) return Promise.resolve(ready);
    if (pending) return pending;

    pending = new Promise<T>((resolve, reject) => {
      document.getElementById(id)?.remove();
      const script = document.createElement("script");
      script.id = id;
      script.src = src;
      script.async = true;
      const timer = window.setTimeout(fail, 15_000);

      function cleanup() {
        window.clearTimeout(timer);
        script.onload = null;
        script.onerror = null;
      }

      function fail() {
        cleanup();
        script.remove();
        reject(new Error(`脚本加载失败：${id}`));
      }

      script.onerror = fail;
      script.onload = () => {
        const api = getApi();
        if (!api) return fail();
        cleanup();
        resolve(api);
      };
      document.head.appendChild(script);
    }).finally(() => { pending = undefined; });
    return pending;
  };
}
