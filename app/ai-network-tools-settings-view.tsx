"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { requestJson, type JsonValue } from "@/lib/http/api-client";

type SearchProvider = "" | "bocha" | "tavily" | "model";
type Config = {
  provider: SearchProvider;
  modelId: string;
  baseUrl: string;
  apiKeySuffix: string;
  version: number;
  updatedBy: string;
  updatedAt: string | null;
};
type Status = {
  configured: boolean;
  provider: SearchProvider | null;
  enabled: boolean;
  baseUrl?: string;
  modelId?: string;
  modelName?: string;
  apiKeySuffix?: string | null;
};
type Model = { id: string; name: string; modelName: string };
type Settings = { config: Config; status: Status; providers: SearchProvider[]; models: Model[] };
type Draft = { provider: SearchProvider; modelId: string; baseUrl: string; apiKey: string };

const endpoint = "/api/ai/network-settings";
const providerLabels: Record<Exclude<SearchProvider, "">, string> = { bocha: "博查 Bocha", tavily: "Tavily", model: "指定模型" };
const when = (value: string | null) => value
  ? new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value))
  : "尚未设置";

function draftFromConfig(config: Config): Draft {
  return { provider: config.provider, modelId: config.modelId, baseUrl: config.baseUrl, apiKey: "" };
}

export default function AiNetworkToolsSettingsView() {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const controllerRef = useRef<AbortController | null>(null);
  const generationRef = useRef(0);

  const load = useCallback(async () => {
    const generation = ++generationRef.current;
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setBusy(true); setError(""); setNotice("");
    try {
      const next = await requestJson<Settings>(endpoint, { signal: controller.signal });
      if (controller.signal.aborted || generation !== generationRef.current) return;
      setSettings(next);
      setDraft(draftFromConfig(next.config));
    } catch (reason) {
      if (!controller.signal.aborted && generation === generationRef.current) {
        setError(reason instanceof Error ? reason.message : "读取联网搜索配置失败");
      }
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null;
      if (generation === generationRef.current) setBusy(false);
    }
  }, []);
  useEffect(() => {
    void load();
    return () => {
      controllerRef.current?.abort();
      generationRef.current += 1;
    };
  }, [load]);

  const save = async () => {
    if (!settings || !draft || busy) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const body: Record<string, JsonValue> = { provider: draft.provider, expectedVersion: settings.config.version };
      if (draft.provider === "model") body.modelId = draft.modelId;
      if (draft.provider === "bocha" || draft.provider === "tavily") {
        // Always send baseUrl, even empty: an explicit "" tells the backend to use the
        // provider's default endpoint. Omitting the field instead would make it keep
        // whatever base_url was stored for the previous provider (see web_search_settings.save).
        body.baseUrl = draft.baseUrl.trim();
        if (draft.apiKey.trim()) body.apiKey = draft.apiKey.trim();
      }
      // PATCH returns only { config }; reload the full settings (status, providers, models)
      // instead of rendering the partial response, which crashed the module.
      await requestJson<{ config: Config }>(endpoint, { method: "PATCH", body });
      await load();
      setNotice("联网搜索配置已保存，立即生效。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "保存失败");
      await load();
    } finally { setBusy(false); }
  };

  // Status wording matches main's own read-only panel (provider + model
  // name for "model", key suffix for bocha/tavily) -- only the editable
  // form below is new.
  const statusText = (status: Status) => {
    if (!status.configured) return "尚未配置：数据库与环境变量（TERUISI_WEB_SEARCH_PROVIDER/_API_KEY/_MODEL_ID）均未生效，本轮联网搜索暂不可用。";
    if (status.provider === "model") return `已配置：${providerLabels.model} · 模型 ${status.modelName ?? status.modelId ?? "----"}`;
    const label = status.provider ? providerLabels[status.provider] : "";
    return `已配置：${label} · 密钥尾号 ${status.apiKeySuffix || "----"}${status.baseUrl ? ` · 地址 ${status.baseUrl}` : ""}`;
  };

  return <section className="panel ai-admin-card ai-network-tools-settings" aria-label="AI 联网搜索设置" aria-busy={busy}>
    <div className="section-header">
      <div><h3>AI 联网搜索</h3><p>Pi 智能体“本轮联网”使用的搜索服务；管理员在此配置后立即生效。未配置时回退到运维设置的环境变量。生图模型与尺寸在 AI 空间的图片模型管理中配置。</p></div>
      <button type="button" className="secondary-button" onClick={() => void load()} disabled={busy}>刷新状态</button>
    </div>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {!settings && !busy && !error && <p>正在加载…</p>}
    {settings && <p>{statusText(settings.status)}</p>}
    {settings && draft && <fieldset disabled={busy}>
      <label><span>搜索服务提供方</span>
        <select value={draft.provider} onChange={(event) => setDraft({ ...draft, provider: event.target.value as SearchProvider, apiKey: "", baseUrl: "" })}>
          <option value="">不使用（回退到环境变量）</option>
          <option value="bocha">博查 Bocha</option>
          <option value="tavily">Tavily</option>
          <option value="model">指定模型</option>
        </select>
      </label>
      {draft.provider === "model" && <label><span>搜索模型</span>
        <select value={draft.modelId} onChange={(event) => setDraft({ ...draft, modelId: event.target.value })}>
          <option value="">请选择模型</option>
          {settings.models.map((item) => <option key={item.id} value={item.id}>{item.name}（{item.modelName}）</option>)}
          {draft.modelId && !settings.models.some((item) => item.id === draft.modelId) && <option value={draft.modelId}>已绑定模型不可用（需重新选择）</option>}
        </select>
        <small>仅列出已启用、支持 Responses 协议的文本模型。</small>
      </label>}
      {(draft.provider === "bocha" || draft.provider === "tavily") && <>
        <label><span>API Key</span>
          <input type="password" autoComplete="new-password" value={draft.apiKey}
            onChange={(event) => setDraft({ ...draft, apiKey: event.target.value })}
            placeholder={settings.config.provider === draft.provider ? "同一服务可留空保留现有密钥" : "更换服务提供方必须填写新密钥"} />
          <small>密钥加密保存，保存后仅显示尾号，不会回显。</small>
        </label>
        <label className="ai-form-wide"><span>API 地址（可选）</span>
          <input type="url" value={draft.baseUrl} onChange={(event) => setDraft({ ...draft, baseUrl: event.target.value })}
            placeholder="留空使用官方默认地址" />
          <small>自定义地址仍须在 AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST 的 HTTPS 来源白名单内。</small>
        </label>
      </>}
      <button type="button" onClick={() => void save()} disabled={busy}>保存</button>
      <small>最近更新：{settings.config.updatedBy ? `${settings.config.updatedBy} · ${when(settings.config.updatedAt)}` : "尚无记录"}</small>
    </fieldset>}
  </section>;
}
