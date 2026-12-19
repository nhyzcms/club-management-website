import { useCallback, useEffect, useState } from "react";
import {
  songApi,
  type SongAIConfig,
  type SongAIConfigInput,
} from "../../../api/song";
import { errMessage } from "./pure";

const SEARCH_PROVIDERS = [
  { key: "", label: "不启用联网搜索" },
  { key: "bocha", label: "博查 Bocha" },
  { key: "deepseek", label: "DeepSeek（联网搜索）" },
  { key: "tavily", label: "Tavily" },
  { key: "serper", label: "Serper (Google)" },
  { key: "searxng", label: "SearXNG（自建）" },
];

type Preset = {
  key: string;
  label: string;
  baseUrl: string;
  model: string;
  timeout: number;
  headers: Record<string, string>;
};

/** OpenCode-GO 用稳定会话串做路由 / prompt cache 键（缺失会 400 MissingSessionID）。 */
function opencodeSessionId(): string {
  return `nhyz-song-review-${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * 服务商预设只填「接入差异」，模型 ID 仍可下拉 / 手填。
 * DeepSeek 与 OpenCode-GO 的头与路径来自 2026-12 实测结论：
 * OpenCode-GO 除 Bearer 外必须带 UA + x-opencode-client + x-opencode-session。
 */
const PRESETS: Preset[] = [
  {
    key: "deepseek",
    label: "DeepSeek",
    baseUrl: "https://api.deepseek.com/v1",
    model: "deepseek-flash",
    timeout: 20,
    headers: {},
  },
  {
    key: "opencode-go",
    label: "OpenCode-GO",
    baseUrl: "https://opencode.ai/zen/go/v1",
    model: "deepseek-v4.1-flash",
    timeout: 60,
    headers: {
      "User-Agent": "nhyz-song-review/1.0",
      "x-opencode-client": "nhyz-song-review",
    },
  },
];

interface Draft {
  enabled: boolean;
  base_url: string;
  api_key: string;
  model: string;
  timeout_seconds: number;
  temperature: number;
  prompt_prefix: string;
  extra_headers_text: string;
  search_provider: string;
  search_api_key: string;
  search_base_url: string;
  search_max_results: number;
  agent_max_steps: number;
}

const EMPTY_DRAFT: Draft = {
  enabled: false,
  base_url: "",
  api_key: "",
  model: "",
  timeout_seconds: 20,
  temperature: 0,
  prompt_prefix: "",
  extra_headers_text: "{}",
  search_provider: "",
  search_api_key: "",
  search_base_url: "",
  search_max_results: 5,
  agent_max_steps: 6,
};

function parseHeaders(text: string): Record<string, string> {
  const raw = text.trim();
  if (!raw) return {};
  let value: unknown;
  try {
    value = JSON.parse(raw);
  } catch {
    throw new Error("自定义请求头必须是合法 JSON（例如 {\"X-Api-Key\": \"...\"}）");
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error("自定义请求头必须是 JSON 对象");
  }
  const headers: Record<string, string> = {};
  Object.entries(value as Record<string, unknown>).forEach(([key, item]) => {
    if (key.trim()) headers[key.trim()] = String(item ?? "");
  });
  return headers;
}

function toDraft(cfg: SongAIConfig): Draft {
  return {
    enabled: cfg.enabled,
    base_url: cfg.base_url || "",
    api_key: "",
    model: cfg.model || "",
    timeout_seconds: cfg.timeout_seconds || 20,
    temperature: cfg.temperature ?? 0,
    prompt_prefix: cfg.prompt_prefix || "",
    extra_headers_text: JSON.stringify(cfg.extra_headers || {}, null, 2),
    search_provider: cfg.search_provider || "",
    search_api_key: "",
    search_base_url: cfg.search_base_url || "",
    search_max_results: cfg.search_max_results ?? 5,
    agent_max_steps: cfg.agent_max_steps ?? 6,
  };
}

function toInput(draft: Draft): SongAIConfigInput {
  return {
    enabled: draft.enabled,
    base_url: draft.base_url.trim(),
    // 留空 = 保持已保存的 Key；只有填了新值才提交。
    ...(draft.api_key.trim() ? { api_key: draft.api_key.trim() } : {}),
    model: draft.model.trim(),
    timeout_seconds: Number(draft.timeout_seconds) || 20,
    temperature: Math.min(2, Math.max(0, Number(draft.temperature) || 0)),
    prompt_prefix: draft.prompt_prefix,
    extra_headers: parseHeaders(draft.extra_headers_text),
    search_provider: draft.search_provider,
    ...(draft.search_api_key.trim() ? { search_api_key: draft.search_api_key.trim() } : {}),
    search_base_url: draft.search_base_url.trim(),
    search_max_results: Number(draft.search_max_results) || 5,
    agent_max_steps: Number(draft.agent_max_steps) || 6,
  };
}

export default function AITab({
  onError,
  onNotice,
}: {
  onError: (message: string) => void;
  onNotice: (message: string) => void;
}) {
  const [cfg, setCfg] = useState<SongAIConfig | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [models, setModels] = useState<string[]>([]);
  /**
   * 模型列表状态决定模型输入形态：拉到列表后只允许下拉选；拉取失败才退回手填。
   * idle = 还没试过（例如 Key 还没配），这时也允许手填，避免把人锁死。
   */
  const [modelsState, setModelsState] = useState<"idle" | "loading" | "ok" | "failed">("idle");
  const [modelsError, setModelsError] = useState("");
  const [advanced, setAdvanced] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testingSearch, setTestingSearch] = useState(false);
  const [loadingModels, setLoadingModels] = useState(false);

  const apply = useCallback((data: SongAIConfig) => {
    setCfg(data);
    setDraft(toDraft(data));
  }, []);

  useEffect(() => {
    setLoading(true);
    songApi
      .aiConfig()
      .then((data) => {
        apply(data);
        // 打开页面就用已保存的连接参数拉一次模型列表：成功则模型只能从列表里选。
        if (data.base_url && data.api_key_set) {
          void fetchModels(
            {
              base_url: data.base_url,
              extra_headers: data.extra_headers,
              timeout_seconds: data.timeout_seconds,
            },
            true,
          );
        }
      })
      .catch((err) => onError(errMessage(err)))
      .finally(() => setLoading(false));
  }, [apply, onError]);

  function patch(part: Partial<Draft>) {
    setDraft((prev) => ({ ...prev, ...part }));
  }

  function applyPreset(key: string) {
    const preset = PRESETS.find((item) => item.key === key);
    if (!preset) return;
    const headers: Record<string, string> = { ...preset.headers };
    if (preset.key === "opencode-go") {
      headers["x-opencode-session"] = opencodeSessionId();
    }
    const headerText = JSON.stringify(headers, null, 2);
    patch({
      base_url: preset.baseUrl,
      model: preset.model,
      timeout_seconds: preset.timeout,
      extra_headers_text: headerText,
    });
    setModels([]);
    setModelsState("idle");
    setModelsError("");
    onError("");
    if (!draft.api_key.trim() && !cfg?.api_key_set) {
      onNotice("已填入预设；填好 API Key 后点「拉取模型列表」，再从列表里选模型。");
      return;
    }
    onNotice(`已填入「${preset.label}」预设，正在获取模型列表…`);
    void fetchModels({
      base_url: preset.baseUrl,
      ...(draft.api_key.trim() ? { api_key: draft.api_key.trim() } : {}),
      extra_headers: headers,
      timeout_seconds: preset.timeout,
    });
  }

  async function undoLastSave() {
    if (!window.confirm("撤销上一次 AI 配置保存？会恢复保存前的连接参数与 Key。")) return;
    onError("");
    onNotice("");
    setSaving(true);
    try {
      const data = await songApi.undoAIConfig();
      apply(data);
      setModels([]);
      onNotice("已撤销上一次 AI 配置保存。");
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setSaving(false);
    }
  }

  async function save() {
    if (modelSelectable && !draft.model.trim()) {
      onError("请先从服务商模型列表中选择模型");
      return;
    }
    setSaving(true);
    onError("");
    onNotice("");
    try {
      const data = await songApi.saveAIConfig(toInput(draft));
      apply(data);
      onNotice("AI 配置已保存（API Key 留空表示未修改）。");
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setSaving(false);
    }
  }

  async function test() {
    setTesting(true);
    onError("");
    onNotice("");
    try {
      const result = await songApi.testAIConfig(toInput(draft));
      if (result.ok) {
        const latency = result.latency_ms != null ? `，耗时 ${result.latency_ms} ms` : "";
        const reply = result.reply ? `，模型回复「${result.reply}」` : "";
        onNotice(`连接正常${latency}${reply}。`);
      } else {
        onError(result.error || "测试连接失败");
      }
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setTesting(false);
    }
  }

  async function testSearch() {
    setTestingSearch(true);
    onError("");
    onNotice("");
    try {
      const result = await songApi.testAISearch(toInput(draft));
      if (result.ok) {
        const latency = result.latency_ms != null ? `，耗时 ${result.latency_ms} ms` : "";
        const count = result.count != null ? `，返回 ${result.count} 条` : "";
        const sample = result.sample_title ? `，首条「${result.sample_title}」` : "";
        onNotice(`联网搜索联通正常${latency}${count}${sample}。`);
      } else {
        onError(result.error || "测试联网搜索失败");
      }
    } catch (err) {
      onError(errMessage(err));
    } finally {
      setTestingSearch(false);
    }
  }

  async function fetchModels(input: SongAIConfigInput, quiet = false) {
    setLoadingModels(true);
    setModelsState("loading");
    setModelsError("");
    if (!quiet) {
      onError("");
      onNotice("");
    }
    try {
      const result = await songApi.aiModels(input);
      if (result.ok && (result.models || []).length > 0) {
        const list = result.models || [];
        setModels(list);
        setModelsState("ok");
        if (!quiet) onNotice(`已从服务商获取 ${list.length} 个模型。`);
      } else if (result.ok) {
        setModels([]);
        setModelsState("failed");
        setModelsError("服务商没有返回任何模型");
        if (!quiet) onError("服务商没有返回任何模型，可手填模型 ID。");
      } else {
        setModels([]);
        setModelsState("failed");
        setModelsError(result.error || "获取模型列表失败");
        if (!quiet) onError(result.error || "获取模型列表失败");
      }
    } catch (err) {
      setModels([]);
      setModelsState("failed");
      setModelsError(errMessage(err));
      if (!quiet) onError(errMessage(err));
    } finally {
      setLoadingModels(false);
    }
  }

  async function loadModels() {
    const input = toInput(draft);
    await fetchModels({
      base_url: input.base_url,
      api_key: input.api_key,
      extra_headers: input.extra_headers,
      timeout_seconds: input.timeout_seconds,
    });
  }

  let parsedHeaders: Record<string, string> = {};
  let headersError = "";
  try {
    parsedHeaders = parseHeaders(draft.extra_headers_text);
  } catch (err: any) {
    headersError = err?.message || "请求头 JSON 不合法";
  }
  const opencodeBase = draft.base_url.toLowerCase().includes("opencode.ai");
  const opencodeRequired = ["user-agent", "x-opencode-client", "x-opencode-session"];
  const missingOpencode = opencodeBase
    ? opencodeRequired.filter((key) => !Object.keys(parsedHeaders)
      .some((item) => item.trim().toLowerCase() === key))
    : [];
  const searchProviderKey = draft.search_provider.trim().toLowerCase();
  const searchProviderLabel = SEARCH_PROVIDERS.find(
    (item) => item.key === searchProviderKey,
  )?.label || searchProviderKey;
  const searchKeyReady = Boolean(draft.search_api_key.trim() || cfg?.search_api_key_set);
  const searchBaseReady = Boolean(draft.search_base_url.trim());
  const searchCheck: { ok: boolean | null; label: string } = !searchProviderKey
    ? { ok: null, label: "联网搜索（未启用，可选）" }
    : searchProviderKey === "searxng" && !searchBaseReady
      ? { ok: false, label: "联网搜索：缺 SearXNG 实例 Base URL" }
      : searchProviderKey !== "searxng" && !searchKeyReady
        ? { ok: false, label: `联网搜索（${searchProviderLabel}）：缺搜索 API Key` }
        : { ok: true, label: `联网搜索已启用（${searchProviderLabel}）` };
  const healthChecks: { ok: boolean | null; label: string }[] = [
    { ok: draft.enabled, label: "启用 AI 初审" },
    { ok: Boolean(draft.base_url.trim()), label: "Base URL" },
    { ok: Boolean(draft.model.trim()), label: "模型 ID" },
    { ok: Boolean(draft.api_key.trim() || cfg?.api_key_set), label: "API Key" },
    ...(opencodeBase
      ? [{ ok: missingOpencode.length === 0 && !headersError, label: "OpenCode 请求头（UA / client / session）" }]
      : []),
    searchCheck,
  ];
  const healthDefect = healthChecks.some((item) => item.ok === false);
  const modelMissing = Boolean(
    models.length > 0 && draft.model.trim() && !models.includes(draft.model.trim()),
  );
  const modelSelectable = modelsState === "ok" && models.length > 0;
  const modelOptions = draft.model && !models.includes(draft.model)
    ? [draft.model, ...models]
    : models;

  function fillOpencodeHeaders() {
    const defaults: Record<string, string> = {
      "User-Agent": "nhyz-song-review/1.0",
      "x-opencode-client": "nhyz-song-review",
      "x-opencode-session": opencodeSessionId(),
    };
    const merged: Record<string, string> = { ...parsedHeaders };
    Object.entries(defaults).forEach(([key, value]) => {
      const existing = Object.keys(merged).find((item) => item.toLowerCase() === key.toLowerCase());
      if (!existing) merged[key] = value;
      else if (!merged[existing]) merged[existing] = value;
    });
    patch({ extra_headers_text: JSON.stringify(merged, null, 2) });
  }

  const busy = loading || saving || testing || testingSearch || loadingModels;

  return (
    <div className="card card-pad song-form">
      <div className="song-form-foot">
        <h3>AI 审核配置</h3>
        <div className="song-badges">
          {cfg?.api_key_set && <span className="badge badge-success">已配置 Key</span>}
          <span className={`badge ${cfg?.ready ? "badge-success" : "badge-neutral"}`}>
            {cfg?.ready ? "可用" : "未启用 / 未配全"}
          </span>
          {cfg?.model && <span className="badge badge-brand">{cfg.model}</span>}
        </div>
      </div>
      <p className="muted">
        文本初审使用 OpenAI 兼容协议：只发歌名、演唱者与链接，不上传音频。
        测试连接与模型列表都用当前填写的草稿参数，不会改动已保存配置。
      </p>

      {cfg?.warnings?.map((item) => (
        <div className="song-alert song-alert-warn" key={item}>{item}</div>
      ))}

      <div className="song-ai-health">
        <div className="song-ai-health-head">
          <b>配置体检</b>
          <span className={`badge ${healthDefect ? "badge-warning" : "badge-success"}`}>
            {healthDefect ? "有缺项" : "全部就绪"}
          </span>
        </div>
        <ul>
          {healthChecks.map((item) => (
            <li
              key={item.label}
              className={item.ok === false ? "bad" : item.ok ? "ok" : "optional"}
            >
              <span>{item.ok === false ? "!" : item.ok ? "✓" : "–"}</span> {item.label}
            </li>
          ))}
        </ul>
        {headersError && <p className="song-hint-error">{headersError}</p>}
        {opencodeBase && missingOpencode.length > 0 && (
          <button className="btn btn-secondary btn-sm" type="button" onClick={fillOpencodeHeaders}>
            补全 OpenCode 请求头（缺 {missingOpencode.join("、")}）
          </button>
        )}
      </div>

      <fieldset className="song-fieldset" disabled={busy}>
        <div className="song-form-grid">
          <label className="field">
            <span>服务商预设</span>
            <select className="select" defaultValue="" onChange={(e) => applyPreset(e.target.value)}>
              <option value="">自定义（不套用预设）</option>
              {PRESETS.map((preset) => (
                <option key={preset.key} value={preset.key}>{preset.label}</option>
              ))}
            </select>
          </label>
          <label className="field song-check-line">
            <span>启用 AI 初审</span>
            <label className="song-check">
              <input
                type="checkbox"
                checked={draft.enabled}
                onChange={(e) => patch({ enabled: e.target.checked })}
              />
              启用（关闭后全部转人工）
            </label>
          </label>
        </div>

        <div className="song-form-grid">
          <label className="field">
            <span>Base URL（OpenAI 兼容，含 /v1）</span>
            <input
              className="input"
              value={draft.base_url}
              placeholder="https://api.deepseek.com/v1"
              onChange={(e) => {
                patch({ base_url: e.target.value });
                // 换了服务商，旧列表不再可信：清空后重新拉取 / 手填。
                setModels([]);
                setModelsState("idle");
                setModelsError("");
              }}
            />
          </label>
          <label className="field">
            <span>API Key</span>
            <input
              className="input"
              type="password"
              autoComplete="new-password"
              value={draft.api_key}
              placeholder={cfg?.api_key_set ? "已保存，留空表示不修改" : "未配置"}
              onChange={(e) => patch({ api_key: e.target.value })}
            />
          </label>
        </div>

        <div className="song-form-grid">
          <label className="field">
            <span>模型 ID</span>
            {modelSelectable ? (
              <>
                <select
                  className="select"
                  value={draft.model}
                  onChange={(e) => patch({ model: e.target.value })}
                >
                  {!draft.model && <option value="">请选择模型</option>}
                  {modelOptions.map((model) => (
                    <option key={model} value={model}>
                      {models.includes(model) ? model : `${model}（不在服务商列表）`}
                    </option>
                  ))}
                </select>
                <small className="muted">
                  已从服务商 /models 获取 {models.length} 个模型，只能从中选择。
                </small>
              </>
            ) : (
              <>
                <input
                  className="input"
                  value={draft.model}
                  placeholder="deepseek-chat"
                  disabled={modelsState === "loading"}
                  onChange={(e) => patch({ model: e.target.value })}
                />
                <small className="muted">
                  {modelsState === "loading"
                    ? "正在从服务商获取模型列表…"
                    : modelsState === "failed"
                      ? (modelsError.includes("手动填写模型 ID")
                        ? `模型列表获取失败：${modelsError}`
                        : `模型列表获取失败（${modelsError || "未知原因"}），可手填模型 ID。`)
                      : "尚未获取模型列表：可点「拉取模型列表」，拉不到时可手填模型 ID。"}
                </small>
              </>
            )}
            {modelMissing && (
              <small className="song-hint-error">
                当前模型不在服务商返回的列表里，可能不可用。
              </small>
            )}
          </label>
          <div className="field song-ai-actions">
            <span>连接检查</span>
            <div className="song-inline-buttons">
              <button className="btn btn-secondary btn-sm" type="button" onClick={loadModels}>
                {loadingModels ? "获取中…" : "拉取模型列表"}
              </button>
              <button className="btn btn-primary btn-sm" type="button" onClick={test}>
                {testing ? "测试中…" : "测试连接"}
              </button>
            </div>
          </div>
        </div>

        <div className="song-section-title">
          <b>联网搜索（审核 Agent 工具）</b>
        </div>
        <div className="song-form-grid">
          <label className="field">
            <span>搜索服务预设</span>
            <select
              className="select"
              value={draft.search_provider}
              onChange={(e) => patch({ search_provider: e.target.value })}
            >
              {SEARCH_PROVIDERS.map((item) => (
                <option key={item.key} value={item.key}>{item.label}</option>
              ))}
            </select>
            <small className="muted">
              审核 Agent 可按需联网查证歌曲背景、作品出处、歌手资料、评论与争议；留空则只凭模型已有知识判定。
            </small>
          </label>
          <label className="field">
            <span>搜索 API Key</span>
            <input
              className="input"
              type="password"
              autoComplete="new-password"
              value={draft.search_api_key}
              placeholder={cfg?.search_api_key_set ? "已保存，留空表示不修改" : "未配置"}
              onChange={(e) => patch({ search_api_key: e.target.value })}
            />
            {draft.search_provider === "deepseek" && (
              <small className="muted">
                填 DeepSeek 开放平台的 API Key（可与上面 AI 用的 Key 相同）；走 DeepSeek 自研搜索引擎，按成功请求计费。
              </small>
            )}
          </label>
        </div>
        {draft.search_provider === "searxng" && (
          <label className="field">
            <span>SearXNG 实例 Base URL</span>
            <input
              className="input"
              value={draft.search_base_url}
              placeholder="https://searx.example.com"
              onChange={(e) => patch({ search_base_url: e.target.value })}
            />
          </label>
        )}
        <div className="song-form-grid">
          <label className="field">
            <span>单次搜索返回条数（1–10）</span>
            <input
              className="input"
              type="number"
              min={1}
              max={10}
              value={draft.search_max_results}
              onChange={(e) => patch({ search_max_results: Number(e.target.value) })}
            />
          </label>
          <label className="field">
            <span>Agent 最大轮数（2–12）</span>
            <input
              className="input"
              type="number"
              min={2}
              max={12}
              value={draft.agent_max_steps}
              onChange={(e) => patch({ agent_max_steps: Number(e.target.value) })}
            />
          </label>
        </div>

        <div className="song-ai-actions">
          <span className="muted">搜索检查</span>
          <div className="song-inline-buttons">
            <button
              className="btn btn-secondary btn-sm"
              type="button"
              onClick={testSearch}
            >
              {testingSearch ? "测试中…" : "测试搜索"}
            </button>
            <span className="muted">用当前搜索参数发一次「上海天气」查询，不落库。</span>
          </div>
        </div>

        <button
          className="btn btn-ghost btn-sm"
          type="button"
          onClick={() => setAdvanced((prev) => !prev)}
        >
          {advanced ? "收起高级选项" : "展开高级选项"}
        </button>

        {advanced && (
          <div className="song-advanced">
            <div className="song-form-grid">
              <label className="field">
                <span>单次超时（秒）</span>
                <input
                  className="input"
                  type="number"
                  min={5}
                  max={120}
                  value={draft.timeout_seconds}
                  onChange={(e) => patch({ timeout_seconds: Number(e.target.value) })}
                />
              </label>
              <label className="field">
                <span>温度（0–2）</span>
                <input
                  className="input"
                  type="number"
                  min={0}
                  max={2}
                  step={0.1}
                  value={draft.temperature}
                  onChange={(e) => patch({ temperature: Number(e.target.value) })}
                />
              </label>
            </div>
            <label className="field">
              <span>自定义请求头（JSON 对象）</span>
              <textarea
                className="textarea"
                rows={4}
                value={draft.extra_headers_text}
                onChange={(e) => patch({ extra_headers_text: e.target.value })}
              />
            </label>
            <label className="field">
              <span>前置提示词（每次请求都会拼在 system 消息前）</span>
              <textarea
                className="textarea"
                rows={4}
                value={draft.prompt_prefix}
                onChange={(e) => patch({ prompt_prefix: e.target.value })}
              />
            </label>
          </div>
        )}
      </fieldset>

      <div className="song-form-foot">
        <span className="muted">
          保存后立即对新的投稿生效；已进入队列的投稿不受影响。
        </span>
        {cfg?.can_undo && (
          <button className="btn btn-ghost" type="button" onClick={undoLastSave} disabled={busy}>
            撤销上次保存
          </button>
        )}
        <button className="btn btn-primary" type="button" onClick={save} disabled={busy}>
          {saving ? "保存中…" : "保存 AI 配置"}
        </button>
      </div>
    </div>
  );
}
