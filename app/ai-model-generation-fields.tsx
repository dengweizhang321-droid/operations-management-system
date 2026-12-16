"use client";
import { useEffect, useState } from "react";
import type { AiGenerationOptions } from "@/lib/ai/model-generation";

export default function AiModelGenerationFields({ value, protocol, maxTokens, onMaxTokensChange, onChange, temperatureMilli, onTemperatureChange, onPricingValidityChange, fallbackCandidates = [] }: { value: AiGenerationOptions; protocol: string; maxTokens?: number; onMaxTokensChange?: (value: number) => void; temperatureMilli: number; onTemperatureChange: (value: number) => void; onChange: (value: AiGenerationOptions) => void; onPricingValidityChange?: (valid: boolean) => void; fallbackCandidates?: { id: string; name: string }[] }) {
  function set<K extends keyof AiGenerationOptions>(key: K, next: AiGenerationOptions[K]) { onChange({ ...value, [key]: next }); }
  const anthropic = protocol === "anthropic";
  const responses = !anthropic && value.openaiApiMode === "responses";
  const windowTokens = Number.isFinite(value.contextWindowTokens) && value.contextWindowTokens > 0 ? value.contextWindowTokens : 0;
  const outputTokens = typeof maxTokens === "number" && Number.isFinite(maxTokens) && maxTokens > 0 ? maxTokens : 0;
  const safetyReserve = windowTokens > 0 ? Math.max(2048, Math.ceil(windowTokens * 0.05)) : 0;
  const inputBudget = windowTokens > 0 ? windowTokens - outputTokens - safetyReserve : null;
  const tightInputBudget = inputBudget !== null && (inputBudget < 80000 || (windowTokens > 0 && inputBudget / windowTokens < 0.55));
  return <>
    <div className="ai-model-section-title"><strong>生成能力与执行预算</strong><small>按实际供应商端点支持范围填写。更大的额度不会自动提升模型等级。</small></div>
    {!anthropic && <label><span>OpenAI 请求协议</span><select value={value.openaiApiMode ?? "chat_completions"} onChange={e => onChange({ ...value, openaiApiMode: e.target.value as AiGenerationOptions["openaiApiMode"], ...(e.target.value === "responses" && value.reasoningFormat === "thinking" ? { reasoningFormat: "default" as const, reasoningEffort: "default" as const } : {}) })}><option value="chat_completions">Chat Completions</option><option value="responses">Responses（历史保存在本地）</option></select></label>}
    <label><span>正文结构化输出</span><select value={value.structuredOutputSupport ?? "none"} onChange={e => set("structuredOutputSupport", e.target.value as AiGenerationOptions["structuredOutputSupport"])}><option value="none">未声明支持</option><option value="json_schema">原生 JSON Schema（保存后测试）</option></select></label>
    <label>
      <span>上下文窗口 Token（输入 + 输出）</span>
      <input type="number" min={1} step={1} value={value.contextWindowTokens} onChange={e => set("contextWindowTokens", Number(e.target.value))} />
      <small>
        {inputBudget !== null
          ? `估算可用输入预算：${Math.max(0, inputBudget).toLocaleString()} Token（已扣除最大输出 ${outputTokens.toLocaleString()} 与安全余量 ${safetyReserve.toLocaleString()}）。`
          : "可自由填写，按供应商能力配置；须容纳输出与输入空间，系统保守估算历史用量。"}
        {tightInputBudget && " 当前输入预算较紧，多步智能体分析易触发上下文预算暂停；建议按端点能力调大上下文窗口（如 256,000）或调小最大输出（如 16,384）。"}
      </small>
      {tightInputBudget && (
        <span className="ai-model-budget-quick-actions">
          {windowTokens < 256000 && <button type="button" className="text-button" onClick={() => set("contextWindowTokens", 256000)}>窗口设为 256,000</button>}
          {onMaxTokensChange && outputTokens > 16384 && <button type="button" className="text-button" onClick={() => onMaxTokensChange(16384)}>最大输出设为 16,384</button>}
        </span>
      )}
    </label>
    <label><span>对话任务总时限（秒）</span><input type="number" min={0.001} step={0.001} value={value.taskTimeoutMs / 1000} onChange={e => set("taskTimeoutMs", Math.round(Number(e.target.value) * 1000))} /><small>按填写值覆盖模型生成与工具查询，不设产品上限；连接中断或取消会停止生成，其他渠道保留自身预算。</small></label>
    <label><span>温度设置</span><select value={value.temperatureMode} onChange={e => set("temperatureMode", e.target.value as AiGenerationOptions["temperatureMode"])}><option value="default">跟随供应商默认（不发送温度参数）</option><option value="custom">使用自定义温度</option></select>{value.temperatureMode === "custom" && <input aria-label="自定义温度（千分数）" type="number" min={0} step={1} value={temperatureMilli} onChange={e => onTemperatureChange(Number(e.target.value))} />}<small>{value.temperatureMode === "custom" ? "自定义温度按千分数填写：200 = 0.2；可自由调整，以实际端点支持范围为准。" : "不发送温度参数；推理模型不支持温度时使用默认。"}</small></label>
    {!anthropic && !responses && <label><span>输出额度参数格式</span><select value={value.outputTokenParameter} onChange={e => set("outputTokenParameter", e.target.value as AiGenerationOptions["outputTokenParameter"])}><option value="max_tokens">兼容格式 · max_tokens</option><option value="max_completion_tokens">推理模型格式 · max_completion_tokens</option></select><small>以端点文档为准，不根据模型名称猜测。</small></label>}
    <label><span>推理参数格式</span><select value={value.reasoningFormat} onChange={e => onChange({ ...value, reasoningFormat: e.target.value as AiGenerationOptions["reasoningFormat"], reasoningEffort: "default", ...(e.target.value.startsWith("anthropic_") ? { temperatureMode: "default" as const } : {}) })}><option value="default">保持原有方式 / 供应商默认</option>{anthropic ? <><option value="anthropic_budget">Anthropic · 固定思考预算</option><option value="anthropic_adaptive">Anthropic · 自适应思考</option></> : <>{!responses && <option value="thinking">Thinking 开关（端点须支持）</option>}<option value="reasoning_effort">Reasoning effort（端点须支持）</option></>}</select><small>选择 Reasoning effort / Thinking / Anthropic 思考后，对话与智能体界面即可切换 Low / Medium / High / Extra High 档位。</small></label>
    {["thinking", "reasoning_effort", "anthropic_adaptive"].includes(value.reasoningFormat) && <label><span>推理强度</span><select value={value.reasoningEffort} onChange={e => set("reasoningEffort", e.target.value as AiGenerationOptions["reasoningEffort"])}>{(["default", "none", "minimal", "low", "medium", "high", "xhigh", "max"] as const).filter(v => value.reasoningFormat !== "anthropic_adaptive" || ["default", "low", "medium", "high", "max"].includes(v)).map(v => <option value={v} key={v}>{({ default:"跟随供应商默认", none:"无", minimal:"最少", low:"低", medium:"中", high:"高", xhigh:"极高", max:"最大" })[v]}</option>)}</select><small>支持的档位因端点和模型而异。</small></label>}
    {value.reasoningFormat === "anthropic_budget" && <label><span>思考预算 Token</span><input type="number" min={1} step={1} value={value.thinkingBudgetTokens} onChange={e => set("thinkingBudgetTokens", Number(e.target.value))} /><small>可自由填写；必须小于最大输出，给最终正文留出空间。</small></label>}
    {!anthropic && !responses && <label className="checkbox-field"><input type="checkbox" checked={value.includeStreamUsage} onChange={e => set("includeStreamUsage", e.target.checked)} /><span>请求流式 Token 用量</span><small>端点须支持 stream_options.include_usage；未返回用量时显示“未报告”。</small></label>}
    <label className="ai-model-system-prompt"><span>附加系统提示词</span><textarea rows={3} maxLength={8000} value={value.systemPrompt} placeholder="业务背景、分析重点、回复风格…" onChange={e => set("systemPrompt", e.target.value)} /><small>适用于该模型的业务背景与风格；系统数据权限和工具规则始终生效。</small></label>
    <div className="ai-model-section-title"><strong>首字节前自动重试与备用切换（可选）</strong><small>仅在未输出正文前收到 HTTP 429 / 502 / 503 / 504 时按指数退避重试（优先遵守 Retry-After），避免限流或网关抖动中断对话。</small></div>
    <label>
      <span>自动重试次数</span>
      <select
        value={value.retryMaxAttempts == null ? "" : String(value.retryMaxAttempts)}
        onChange={e => {
          const raw = e.target.value;
          if (!raw) {
            const next = { ...value };
            delete next.retryMaxAttempts;
            onChange(next);
          } else {
            set("retryMaxAttempts", Number(raw));
          }
        }}
      >
        <option value="">不自动重试（默认）</option>
        <option value="1">最多重试 1 次（2s）</option>
        <option value="2">最多重试 2 次（2s → 5s）</option>
        <option value="3">最多重试 3 次（2s → 5s → 10s）</option>
      </select>
    </label>
    <label>
      <span>备用切换模型</span>
      <select
        value={value.fallbackModelId ?? ""}
        onChange={e => {
          const raw = e.target.value.trim();
          if (!raw) {
            const next = { ...value };
            delete next.fallbackModelId;
            onChange(next);
          } else {
            set("fallbackModelId", raw);
          }
        }}
      >
        <option value="">不配置备用模型</option>
        {fallbackCandidates.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select>
      <small>主模型重试耗尽仍遇 429/5xx 时，自动切换该启用模型继续本轮回答。</small>
    </label>
    <AiModelPricingFields value={value.pricing} onChange={pricing => onChange({ ...value, pricing })} onValidityChange={onPricingValidityChange} />
  </>;
}

// B2: inputPerMillion and outputPerMillion are a pair -- both empty means
// "not priced" (submits no pricing key at all, identical to today's
// behavior); both filled is the only other accepted state. One filled and
// the other empty is never silently treated as a 0 rate -- it is flagged,
// left uncommitted (onChange is not called, so the parent's pricing value
// stays at whatever it last was -- not what the visible input boxes show),
// and reported via onValidityChange(false) so the caller can actually
// block form submission on it; an inline error alone does not stop a
// submit that reads the parent's stale committed value. Cached-read and
// cache-write rates are each independently optional: empty means "use
// inputPerMillion for that component" (see cost_exact_cents() on the
// backend), not "not priced".
function AiModelPricingFields({ value, onChange, onValidityChange }: { value: AiGenerationOptions["pricing"]; onChange: (next: AiGenerationOptions["pricing"]) => void; onValidityChange?: (valid: boolean) => void }) {
  const [inputText, setInputText] = useState(value?.inputPerMillion != null ? String(value.inputPerMillion) : "");
  const [outputText, setOutputText] = useState(value?.outputPerMillion != null ? String(value.outputPerMillion) : "");
  const [cachedText, setCachedText] = useState(value?.cachedInputPerMillion != null ? String(value.cachedInputPerMillion) : "");
  const [cacheWriteText, setCacheWriteText] = useState(value?.cacheWritePerMillion != null ? String(value.cacheWritePerMillion) : "");
  function commit(nextInput: string, nextOutput: string, nextCached: string, nextCacheWrite: string) {
    const inputEmpty = !nextInput.trim();
    const outputEmpty = !nextOutput.trim();
    const mixed = inputEmpty !== outputEmpty;
    onValidityChange?.(!mixed);
    if (inputEmpty && outputEmpty) { onChange(null); return; }
    if (mixed) return; // Wait for the other required field before committing.
    const parsed = (text: string) => Number(text);
    onChange({
      currency: "CNY",
      inputPerMillion: parsed(nextInput),
      outputPerMillion: parsed(nextOutput),
      cachedInputPerMillion: nextCached.trim() === "" ? null : parsed(nextCached),
      cacheWritePerMillion: nextCacheWrite.trim() === "" ? null : parsed(nextCacheWrite),
    });
  }
  const mixedRequired = (!inputText.trim()) !== (!outputText.trim());
  // The caller (parent form) tracks validity across remounts; this
  // component always remounts fresh (keyed on which model is being
  // edited) seeded from already-valid stored data, so report "valid" once
  // on mount to clear any stale false left over from a previous edit
  // target the user abandoned mid-correction.
  useEffect(() => { onValidityChange?.(!mixedRequired); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  return <div className="ai-model-section-title">
    <strong>单价（元 / 百万 Token，可选）</strong>
    <small>输入单价和输出单价必须同时留空（表示不计价）或同时填写；缓存读取与缓存写入可单独留空，表示按输入单价计。</small>
    {mixedRequired && <p role="alert" className="inventory-feedback inventory-feedback-error">输入单价和输出单价必须同时填写，不能只填一项；留空视为不计价，保存按钮已停用直到修正。</p>}
    <label><span>输入单价</span><input type="number" min={0} step={0.0001} placeholder="留空表示不计价" value={inputText}
      onChange={e => { setInputText(e.target.value); commit(e.target.value, outputText, cachedText, cacheWriteText); }} /></label>
    <label><span>输出单价</span><input type="number" min={0} step={0.0001} placeholder="留空表示不计价" value={outputText}
      onChange={e => { setOutputText(e.target.value); commit(inputText, e.target.value, cachedText, cacheWriteText); }} /></label>
    <label><span>缓存读取单价</span><input type="number" min={0} step={0.0001} placeholder="留空按输入单价计" value={cachedText}
      onChange={e => { setCachedText(e.target.value); commit(inputText, outputText, e.target.value, cacheWriteText); }} /></label>
    <label><span>缓存写入单价</span><input type="number" min={0} step={0.0001} placeholder="留空按输入单价计" value={cacheWriteText}
      onChange={e => { setCacheWriteText(e.target.value); commit(inputText, outputText, cachedText, e.target.value); }} /></label>
  </div>;
}
