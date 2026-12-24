"use client";

import { useCallback, useEffect, useRef, useState, type FocusEvent, type ReactNode } from "react";

/** Per-conversation web Chat settings. Empty/general values mean "not sent". */
export type PromptPreset = "general" | "review" | "report" | "data";
export type ChatComposerSettings = { thinkingLevel: string; promptPreset: PromptPreset; extraInstructions: string };
export const DEFAULT_CHAT_SETTINGS: ChatComposerSettings = { thinkingLevel: "", promptPreset: "general", extraInstructions: "" };
export const EXTRA_INSTRUCTIONS_LIMIT = 2000;

export const PROMPT_PRESETS: { value: PromptPreset; label: string; hint: string }[] = [
  { value: "general", label: "通用助理", hint: "默认角色，按问题灵活回答" },
  { value: "review", label: "经营复盘", hint: "结论先行，突出变化原因与行动建议" },
  { value: "report", label: "报告撰写", hint: "结构化成文，适合汇报材料" },
  { value: "data", label: "数据核对", hint: "强调口径、来源与数据差异核对" },
];

/** Claude / Codex style English thinking effort labels (Off intentionally omitted from picker). */
export const THINKING_LABELS: Record<string, string> = {
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra High",
  max: "Max",
};
export const THINKING_SHORT_LABELS: Record<string, string> = {
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "XHigh",
  max: "Max",
};
export const THINKING_HINTS: Record<string, string> = {
  minimal: "极简思考，快速响应",
  low: "轻量推理，适合常规查数",
  medium: "均衡推理，适合日常分析（推荐）",
  high: "深度推理，适合复杂经营诊断",
  xhigh: "超高强度推理（需模型支持）",
  max: "最大推理预算（需模型支持）",
};
export const thinkingLabel = (level: string | undefined | null) => {
  if (!level || level === "off") return "Auto";
  return THINKING_LABELS[level] ?? level;
};
export const thinkingShortLabel = (level: string | undefined | null) => {
  if (!level || level === "off") return "Auto";
  return THINKING_SHORT_LABELS[level] ?? level;
};
export const presetLabel = (preset: string) => PROMPT_PRESETS.find(item => item.value === preset)?.label ?? "通用助理";

const PRESET_VALUES = new Set<string>(PROMPT_PRESETS.map(item => item.value));
export function normalizeChatSettings(value: unknown): ChatComposerSettings {
  const record = value && typeof value === "object" ? value as Record<string, unknown> : {};
  const preset = typeof record.promptPreset === "string" && PRESET_VALUES.has(record.promptPreset) ? record.promptPreset as PromptPreset : "general";
  const extra = typeof record.extraInstructions === "string" ? record.extraInstructions.slice(0, EXTRA_INSTRUCTIONS_LIMIT) : "";
  const rawThinking = typeof record.thinkingLevel === "string" ? record.thinkingLevel : "";
  return { thinkingLevel: rawThinking === "off" ? "" : rawThinking, promptPreset: preset, extraInstructions: extra };
}

/** Per browser, account, workspace module and conversation; "draft" is used until the server returns an id. */
export const chatSettingsKey = (email: string | undefined, module: string, conversationId: string) => `ai-chat-settings:v1:${email ?? "anonymous"}:${module}:${conversationId || "draft"}`;
export function readChatSettings(key: string): ChatComposerSettings {
  try { const raw = localStorage.getItem(key); return raw ? normalizeChatSettings(JSON.parse(raw)) : DEFAULT_CHAT_SETTINGS; } catch { return DEFAULT_CHAT_SETTINGS; }
}
export function writeChatSettings(key: string, value: ChatComposerSettings) {
  try {
    if (!value.thinkingLevel && value.promptPreset === "general" && !value.extraInstructions) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify(value));
  } catch { /* Settings stay in memory for this page when storage is unavailable. */ }
}
export function removeChatSettings(key: string) { try { localStorage.removeItem(key); } catch { /* ignore */ } }

/** Only non-default values are sent, so default requests keep their original digest. */
export function chatSettingsRequestFields(value: ChatComposerSettings): { thinkingLevel?: string; promptPreset?: PromptPreset; extraInstructions?: string } {
  const extra = value.extraInstructions.trim();
  const level = value.thinkingLevel && value.thinkingLevel !== "off" ? value.thinkingLevel : "";
  return {
    ...(level ? { thinkingLevel: level } : {}),
    ...(value.promptPreset !== "general" ? { promptPreset: value.promptPreset } : {}),
    ...(extra ? { extraInstructions: extra } : {}),
  };
}

export type AiIconName =
  | "prompt" | "think" | "shield" | "gear" | "star" | "star-filled" | "panel" | "refresh"
  | "info" | "chevron" | "plus" | "image" | "paperclip" | "send" | "stop" | "sliders"
  | "spark" | "bolt" | "search" | "edit" | "trash" | "copy" | "check" | "panel-right"
  | "bookmark" | "chart" | "box" | "doc" | "close" | "globe" | "more" | "grid" | "power";

export function Icon({ name }: { name: AiIconName }) {
  const paths: Record<AiIconName, string> = {
    prompt: "M4 5h16M4 10h10M4 15h16M4 20h7",
    think: "M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.3 1 2.1V17h6v-.2c0-.8.4-1.6 1-2.1A7 7 0 0 0 12 2Z",
    shield: "M12 2 4 5v6c0 5 3.4 9.4 8 11 4.6-1.6 8-6 8-11V5Z",
    gear: "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6ZM19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1Z",
    star: "m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9Z",
    "star-filled": "m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9Z",
    panel: "M3 4h18v16H3ZM9 4v16",
    "panel-right": "M3 4h18v16H3ZM15 4v16",
    refresh: "M20 7A9 9 0 1 0 21 14M20 3v5h-5",
    info: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM12 11v6M12 7.5v.5",
    chevron: "m6 9 6 6 6-6",
    plus: "M12 5v14M5 12h14",
    image: "M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1Zm0 11 4.5-4.5 3.5 3.5 3-3 5 5M9 9.5a1.2 1.2 0 1 0 0-.01",
    paperclip: "m21.4 11.1-8.5 8.5a5 5 0 0 1-7.1-7.1l9.2-9.2a3.3 3.3 0 1 1 4.7 4.7l-9.2 9.2a1.7 1.7 0 0 1-2.4-2.4l8.5-8.5",
    send: "M12 19V5m-6 6 6-6 6 6",
    stop: "M7 7h10v10H7Z",
    sliders: "M4 6h16M8 6v0a2 2 0 1 0 0-.01M4 12h16M16 12v0a2 2 0 1 0 0-.01M4 18h16M10 18v0a2 2 0 1 0 0-.01",
    spark: "m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5Z",
    bolt: "M13 2 4 14h7l-1 8 9-12h-7l1-8Z",
    search: "m21 21-4.3-4.3M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16Z",
    edit: "M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z",
    trash: "M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6",
    copy: "M9 9h11v12H9ZM15 5V2H2v14h3",
    check: "m5 12 4 4L19 6",
    bookmark: "M6 3h12v18l-6-4-6 4Z",
    chart: "M4 19h16M7 15V9m5 6V5m5 10v-3",
    box: "M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z",
    doc: "M7 3h8l4 4v14H7zM15 3v4h4M10 12h6M10 16h4",
    close: "m6 6 12 12M6 18 18 6",
    globe: "M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM3 12h18M12 3c2.5 2.5 3.5 5.5 3.5 9s-1 6.5-3.5 9c-2.5-2.5-3.5-5.5-3.5-9s1-6.5 3.5-9Z",
    more: "M5 12a1 1 0 1 0 0-.01M12 12a1 1 0 1 0 0-.01M19 12a1 1 0 1 0 0-.01",
    grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
    power: "M18.36 6.64a9 9 0 1 1-12.73 0M12 2v10",
  };
  return <svg width="14" height="14" viewBox="0 0 24 24" fill={name === "star-filled" || name === "stop" ? "currentColor" : "none"} stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

/** Button + dialog above the toolbar. Closes on outside pointer, Esc or focus leaving. */
export function ComposerPopover({ label, value, icon, disabled, title, align = "left", wide, compactLabel = false, active = false, triggerClassName = "", children }: {
  label: string; value?: string; icon: ReactNode; disabled?: boolean; title?: string; align?: "left" | "right"; wide?: boolean; compactLabel?: boolean; active?: boolean; triggerClassName?: string;
  children: (close: () => void) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => setOpen(false), []);
  const wasOpen = useRef(false);
  useEffect(() => {
    if (wasOpen.current && !open && (document.activeElement === document.body || !document.activeElement)) trigger.current?.focus();
    wasOpen.current = open;
  }, [open]);
  useEffect(() => { if (disabled) setOpen(false); }, [disabled]);
  useEffect(() => {
    if (!open) return;
    const outside = (event: PointerEvent) => { if (!root.current?.contains(event.target as Node)) setOpen(false); };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault(); event.stopPropagation(); setOpen(false); trigger.current?.focus();
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("keydown", escape, true);
    return () => { document.removeEventListener("pointerdown", outside); document.removeEventListener("keydown", escape, true); };
  }, [open]);
  const leave = (event: FocusEvent<HTMLDivElement>) => { if (open && event.relatedTarget instanceof Node && !root.current?.contains(event.relatedTarget)) setOpen(false); };
  return <div className="ai-composer-ctl" ref={root} onBlur={leave}>
    <button
      ref={trigger}
      type="button"
      className={`ai-composer-trigger${active ? " is-active" : ""}${triggerClassName ? ` ${triggerClassName}` : ""}`}
      aria-haspopup="dialog"
      aria-expanded={open}
      aria-label={value ? `${label}：${value}` : label}
      title={title ?? label}
      disabled={disabled}
      onClick={() => setOpen(current => !current)}
    >
      {icon}
      {!compactLabel && <span className="ai-composer-trigger-label">{label}</span>}
      {value && <span className="ai-composer-trigger-value">{value}</span>}
      {!compactLabel && <span className="ai-composer-caret" aria-hidden="true">▾</span>}
    </button>
    {open && <div className={`ai-composer-pop ${align === "right" ? "is-right" : ""} ${wide ? "is-wide" : ""}`} role="dialog" aria-label={label}>{children(close)}</div>}
  </div>;
}

/** Radio-style list inside a popover. */
export function ComposerOptions({ label, options, value, onSelect }: {
  label: string; value: string; onSelect: (value: string) => void;
  options: { value: string; label: string; hint?: string; disabled?: boolean }[];
}) {
  return <div className="ai-composer-options" role="radiogroup" aria-label={label}>{options.map(option => <button key={option.value} type="button" role="radio" aria-checked={value === option.value} disabled={option.disabled} onClick={() => onSelect(option.value)}>
    <span className="ai-composer-radio" aria-hidden="true" /><span><strong>{option.label}</strong>{option.hint && <small>{option.hint}</small>}</span>
  </button>)}</div>;
}

/** Left-side image & file picker: two icons on desktop, merged single + menu on narrow viewports. */
export function ComposerAttachControls({
  canAttachImage,
  canAttachFile,
  imageTitle = "添加图片",
  fileTitle = "添加文件",
  onPickImage,
  onPickFile,
}: {
  canAttachImage: boolean;
  canAttachFile: boolean;
  imageTitle?: string;
  fileTitle?: string;
  onPickImage: () => void;
  onPickFile: () => void;
}) {
  const anyEnabled = canAttachImage || canAttachFile;
  return <>
    <div className="ai-attach-split">
      <button
        type="button"
        className="ai-composer-add-btn"
        aria-label="添加图片"
        title={imageTitle}
        disabled={!canAttachImage}
        onClick={onPickImage}
      >
        <Icon name="image" />
      </button>
      <button
        type="button"
        className="ai-composer-add-btn"
        aria-label="添加文件"
        title={fileTitle}
        disabled={!canAttachFile}
        onClick={onPickFile}
      >
        <Icon name="paperclip" />
      </button>
    </div>
    <div className="ai-attach-merged">
      <ComposerPopover label="添加图片或文件" icon={<Icon name="plus" />} disabled={!anyEnabled} title="添加图片或文件" compactLabel triggerClassName="ai-composer-add-btn">
        {close => <>
          <h4>添加图片或文件</h4>
          <div className="ai-composer-options">
            <button type="button" disabled={!canAttachImage} onClick={() => { close(); onPickImage(); }}>
              <Icon name="image" />
              <span><strong>添加图片</strong><small>{imageTitle}</small></span>
            </button>
            <button type="button" disabled={!canAttachFile} onClick={() => { close(); onPickFile(); }}>
              <Icon name="paperclip" />
              <span><strong>添加文件</strong><small>{fileTitle}</small></span>
            </button>
          </div>
        </>}
      </ComposerPopover>
    </div>
  </>;
}

/** Claude / Codex style English thinking effort picker (Off removed). */
export function ThinkingControl({ value, supported, onSelect, disabled, note, onConfigureModel }: {
  value: string; supported: string[]; onSelect: (level: string) => void; disabled?: boolean; note?: ReactNode; onConfigureModel?: () => void;
}) {
  const levels = supported.filter(level => level !== "off");
  const hasAny = levels.length > 0;
  const shown = hasAny && value && levels.includes(value) ? value : "";
  return <ComposerPopover
    label="Thinking"
    value={thinkingShortLabel(shown)}
    icon={<Icon name="think" />}
    disabled={disabled}
    title={`Thinking · ${thinkingLabel(shown)}`}
    align="right"
    compactLabel
    active
    wide={!hasAny}
  >
    {close => <>
      <h4>Thinking</h4>
      <ComposerOptions
        label="Thinking"
        value={shown}
        onSelect={level => { onSelect(level); close(); }}
        options={[
          { value: "", label: "Auto", hint: "沿用所选模型的默认思考配置" },
          ...levels.map(level => ({ value: level, label: thinkingLabel(level), hint: THINKING_HINTS[level] })),
        ]}
      />
      {!hasAny && (
        <p className="ai-composer-note">
          当前模型的「推理参数格式」设为供应商默认，暂未开放档位切换。在模型配置中将其设为 <strong>Reasoning effort</strong>（OpenAI）或 <strong>Thinking</strong> 后，即可在此选择 Low / Medium / High / Extra High。
        </p>
      )}
      {note}
      <div className="ai-composer-pop-foot">
        <span>档位按所选模型能力提供，不展示私有推理正文</span>
        {!hasAny && onConfigureModel && <button type="button" onClick={() => { close(); onConfigureModel(); }}>去模型配置 ›</button>}
      </div>
    </>}
  </ComposerPopover>;
}

export type ModelThinkingOption = { id: string; label: string; searchText?: string; disabled?: boolean };

/** Same case/locale-insensitive match SearchableSelect uses, kept as a pure
 * helper so the filtering behavior is covered without mounting the popover. */
export function filterModelThinkingOptions(options: ModelThinkingOption[], query: string): ModelThinkingOption[] {
  const normalized = query.trim().toLocaleLowerCase("zh-CN");
  if (!normalized) return options;
  return options.filter(option => `${option.label} ${option.searchText ?? ""}`.toLocaleLowerCase("zh-CN").includes(normalized));
}

/** Search input + filtered radio list, mounted fresh each time the parent
 * popover opens (ComposerPopover only renders its children while open) so
 * the search query always starts empty on open without any extra reset
 * wiring, the same way SearchableSelect clears its own query on close. */
function ModelSearchList({ models, selectedModelId, onSelect, searchPlaceholder, emptyLabel, ariaLabel }: {
  models: ModelThinkingOption[]; selectedModelId: string; onSelect: (id: string) => void;
  searchPlaceholder: string; emptyLabel: string; ariaLabel: string;
}) {
  const [query, setQuery] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const visible = filterModelThinkingOptions(models, query);
  return <>
    <div className="ai-composer-model-search" onClick={() => inputRef.current?.focus()}>
      <span aria-hidden="true">⌕</span>
      {/* G6 (reviewer finding): this input sits inside the agent view's own
       * <form onSubmit={send}> (ComposerPopover renders its children inline,
       * not in a portal) -- without stopping Enter here it falls through to
       * the form and submits the composer's draft instead of picking a
       * model. preventDefault unconditionally (parity with the outer
       * textarea's own Enter-to-submit swallow), and additionally select the
       * sole visible match when there is exactly one, exactly like
       * SearchableSelect's own search input does. */}
      <input ref={inputRef} autoFocus type="search" value={query} onChange={event => setQuery(event.target.value)} onKeyDown={event => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        if (visible.length === 1 && !visible[0].disabled) onSelect(visible[0].id);
      }} placeholder={searchPlaceholder} aria-label={`搜索${ariaLabel}`} />
    </div>
    <div className="ai-composer-options ai-composer-model-list" role="radiogroup" aria-label={ariaLabel}>
      {visible.map(option => <button key={option.id} type="button" role="radio" aria-checked={option.id === selectedModelId} disabled={option.disabled} onClick={() => onSelect(option.id)}>
        <span className="ai-composer-radio" aria-hidden="true" /><span><strong>{option.label}</strong></span>
      </button>)}
      {visible.length === 0 && <p className="ai-composer-note">{emptyLabel}</p>}
    </div>
  </>;
}

/** Trigger label for the merged model+thinking picker: "模型名 · 档位". Falls
 * back to a placeholder when no model is selected yet, and omits the
 * separator entirely when there is no model (nothing to pair the level
 * with). The thinking half reuses thinkingShortLabel exactly as ThinkingControl
 * does, so "off"/unset both read as "Auto" -- unchanged from today's picker. */
export function modelThinkingTriggerLabel(modelLabel: string | undefined, thinkingLevel: string | undefined | null, noModelLabel = "未选择模型"): string {
  if (!modelLabel) return noModelLabel;
  return `${modelLabel} · ${thinkingShortLabel(thinkingLevel)}`;
}

/**
 * Merged model + thinking picker (item 7): one ComposerPopover whose trigger
 * shows "模型名 · 档位", with the model list on top (search + list, same
 * matching rule as SearchableSelect) and the thinking levels for the
 * currently selected model on the bottom (identical logic to ThinkingControl
 * -- "off" stays excluded from the selectable list and unset/off both still
 * read "Auto"). A plain search input + filtered list is used instead of
 * nesting a real SearchableSelect: SearchableSelect installs its own
 * capture-less document Escape listener, and ComposerPopover's own Escape
 * listener is capture-phase and calls stopPropagation() -- nesting one
 * inside the other would let Esc close the outer popover while leaving the
 * inner SearchableSelect menu rendered open underneath. This control is its
 * own single popover, so Escape/outside-click only ever has one thing to close.
 */
export function ModelThinkingControl({
  models, selectedModelId, onModel, modelSearchPlaceholder = "搜索模型", modelEmptyLabel = "没有匹配模型", modelAriaLabel = "模型", modelPlaceholder, modelsDisabled,
  thinkingValue, supportedThinking, onThinking, disabled, note, onConfigureModel, thinkingFooterAction,
}: {
  models: ModelThinkingOption[];
  selectedModelId: string;
  onModel: (id: string) => void;
  modelSearchPlaceholder?: string;
  modelEmptyLabel?: string;
  modelAriaLabel?: string;
  /** Shown on the trigger (and in its a11y title) in place of "模型名 · 档位"
   * when no model is selected yet -- e.g. Agent's Codex-specific "没有
   * Responses 模型条目，请先在 AI 管理里配置" vs. the default "未选择模型". */
  modelPlaceholder?: string;
  /** Agent view only: disables just the model list (e.g. while an operation
   * is "active") without disabling the whole popover -- thinking_set stays
   * allowed on a running operation (backend RUNNING_COMMANDS), so `disabled`
   * must stay the looser gate (today: `!writable`) for the picker to still
   * open at all while active. Keeping the whole control's `disabled` equal
   * to the stricter model-only gate would silently remove that existing
   * mid-run thinking adjustment. */
  modelsDisabled?: boolean;
  thinkingValue: string;
  supportedThinking: string[];
  onThinking: (level: string) => void;
  disabled?: boolean;
  note?: ReactNode;
  onConfigureModel?: () => void;
  /** Overrides the default "no levels -> 去模型配置" footer button entirely
   * (e.g. the Agent view also offers "对话详情 ›" once a live status exists,
   * even when levels ARE available) -- called with the same `hasAnyThinking`
   * and `close` the default button would otherwise use. */
  thinkingFooterAction?: (args: { hasAnyThinking: boolean; close: () => void }) => ReactNode;
}) {
  const selectedModel = models.find(model => model.id === selectedModelId);
  const levels = supportedThinking.filter(level => level !== "off");
  const hasAnyThinking = levels.length > 0;
  const shownThinking = hasAnyThinking && thinkingValue && levels.includes(thinkingValue) ? thinkingValue : "";
  const modelOptions = modelsDisabled ? models.map(model => ({ ...model, disabled: true })) : models;
  return <ComposerPopover
    label="模型"
    value={modelThinkingTriggerLabel(selectedModel?.label, shownThinking, modelPlaceholder)}
    icon={<Icon name="think" />}
    disabled={disabled}
    title={`模型与思考 · ${modelThinkingTriggerLabel(selectedModel?.label, shownThinking, modelPlaceholder)}`}
    align="right"
    compactLabel
    active
    wide
    // "模型名 · 档位" has no upper bound on the model name's own length
    // (unlike every other compactLabel trigger here, which shows a short
    // fixed word) -- without a cap the trigger could grow past the
    // composer toolbar's available width and push the send button off
    // narrow viewports. Capped to match the old pre-merge SearchableSelect
    // trigger's own width (.ai-workbench-model, 196px); the full text
    // still reads via this button's own `title` attribute (set above).
    triggerClassName="ai-composer-model-thinking-trigger"
  >
    {close => <>
      <h4>模型</h4>
      <ModelSearchList
        models={modelOptions}
        selectedModelId={selectedModelId}
        onSelect={onModel}
        searchPlaceholder={modelSearchPlaceholder}
        emptyLabel={modelEmptyLabel}
        ariaLabel={modelAriaLabel}
      />
      <h4>Thinking</h4>
      <ComposerOptions
        label="Thinking"
        value={shownThinking}
        onSelect={level => { onThinking(level); close(); }}
        options={[
          { value: "", label: "Auto", hint: "沿用所选模型的默认思考配置" },
          ...levels.map(level => ({ value: level, label: thinkingLabel(level), hint: THINKING_HINTS[level] })),
        ]}
      />
      {!hasAnyThinking && (
        <p className="ai-composer-note">
          当前模型的「推理参数格式」设为供应商默认，暂未开放档位切换。在模型配置中将其设为 <strong>Reasoning effort</strong>（OpenAI）或 <strong>Thinking</strong> 后，即可在此选择 Low / Medium / High / Extra High。
        </p>
      )}
      {note}
      <div className="ai-composer-pop-foot">
        <span>档位按所选模型能力提供，不展示私有推理正文</span>
        {thinkingFooterAction
          ? thinkingFooterAction({ hasAnyThinking, close })
          : !hasAnyThinking && onConfigureModel && <button type="button" onClick={() => { close(); onConfigureModel(); }}>去模型配置 ›</button>}
      </div>
    </>}
  </ComposerPopover>;
}

type PromptFields = Pick<ChatComposerSettings, "promptPreset" | "extraInstructions">;

function PromptEditor({ settings, apply, close }: {
  settings: PromptFields; apply: (fields: PromptFields) => void; close: () => void;
}) {
  const [preset, setPreset] = useState(settings.promptPreset);
  const [extra, setExtra] = useState(settings.extraInstructions);
  return <>
    <h4>本对话提示词</h4>
    <ComposerOptions label="回答方式" value={preset} options={PROMPT_PRESETS} onSelect={value => setPreset(value as PromptPreset)} />
    <label className="ai-composer-field">附加要求
      <textarea value={extra} maxLength={EXTRA_INSTRUCTIONS_LIMIT} onChange={event => setExtra(event.target.value)} />
      <small>保存在此浏览器，随本对话后续消息发送 · {extra.length}/{EXTRA_INSTRUCTIONS_LIMIT}</small>
    </label>
    <div className="ai-composer-pop-actions">
      <button type="button" onClick={() => { setPreset("general"); setExtra(""); }}>恢复默认</button>
      <button type="button" onClick={close}>取消</button>
      <button type="button" className="is-primary" onClick={() => { apply({ promptPreset: preset, extraInstructions: extra.trim() }); close(); }}>应用</button>
    </div>
  </>;
}

export function ChatPromptControl({ settings, onSettings, disabled }: {
  settings: PromptFields; onSettings: (fields: PromptFields) => void; disabled: boolean;
}) {
  return <ComposerPopover label="提示词" value={presetLabel(settings.promptPreset)} icon={<Icon name="prompt" />}
    active={settings.promptPreset !== "general" || !!settings.extraInstructions.trim()} compactLabel wide disabled={disabled}>
    {close => <PromptEditor settings={settings} apply={onSettings} close={close} />}
  </ComposerPopover>;
}

export function ChatPermissionControl() {
  return <ComposerPopover label="权限" value="仅查数" icon={<Icon name="shield" />} title="对话执行权限：仅查数" align="left" compactLabel wide>
    {() => <>
      <h4>对话执行权限</h4>
      <ComposerOptions label="执行权限" value="read" onSelect={() => undefined} options={[{ value: "read", label: "仅查数", hint: "仅读取账号授权范围内的业务数据，不修改数据；需执行多步任务请新建对话并切换至「智能体」" }]} />
      <div className="ai-composer-pop-foot"><span>所有模式均受当前账号数据范围约束</span></div>
    </>}
  </ComposerPopover>;
}

/** Quiet micro progress ring for context usage; shows percentage text only when >= 75%. */
export function ContextRing({
  percent,
  title,
  onClick,
  disabled,
}: {
  percent: number;
  title?: string;
  onClick?: () => void;
  disabled?: boolean;
}) {
  const clamped = Math.max(0, Math.min(100, Math.round(percent)));
  const high = clamped >= 75;
  const r = 6.5;
  const c = 2 * Math.PI * r;
  const dashOffset = c * (1 - clamped / 100);
  const label = title ?? `上下文占用约 ${clamped}%`;
  const inner = <>
    <svg width="16" height="16" viewBox="0 0 18 18" aria-hidden="true">
      <circle cx="9" cy="9" r={r} fill="none" stroke="currentColor" strokeOpacity="0.2" strokeWidth="2" />
      <circle
        cx="9"
        cy="9"
        r={r}
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeDasharray={c}
        strokeDashoffset={dashOffset}
        transform="rotate(-90 9 9)"
      />
    </svg>
    {high && <span className="ai-ctx-ring-pct">{clamped}%</span>}
  </>;
  if (onClick) {
    return (
      <button
        type="button"
        className={`ai-ctx-ring-btn${high ? " is-high" : ""}`}
        title={label}
        aria-label={label}
        disabled={disabled}
        onClick={onClick}
      >
        {inner}
      </button>
    );
  }
  return (
    <span className={`ai-ctx-ring-btn is-static${high ? " is-high" : ""}`} title={label} aria-label={label}>
      {inner}
    </span>
  );
}
