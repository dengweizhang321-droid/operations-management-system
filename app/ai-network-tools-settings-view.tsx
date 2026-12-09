"use client";

import { useCallback, useEffect, useState } from "react";
import { requestJson } from "@/lib/http/api-client";

type SearchProvider = "bocha" | "tavily" | "model";
type SearchConfig = {
  configured: boolean;
  provider: SearchProvider | null;
  enabled: boolean;
  baseUrl?: string;
  apiKeySuffix?: string | null;
  modelId?: string;
  modelName?: string;
};
const endpoint = "/api/ai/network-settings";
const providerLabels: Record<SearchProvider, string> = { bocha: "博查 Bocha", tavily: "Tavily", model: "已配置模型中转" };

/**
 * Read-only status: ai_system_settings has no write grant for the production
 * writer role (database_contract.py), so there is no server-side save path
 * here. The search provider, its API key and (optionally) a custom base URL
 * are configured by ops via environment variables read at call time
 * (TERUISI_WEB_SEARCH_PROVIDER / TERUISI_WEB_SEARCH_API_KEY /
 * TERUISI_WEB_SEARCH_BASE_URL) -- this panel only shows whether that is done.
 * provider="model" has no API key of its own: it reuses an already-
 * configured AiModels row's own credential (TERUISI_WEB_SEARCH_MODEL_ID
 * selects which one), so this panel shows that model's own name instead of
 * a key suffix for this provider.
 */
export default function AiNetworkToolsSettingsView() {
  const [config, setConfig] = useState<SearchConfig | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setBusy(true); setError("");
    try {
      const { config: next } = await requestJson<{ config: SearchConfig }>(endpoint);
      setConfig(next);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "读取联网搜索状态失败"); }
    finally { setBusy(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  return <section className="panel ai-network-tools-settings" aria-label="AI 联网搜索状态" aria-busy={busy}>
    <header>
      <div><h3>AI 联网搜索</h3><p>Pi 智能体“本轮联网”使用的搜索服务由运维通过环境变量配置（TERUISI_WEB_SEARCH_PROVIDER / TERUISI_WEB_SEARCH_API_KEY，可选 TERUISI_WEB_SEARCH_BASE_URL；或 TERUISI_WEB_SEARCH_PROVIDER=model 搭配 TERUISI_WEB_SEARCH_MODEL_ID 改用已配置的模型中转），本页仅显示当前状态，不支持在界面保存。生图模型与尺寸在 AI 空间的图片模型管理中配置。</p></div>
      <span>管理员 · 只读状态</span>
    </header>
    {error && <p role="alert">{error}</p>}
    {config && <>
      <p>{config.configured
        ? config.provider === "model"
          ? `已配置：${providerLabels.model} · 模型 ${config.modelName ?? config.modelId ?? "----"}`
          : `已配置：${providerLabels[config.provider ?? "bocha"]} · 密钥尾号 ${config.apiKeySuffix || "----"}${config.baseUrl ? ` · 地址 ${config.baseUrl}` : ""}`
        : "尚未配置搜索服务：TERUISI_WEB_SEARCH_PROVIDER 或对应配置未设置，本轮联网搜索暂不可用。"}</p>
      <button type="button" className="secondary-button" disabled={busy} onClick={() => void load()}>重新加载</button>
    </>}
  </section>;
}
