"use client";

import { useCallback, useEffect, useState } from "react";
import { requestJson } from "@/lib/http/api-client";

type SearchProvider = "bocha" | "tavily";
type SearchConfig = {
  configured: boolean;
  provider: SearchProvider | null;
  enabled: boolean;
  baseUrl?: string;
  apiKeySuffix?: string;
  version?: number;
};
const endpoint = "/api/ai/network-settings";
const providerLabels: Record<SearchProvider, string> = { bocha: "博查 Bocha", tavily: "Tavily" };

export default function AiNetworkToolsSettingsView() {
  const [config, setConfig] = useState<SearchConfig | null>(null);
  const [provider, setProvider] = useState<SearchProvider>("bocha");
  const [enabled, setEnabled] = useState(false);
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    setBusy(true); setError(""); setNotice("");
    try {
      const { config: next } = await requestJson<{ config: SearchConfig }>(endpoint);
      setConfig(next);
      if (next.provider) setProvider(next.provider);
      setEnabled(next.enabled);
      setBaseUrl(next.baseUrl ?? "");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "读取联网搜索配置失败"); }
    finally { setBusy(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const save = async () => {
    if (busy) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const { config: next } = await requestJson<{ config: SearchConfig }>(endpoint, {
        method: "POST",
        body: { provider, enabled, ...(baseUrl.trim() ? { baseUrl: baseUrl.trim() } : {}),
          ...(apiKey.trim() ? { apiKey: apiKey.trim() } : {}), expectedVersion: config?.version ?? 0 },
      });
      setConfig(next);
      setApiKey("");
      setNotice("联网搜索配置已保存。Pi 智能体会话的“本轮联网”在下一次发送时生效。");
    } catch (reason) { setError(reason instanceof Error ? reason.message : "保存失败"); }
    finally { setBusy(false); }
  };

  return <section className="panel ai-network-tools-settings" aria-label="AI 联网搜索设置" aria-busy={busy}>
    <header>
      <div><h3>AI 联网搜索</h3><p>配置 Pi 智能体“本轮联网”使用的付费搜索服务。仅无数据范围限制的管理员可见和修改；生图模型与尺寸在 AI 空间的图片模型管理中配置。</p></div>
      <span>管理员 · 仅本轮联网授权可用</span>
    </header>
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {config && <>
      <p>{config.configured
        ? `当前：${providerLabels[config.provider ?? "bocha"]} · ${config.enabled ? "已启用" : "已停用"} · 密钥尾号 ${config.apiKeySuffix || "----"}`
        : "尚未配置搜索服务。启用前必须保存一个有效的 API Key。"}</p>
      <fieldset disabled={busy}>
        <legend>搜索服务</legend>
        <label><span>服务商</span>
          <select value={provider} onChange={event => setProvider(event.target.value as SearchProvider)}>
            <option value="bocha">博查 Bocha</option>
            <option value="tavily">Tavily</option>
          </select>
        </label>
        <label><span>API 地址（留空使用官方默认地址）</span>
          <input maxLength={500} placeholder={provider === "bocha" ? "https://api.bochaai.com/v1/web-search" : "https://api.tavily.com/search"}
            value={baseUrl} onChange={event => setBaseUrl(event.target.value)} />
          <small>自定义地址仍须由管理员预先加入 AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST，否则保存会被拒绝。</small>
        </label>
        <label><span>API Key{config.configured ? "（留空保持原密钥不变）" : ""}</span>
          <input type="password" maxLength={2000} autoComplete="off" value={apiKey} onChange={event => setApiKey(event.target.value)} />
        </label>
        <label className="workflow-checkbox-field"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} /><span>启用本轮联网搜索与读取网页</span></label>
      </fieldset>
      <div className="launch-followup-robot-actions">
        <button type="button" className="secondary-button" disabled={busy} onClick={() => void load()}>重新加载</button>
        <button type="button" className="primary-button" disabled={busy || (!config.configured && !apiKey.trim())} onClick={() => void save()}>{busy ? "处理中…" : "保存联网搜索配置"}</button>
      </div>
    </>}
  </section>;
}
