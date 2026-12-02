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
export const THINKING_LABELS: Record<string, string> = { off: "关", minimal: "极简", low: "低", medium: "中", high: "高", xhigh: "很高", max: "最高" };
export const thinkingLabel = (level: string | undefined | null) => level ? THINKING_LABELS[level] ?? level : "默认";
export const presetLabel = (preset: string) => PROMPT_PRESETS.find(item => item.value === preset)?.label ?? "通用助理";

const PRESET_VALUES = new Set<string>(PROMPT_PRESETS.map(item => item.value));
export function normalizeChatSettings(value: unknown): ChatComposerSettings {
  const record = value && typeof value === "object" ? value as Record<string, unknown> : {};
  const preset = typeof record.promptPreset === "string" && PRESET_VALUES.has(record.promptPreset) ? record.promptPreset as PromptPreset : "general";
  const extra = typeof record.extraInstructions === "string" ? record.extraInstructions.slice(0, EXTRA_INSTRUCTIONS_LIMIT) : "";
  return { thinkingLevel: typeof record.thinkingLevel === "string" ? record.thinkingLevel : "", promptPreset: preset, extraInstructions: extra };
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
  return {
    ...(value.thinkingLevel ? { thinkingLevel: value.thinkingLevel } : {}),
    ...(value.promptPreset !== "general" ? { promptPreset: value.promptPreset } : {}),
    ...(extra ? { extraInstructions: extra } : {}),
  };
}

export function Icon({ name }: { name: "prompt" | "think" | "shield" | "gear" | "star" | "star-filled" | "panel" | "refresh" | "info" | "chevron" | "plus" | "image" | "paperclip" | "send" | "stop" | "sliders" | "spark" | "bolt" | "search" }) {
  const paths: Record<string, string> = {
    prompt: "M4 5h16M4 10h10M4 15h16M4 20h7",
    think: "M9 18h6M10 22h4M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.3 1 2.1V17h6v-.2c0-.8.4-1.6 1-2.1A7 7 0 0 0 12 2Z",
    shield: "M12 2 4 5v6c0 5 3.4 9.4 8 11 4.6-1.6 8-6 8-11V5Z",
    gear: "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6ZM19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1Z",
    star: "m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9Z",
    "star-filled": "m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1-4.4-4.3 6.1-.9Z",
    panel: "M3 4h18v16H3ZM9 4v16",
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
  };
  return <svg width="15" height="15" viewBox="0 0 24 24" fill={name === "star-filled" || name === "stop" ? "currentColor" : "none"} stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d={paths[name]} /></svg>;
}

/** Button + dialog above the toolbar. Closes on outside pointer, Esc or focus leaving. */
export function ComposerPopover({ label, value, icon, disabled, title, align = "left", wide, children }: {
  label: string; value?: string; icon: ReactNode; disabled?: boolean; title?: string; align?: "left" | "right"; wide?: boolean;
  children: (close: () => void) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => setOpen(false), []);
  const wasOpen = useRef(false);
  // Closing from inside the dialog removes the focused item; hand focus back to the trigger.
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
    <button ref={trigger} type="button" className="ai-composer-trigger" aria-haspopup="dialog" aria-expanded={open} aria-label={value ? `${label}：${value}` : label} title={title ?? label} disabled={disabled} onClick={() => setOpen(current => !current)}>
      {icon}<span className="ai-composer-trigger-label">{label}</span>{value && <span className="ai-composer-trigger-value">{value}</span>}<span className="ai-composer-caret" aria-hidden="true">▾</span>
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

export function PromptControl({ settings, onChange, disabledReason, onOpenConfiguration }: {
  settings: ChatComposerSettings; onChange: (next: Partial<ChatComposerSettings>) => void; disabledReason?: string; onOpenConfiguration?: () => void;
}) {
  return <ComposerPopover label="提示词" value={disabledReason ? undefined : presetLabel(settings.promptPreset)} icon={<Icon name="prompt" />} disabled={!!disabledReason} title={disabledReason ?? "本对话提示词"} wide>
    {close => <PromptForm settings={settings} onApply={next => { onChange(next); close(); }} onOpenConfiguration={onOpenConfiguration ? () => { close(); onOpenConfiguration(); } : undefined} />}
  </ComposerPopover>;
}

function PromptForm({ settings, onApply, onOpenConfiguration }: { settings: ChatComposerSettings; onApply: (next: Partial<ChatComposerSettings>) => void; onOpenConfiguration?: () => void }) {
  const [preset, setPreset] = useState<PromptPreset>(settings.promptPreset);
  const [extra, setExtra] = useState(settings.extraInstructions);
  return <>
    <h4>本对话角色预设</h4>
    <ComposerOptions label="角色预设" value={preset} onSelect={value => setPreset(value as PromptPreset)} options={PROMPT_PRESETS} />
    <label className="ai-composer-field"><span>本对话附加要求（只作用于当前对话）</span>
      <textarea value={extra} maxLength={EXTRA_INSTRUCTIONS_LIMIT} rows={3} placeholder="例如：金额统一用万元，结论先行，每条附数据来源" onChange={event => setExtra(event.target.value)} />
      <small>{extra.length} / {EXTRA_INSTRUCTIONS_LIMIT}</small></label>
    <div className="ai-composer-pop-actions">
      <button type="button" onClick={() => { setExtra(""); onApply({ promptPreset: preset, extraInstructions: "" }); }}>清空</button>
      <button type="button" className="is-primary" onClick={() => onApply({ promptPreset: preset, extraInstructions: extra })}>应用</button>
    </div>
    <div className="ai-composer-pop-foot"><span>全局提示词与业务口径仍自动生效</span>{onOpenConfiguration && <button type="button" onClick={onOpenConfiguration}>全局配置 ›</button>}</div>
  </>;
}

/** Thinking levels for the selected model; "" means the model's own configuration. */
export function ThinkingControl({ value, supported, onSelect, disabled, note }: {
  value: string; supported: string[]; onSelect: (level: string) => void; disabled?: boolean; note?: ReactNode;
}) {
  const hasAny = supported.length > 0;
  const hasMulti = supported.some(level => level !== "off");
  const shown = hasAny ? value : "";
  return <ComposerPopover label="思考" value={thinkingLabel(shown)} icon={<Icon name="think" />} disabled={disabled} title="思考强度" align="right">
    {close => <>
      <h4>思考强度</h4>
      <ComposerOptions label="思考强度" value={shown} onSelect={level => { onSelect(level); close(); }}
        options={[{ value: "", label: "默认（模型配置）" }, ...supported.map(level => ({ value: level, label: thinkingLabel(level), disabled: !hasAny }))]} />
      {!hasAny && <p className="ai-composer-note">当前模型不支持调节思考强度，将沿用模型配置。</p>}
      {hasAny && !hasMulti && <p className="ai-composer-note">当前模型仅支持默认或关闭思考；如需低/中/高档位，请在 AI 管理中配置该模型的推理参数格式。</p>}
      {note}
      <div className="ai-composer-pop-foot"><span>档位按所选模型能力提供；不显示私有思考</span></div>
    </>}
  </ComposerPopover>;
}

export function ChatPermissionControl() {
  return <ComposerPopover label="权限" value="只读查询" icon={<Icon name="shield" />} title="本对话执行权限" align="right" wide>
    {() => <>
      <h4>本对话执行权限</h4>
      <ComposerOptions label="执行权限" value="read" onSelect={() => undefined} options={[{ value: "read", label: "只读查询", hint: "Chat 只读取权限内数据回答，不写入业务数据；需要执行计划或写入请切换到 Agent" }]} />
      <div className="ai-composer-pop-foot"><span>所有模式都不超出账号数据范围</span></div>
    </>}
  </ComposerPopover>;
}
