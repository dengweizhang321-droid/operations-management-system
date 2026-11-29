"use client";

import { useEffect, useRef, useState } from "react";

export type DisplayPreset = {
  id: string;
  name: string;
  viewportScale: number;
  fontScale: number;
  decoupleFont: boolean;
  maxWidthPx: number | null;
};

export type DisplaySettingsState = {
  viewportScale: number;
  fontScale: number;
  decoupleFont: boolean;
  maxWidthPx: number | null;
  presets: DisplayPreset[];
};

const STORAGE_KEY = "teruisi.display.settings.v1";
const MIN_VIEWPORT_SCALE = 60;
const MAX_VIEWPORT_SCALE = 150;
const MIN_FONT_SCALE = 70;
const MAX_FONT_SCALE = 160;
const MIN_MAX_WIDTH = 960;
const MAX_MAX_WIDTH = 3600;
const MAX_CUSTOM_PRESETS = 8;

const VIEWPORT_QUICK_SCALES = [75, 85, 90, 100, 110, 120] as const;
const FONT_QUICK_SCALES = [85, 92, 100, 108, 115, 125] as const;
const WIDTH_QUICK_OPTIONS: ReadonlyArray<{ label: string; value: number | null }> = [
  { label: "全宽铺满", value: null },
  { label: "1680px", value: 1680 },
  { label: "1440px", value: 1440 },
  { label: "1280px", value: 1280 },
];

export const DEFAULT_DISPLAY_SETTINGS: DisplaySettingsState = {
  viewportScale: 100,
  fontScale: 100,
  decoupleFont: true,
  maxWidthPx: null,
  presets: [],
};

function clampInt(value: number, min: number, max: number, fallback: number): number {
  if (!Number.isFinite(value)) return fallback;
  return Math.max(min, Math.min(max, Math.round(value)));
}

function normalizeMaxWidth(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const num = Number(value);
  if (!Number.isFinite(num)) return null;
  return clampInt(num, MIN_MAX_WIDTH, MAX_MAX_WIDTH, 1480);
}

function normalizePreset(raw: unknown): DisplayPreset | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const rec = raw as Record<string, unknown>;
  const name = typeof rec.name === "string" ? rec.name.trim().slice(0, 24) : "";
  const id = typeof rec.id === "string" && rec.id.trim() ? rec.id.trim() : "";
  if (!name || !id) return null;
  return {
    id,
    name,
    viewportScale: clampInt(Number(rec.viewportScale), MIN_VIEWPORT_SCALE, MAX_VIEWPORT_SCALE, 100),
    fontScale: clampInt(Number(rec.fontScale), MIN_FONT_SCALE, MAX_FONT_SCALE, 100),
    decoupleFont: rec.decoupleFont !== false,
    maxWidthPx: normalizeMaxWidth(rec.maxWidthPx),
  };
}

function readStoredSettings(): DisplaySettingsState {
  if (typeof window === "undefined") return DEFAULT_DISPLAY_SETTINGS;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return DEFAULT_DISPLAY_SETTINGS;
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return DEFAULT_DISPLAY_SETTINGS;
    const presets = Array.isArray(parsed.presets)
      ? parsed.presets.map(normalizePreset).filter((item): item is DisplayPreset => item !== null).slice(0, MAX_CUSTOM_PRESETS)
      : [];
    return {
      viewportScale: clampInt(Number(parsed.viewportScale), MIN_VIEWPORT_SCALE, MAX_VIEWPORT_SCALE, 100),
      fontScale: clampInt(Number(parsed.fontScale), MIN_FONT_SCALE, MAX_FONT_SCALE, 100),
      decoupleFont: parsed.decoupleFont !== false,
      maxWidthPx: normalizeMaxWidth(parsed.maxWidthPx),
      presets,
    };
  } catch {
    return DEFAULT_DISPLAY_SETTINGS;
  }
}

function applyDisplayCssVariables(state: DisplaySettingsState) {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  const viewportRatio = state.viewportScale / 100;
  const fontRatio = state.fontScale / 100;
  // Decoupled mode compensates for workspace zoom so font size stays at the user's chosen scale.
  const effectiveFontRatio = state.decoupleFont
    ? Math.max(0.55, Math.min(2.2, fontRatio / viewportRatio))
    : fontRatio;
  const isCustomViewport = state.viewportScale !== 100;
  const isCustomFont = state.fontScale !== 100 || (state.decoupleFont && isCustomViewport);

  root.style.setProperty("--ui-viewport-scale", String(viewportRatio));
  root.style.setProperty("--ui-font-scale", String(fontRatio));
  root.style.setProperty("--ui-effective-font-scale", effectiveFontRatio.toFixed(4));
  root.style.setProperty("--ui-content-max-width", state.maxWidthPx === null ? "none" : `${state.maxWidthPx}px`);
  root.style.setProperty("--ui-content-margin", state.maxWidthPx === null ? "0" : "0 auto");
  root.dataset.uiViewportScaled = isCustomViewport ? "true" : "false";
  root.dataset.uiFontScaled = isCustomFont ? "true" : "false";
}

export default function DisplaySettingsControl() {
  const containerRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [settings, setSettings] = useState<DisplaySettingsState>(DEFAULT_DISPLAY_SETTINGS);
  const [hydrated, setHydrated] = useState(false);
  const [windowWidth, setWindowWidth] = useState<number>(0);

  const [viewportInput, setViewportInput] = useState("100");
  const [fontInput, setFontInput] = useState("100");
  const [widthInput, setWidthInput] = useState("");
  const [presetName, setPresetName] = useState("");
  const [saveNotice, setSaveNotice] = useState("");

  useEffect(() => {
    const stored = readStoredSettings();
    setSettings(stored);
    setViewportInput(String(stored.viewportScale));
    setFontInput(String(stored.fontScale));
    setWidthInput(stored.maxWidthPx === null ? "" : String(stored.maxWidthPx));
    applyDisplayCssVariables(stored);
    setWindowWidth(window.innerWidth);
    setHydrated(true);

    const onResize = () => setWindowWidth(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  useEffect(() => {
    if (!hydrated) return;
    applyDisplayCssVariables(settings);
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(settings));
    } catch {
      /* Ignore storage quota errors; runtime CSS variables still apply. */
    }
  }, [settings, hydrated]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: globalThis.PointerEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const updateViewportScale = (next: number) => {
    const clamped = clampInt(next, MIN_VIEWPORT_SCALE, MAX_VIEWPORT_SCALE, settings.viewportScale);
    setSettings((current) => ({ ...current, viewportScale: clamped }));
    setViewportInput(String(clamped));
  };

  const updateFontScale = (next: number) => {
    const clamped = clampInt(next, MIN_FONT_SCALE, MAX_FONT_SCALE, settings.fontScale);
    setSettings((current) => ({ ...current, fontScale: clamped }));
    setFontInput(String(clamped));
  };

  const updateMaxWidth = (next: number | null) => {
    const normalized = normalizeMaxWidth(next);
    setSettings((current) => ({ ...current, maxWidthPx: normalized }));
    setWidthInput(normalized === null ? "" : String(normalized));
  };

  const commitViewportInput = () => {
    const parsed = Number(viewportInput.trim());
    if (Number.isFinite(parsed) && viewportInput.trim() !== "") updateViewportScale(parsed);
    else setViewportInput(String(settings.viewportScale));
  };

  const commitFontInput = () => {
    const parsed = Number(fontInput.trim());
    if (Number.isFinite(parsed) && fontInput.trim() !== "") updateFontScale(parsed);
    else setFontInput(String(settings.fontScale));
  };

  const commitWidthInput = () => {
    const trimmed = widthInput.trim();
    if (!trimmed) {
      updateMaxWidth(null);
      return;
    }
    const parsed = Number(trimmed);
    if (Number.isFinite(parsed)) updateMaxWidth(parsed);
    else setWidthInput(settings.maxWidthPx === null ? "" : String(settings.maxWidthPx));
  };

  const resetToDefaults = () => {
    setSettings((current) => ({
      ...DEFAULT_DISPLAY_SETTINGS,
      presets: current.presets,
    }));
    setViewportInput("100");
    setFontInput("100");
    setWidthInput("");
    setSaveNotice("已恢复默认显示比例");
  };

  const saveCustomPreset = () => {
    const trimmed = presetName.trim().slice(0, 24);
    const label = trimmed || `方案 ${settings.viewportScale}%/${settings.fontScale}%`;
    const newPreset: DisplayPreset = {
      id: `preset-${Date.now()}`,
      name: label,
      viewportScale: settings.viewportScale,
      fontScale: settings.fontScale,
      decoupleFont: settings.decoupleFont,
      maxWidthPx: settings.maxWidthPx,
    };
    setSettings((current) => {
      const existingIndex = current.presets.findIndex((item) => item.name === label);
      const nextPresets = existingIndex >= 0
        ? current.presets.map((item, idx) => (idx === existingIndex ? { ...newPreset, id: item.id } : item))
        : [newPreset, ...current.presets].slice(0, MAX_CUSTOM_PRESETS);
      return { ...current, presets: nextPresets };
    });
    setPresetName("");
    setSaveNotice(`已保存方案「${label}」`);
  };

  const applyPreset = (preset: DisplayPreset) => {
    setSettings((current) => ({
      ...current,
      viewportScale: preset.viewportScale,
      fontScale: preset.fontScale,
      decoupleFont: preset.decoupleFont,
      maxWidthPx: preset.maxWidthPx,
    }));
    setViewportInput(String(preset.viewportScale));
    setFontInput(String(preset.fontScale));
    setWidthInput(preset.maxWidthPx === null ? "" : String(preset.maxWidthPx));
    setSaveNotice(`已切换到「${preset.name}」`);
  };

  const removePreset = (id: string) => {
    setSettings((current) => ({
      ...current,
      presets: current.presets.filter((item) => item.id !== id),
    }));
  };

  const isCustomized = settings.viewportScale !== 100 || settings.fontScale !== 100 || settings.maxWidthPx !== null;
  const logicalWidth = windowWidth > 0 ? Math.round(windowWidth / (settings.viewportScale / 100)) : null;

  return (
    <div ref={containerRef} className="display-settings-root">
      <button
        type="button"
        className={`secondary-button display-settings-trigger${isCustomized ? " is-customized" : ""}`}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label="显示与缩放设置"
        title="独立调节视口逻辑宽度、字体大小与自定义显示方案"
        onClick={() => {
          setSaveNotice("");
          setOpen((current) => !current);
        }}
      >
        <span>显示</span>
        {isCustomized && (
          <em className="display-settings-badge">
            {settings.viewportScale}%·字{settings.fontScale}%
          </em>
        )}
      </button>

      {open && (
        <section
          className="display-settings-popover"
          role="dialog"
          aria-label="自定义显示设置"
        >
          <header className="display-settings-header">
            <div>
              <strong>显示与视野自定义</strong>
              <small>视野宽度与字体大小彼此独立，实时生效并自动记住</small>
            </div>
            <button
              type="button"
              className="display-settings-reset"
              disabled={!isCustomized && settings.decoupleFont}
              onClick={resetToDefaults}
            >
              恢复默认
            </button>
          </header>

          {/* 1. 视口逻辑宽度 / 视野缩放 */}
          <div className="display-settings-group">
            <div className="display-settings-row-head">
              <label htmlFor="display-viewport-input">视口逻辑宽度（视野缩放）</label>
              <span className="display-settings-meta">
                {logicalWidth ? `等效 ${logicalWidth}px` : `${settings.viewportScale}%`}
              </span>
            </div>
            <div className="display-settings-slider-row">
              <button
                type="button"
                className="display-step-btn"
                aria-label="缩小视野 5%"
                disabled={settings.viewportScale <= MIN_VIEWPORT_SCALE}
                onClick={() => updateViewportScale(settings.viewportScale - 5)}
              >
                −
              </button>
              <input
                type="range"
                min={MIN_VIEWPORT_SCALE}
                max={MAX_VIEWPORT_SCALE}
                step={1}
                value={settings.viewportScale}
                aria-label="视口逻辑宽度缩放滑块"
                onChange={(event) => updateViewportScale(Number(event.target.value))}
              />
              <button
                type="button"
                className="display-step-btn"
                aria-label="放大视野 5%"
                disabled={settings.viewportScale >= MAX_VIEWPORT_SCALE}
                onClick={() => updateViewportScale(settings.viewportScale + 5)}
              >
                +
              </button>
              <div className="display-number-field">
                <input
                  id="display-viewport-input"
                  type="number"
                  min={MIN_VIEWPORT_SCALE}
                  max={MAX_VIEWPORT_SCALE}
                  value={viewportInput}
                  onChange={(event) => setViewportInput(event.target.value)}
                  onBlur={commitViewportInput}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      commitViewportInput();
                    }
                  }}
                />
                <span>%</span>
              </div>
            </div>
            <div className="display-chip-row">
              {VIEWPORT_QUICK_SCALES.map((value) => (
                <button
                  key={value}
                  type="button"
                  className={settings.viewportScale === value ? "active" : ""}
                  onClick={() => updateViewportScale(value)}
                >
                  {value}%
                </button>
              ))}
            </div>
            <small className="display-settings-hint">数值越小，逻辑宽度越大，一屏可看到更多表格列和更多行。</small>
          </div>

          {/* 2. 字体大小独立缩放 */}
          <div className="display-settings-group">
            <div className="display-settings-row-head">
              <label htmlFor="display-font-input">字体大小</label>
              <label className="display-decouple-toggle">
                <input
                  type="checkbox"
                  checked={settings.decoupleFont}
                  onChange={(event) => setSettings((current) => ({ ...current, decoupleFont: event.target.checked }))}
                />
                <span>独立于视野缩放</span>
              </label>
            </div>
            <div className="display-settings-slider-row">
              <button
                type="button"
                className="display-step-btn"
                aria-label="减小字号 5%"
                disabled={settings.fontScale <= MIN_FONT_SCALE}
                onClick={() => updateFontScale(settings.fontScale - 5)}
              >
                −
              </button>
              <input
                type="range"
                min={MIN_FONT_SCALE}
                max={MAX_FONT_SCALE}
                step={1}
                value={settings.fontScale}
                aria-label="字体大小缩放滑块"
                onChange={(event) => updateFontScale(Number(event.target.value))}
              />
              <button
                type="button"
                className="display-step-btn"
                aria-label="增大字号 5%"
                disabled={settings.fontScale >= MAX_FONT_SCALE}
                onClick={() => updateFontScale(settings.fontScale + 5)}
              >
                +
              </button>
              <div className="display-number-field">
                <input
                  id="display-font-input"
                  type="number"
                  min={MIN_FONT_SCALE}
                  max={MAX_FONT_SCALE}
                  value={fontInput}
                  onChange={(event) => setFontInput(event.target.value)}
                  onBlur={commitFontInput}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      commitFontInput();
                    }
                  }}
                />
                <span>%</span>
              </div>
            </div>
            <div className="display-chip-row">
              {FONT_QUICK_SCALES.map((value) => (
                <button
                  key={value}
                  type="button"
                  className={settings.fontScale === value ? "active" : ""}
                  onClick={() => updateFontScale(value)}
                >
                  {value}%
                </button>
              ))}
            </div>
            <small className="display-settings-hint">
              {settings.decoupleFont
                ? "已锁定独立字号：缩小视野看更多列时，文字仍按此比例保持清晰。"
                : "已关闭独立锁定：字号随视野等比缩放，同时叠加此百分比微调。"}
            </small>
          </div>

          {/* 3. 内容区最大宽度自定义 */}
          <div className="display-settings-group">
            <div className="display-settings-row-head">
              <label htmlFor="display-width-input">内容区宽度上限</label>
              <span className="display-settings-meta">
                {settings.maxWidthPx === null ? "全宽自适应" : `居中 ${settings.maxWidthPx}px`}
              </span>
            </div>
            <div className="display-width-controls">
              <div className="display-chip-row">
                {WIDTH_QUICK_OPTIONS.map((option) => (
                  <button
                    key={option.label}
                    type="button"
                    className={settings.maxWidthPx === option.value ? "active" : ""}
                    onClick={() => updateMaxWidth(option.value)}
                  >
                    {option.label}
                  </button>
                ))}
              </div>
              <div className="display-number-field display-width-custom">
                <input
                  id="display-width-input"
                  type="number"
                  min={MIN_MAX_WIDTH}
                  max={MAX_MAX_WIDTH}
                  placeholder="自定义"
                  aria-label="自定义内容区最大宽度像素"
                  value={widthInput}
                  onChange={(event) => setWidthInput(event.target.value)}
                  onBlur={commitWidthInput}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      commitWidthInput();
                    }
                  }}
                />
                <span>px</span>
              </div>
            </div>
          </div>

          {/* 4. 自定义方案保存与一键切换 */}
          <div className="display-settings-group display-presets-group">
            <div className="display-settings-row-head">
              <span>我的自定义方案</span>
              <span className="display-settings-meta">{settings.presets.length} / {MAX_CUSTOM_PRESETS}</span>
            </div>
            <div className="display-preset-save-row">
              <input
                type="text"
                maxLength={24}
                placeholder="输入方案名（如：宽表巡检）"
                aria-label="自定义显示方案名称"
                value={presetName}
                onChange={(event) => setPresetName(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter") {
                    event.preventDefault();
                    saveCustomPreset();
                  }
                }}
              />
              <button
                type="button"
                className="primary-button display-preset-save-btn"
                onClick={saveCustomPreset}
              >
                保存当前
              </button>
            </div>
            {settings.presets.length > 0 && (
              <ul className="display-preset-list">
                {settings.presets.map((preset) => {
                  const matched = settings.viewportScale === preset.viewportScale
                    && settings.fontScale === preset.fontScale
                    && settings.decoupleFont === preset.decoupleFont
                    && settings.maxWidthPx === preset.maxWidthPx;
                  return (
                    <li key={preset.id} className={matched ? "active" : ""}>
                      <button
                        type="button"
                        className="display-preset-apply"
                        onClick={() => applyPreset(preset)}
                      >
                        <strong>{preset.name}</strong>
                        <small>
                          视野 {preset.viewportScale}% · 字号 {preset.fontScale}%
                          {preset.maxWidthPx ? ` · ${preset.maxWidthPx}px` : " · 全宽"}
                        </small>
                      </button>
                      <button
                        type="button"
                        className="display-preset-delete"
                        aria-label={`删除方案 ${preset.name}`}
                        title="删除此方案"
                        onClick={() => removePreset(preset.id)}
                      >
                        ×
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            {saveNotice && <small className="display-settings-notice" role="status">{saveNotice}</small>}
          </div>
        </section>
      )}
    </div>
  );
}
