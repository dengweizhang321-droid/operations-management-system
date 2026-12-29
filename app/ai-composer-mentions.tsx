"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import type { PromptPreset } from "./ai-composer-controls";
import type { AiComposerMentionItem, AiMentionSearchResponse } from "@/lib/ai/model-generation";
import {
  MENTION_KIND_LABELS,
  filterMentionsByKind,
  formatMentionDisambiguation,
  mentionPlatformTone,
} from "@/lib/ai/handoff-builder";

export type MentionKindFilter = "all" | AiComposerMentionItem["kind"];

export type ComposerSuggestion = {
  id: string;
  trigger: "/" | "@";
  label: string;
  hint: string;
  badge?: string;
  platformBadge?: string | null;
  platformTone?: "jd" | "tmall" | "pdd" | "douyin" | "default";
  versionBadge?: string;
  kind?: AiComposerMentionItem["kind"];
  apply:
    | { kind: "preset"; preset: PromptPreset }
    | { kind: "replace"; text: string }
    | { kind: "insert"; text: string };
};

const SLASH_COMMANDS: ComposerSuggestion[] = [
  { id: "cmd-new", trigger: "/", label: "/new 开启新话题", hint: "插入上下文断点，保留历史但不带入后续推理", badge: "快捷", apply: { kind: "replace", text: "新话题" } },
  { id: "cmd-help", trigger: "/", label: "/help 查看可用工具", hint: "列出当前账号有权调用的系统只读查询工具", badge: "快捷", apply: { kind: "replace", text: "帮助" } },
];

const MENTION_TABS: readonly MentionKindFilter[] = ["all", "shop", "product", "project", "file"];
const MENTION_DEBOUNCE_MS = 180;

export function detectComposerTrigger(draft: string): { trigger: "/" | "@"; keyword: string; startIndex: number } | null {
  if (!draft) return null;
  if (draft.startsWith("/") && !/\s/.test(draft)) {
    return { trigger: "/", keyword: draft.slice(1).toLowerCase(), startIndex: 0 };
  }
  const atMatch = /(?:^|\s)@([^\s@]{0,40})$/.exec(draft);
  if (atMatch) {
    const startIndex = draft.lastIndexOf("@");
    return { trigger: "@", keyword: (atMatch[1] ?? "").toLowerCase(), startIndex };
  }
  return null;
}

function mapMentionItemToSuggestion(item: AiComposerMentionItem): ComposerSuggestion {
  const disambiguated = formatMentionDisambiguation(item);
  const badge =
    item.kind === "shop"
      ? "店铺"
      : item.kind === "product"
        ? "型号"
        : item.kind === "project"
          ? "项目"
          : "文件";
  const rawVersion = item.kind === "file" && item.version ? (item.version.startsWith("v") ? item.version : `v${item.version}`) : undefined;
  const labelHasVersion = Boolean(rawVersion && new RegExp(`(?:\\(${rawVersion}\\)|\\b${rawVersion}\\b)`, "i").test(disambiguated.displayLabel));
  const versionBadge = labelHasVersion ? undefined : rawVersion;
  return {
    id: disambiguated.uniqueKey,
    trigger: "@",
    label: disambiguated.displayLabel,
    hint: disambiguated.detailLine,
    badge,
    platformBadge: disambiguated.platformBadge,
    platformTone: disambiguated.platformBadge ? mentionPlatformTone(disambiguated.platformBadge) : "default",
    versionBadge,
    kind: item.kind,
    apply: { kind: "insert", text: item.insertText.trimEnd() },
  };
}

export function ComposerSuggestionMenu({
  draft,
  extraSkills,
  conversationId,
  activeIndex,
  onResetIndex,
  onSelect,
  onDismiss,
}: {
  draft: string;
  extraSkills?: { id: string; name: string; description?: string }[];
  conversationId?: string;
  activeIndex: number;
  onResetIndex?: () => void;
  onSelect: (item: ComposerSuggestion, triggerStart: number) => void;
  onDismiss?: () => void;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const trigger = useMemo(() => detectComposerTrigger(draft), [draft]);
  const [mentionKind, setMentionKind] = useState<MentionKindFilter>("all");
  const [mentionItems, setMentionItems] = useState<AiComposerMentionItem[]>([]);
  const [mentionScoped, setMentionScoped] = useState(false);
  const [mentionLoading, setMentionLoading] = useState(false);
  const [mentionError, setMentionError] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  const requestSeqRef = useRef(0);

  const isAtTrigger = trigger?.trigger === "@";
  const atKeyword = isAtTrigger ? trigger.keyword : "";

  useEffect(() => {
    if (!isAtTrigger) {
      abortRef.current?.abort();
      abortRef.current = null;
      setMentionLoading(false);
      setMentionError("");
      return;
    }

    const seq = ++requestSeqRef.current;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setMentionLoading(true);
    setMentionError("");

    const timer = window.setTimeout(() => {
      const params = new URLSearchParams({
        q: atKeyword,
        kind: mentionKind,
        limit: "16",
      });
      if (conversationId?.trim()) params.set("conversationId", conversationId.trim());

      void fetch(`/api/ai/mentions?${params.toString()}`, {
        cache: "no-store",
        signal: controller.signal,
      })
        .then(async (res) => {
          const payload = (await res.json().catch(() => null)) as (AiMentionSearchResponse & { error?: string }) | null;
          if (controller.signal.aborted || seq !== requestSeqRef.current) return;
          if (!res.ok) {
            setMentionItems([]);
            setMentionError(payload?.error || "引用检索暂不可用");
            return;
          }
          const rawItems = Array.isArray(payload?.items) ? payload.items : [];
          setMentionItems(filterMentionsByKind(rawItems, mentionKind));
          setMentionScoped(Boolean(payload?.scoped));
          setMentionError("");
        })
        .catch((reason: unknown) => {
          if (controller.signal.aborted || seq !== requestSeqRef.current) return;
          setMentionItems([]);
          setMentionError(reason instanceof Error ? reason.message : "检索失败，请稍后重试");
        })
        .finally(() => {
          if (seq === requestSeqRef.current) setMentionLoading(false);
        });
    }, MENTION_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [isAtTrigger, atKeyword, mentionKind, conversationId]);

  const items = useMemo<ComposerSuggestion[]>(() => {
    if (!trigger) return [];
    if (trigger.trigger === "@") {
      return mentionItems.map(mapMentionItemToSuggestion);
    }
    const skillCommands: ComposerSuggestion[] = (extraSkills ?? []).map((skill) => ({
      id: `skill-${skill.id}`,
      trigger: "/",
      label: `/技能:${skill.name}`,
      hint: `${skill.description || skill.name}（/skill:${skill.id}）`,
      badge: "技能",
      apply: { kind: "replace", text: `/skill:${skill.id} ` },
    }));
    const slashPool = [...skillCommands, ...SLASH_COMMANDS];
    if (!trigger.keyword) return slashPool.slice(0, 8);
    const kw = trigger.keyword;
    const normalizedKw = kw.replace(/^(技能|skill)[:：]?/, "");
    const skillOnly = kw.startsWith("技能") || kw.startsWith("skill");
    return slashPool
      .filter((item) => {
        if (skillOnly && item.badge !== "技能") return false;
        if (!normalizedKw) return true;
        return item.label.toLowerCase().includes(normalizedKw)
          || item.hint.toLowerCase().includes(normalizedKw)
          || (item.badge ?? "").toLowerCase().includes(normalizedKw);
      })
      .sort((a, b) => {
        if (!normalizedKw) return 0;
        const aLabel = a.label.toLowerCase().includes(normalizedKw) ? 1 : 0;
        const bLabel = b.label.toLowerCase().includes(normalizedKw) ? 1 : 0;
        return bLabel - aLabel;
      })
      .slice(0, 8);
  }, [trigger, extraSkills, mentionItems]);

  const visible = Boolean(trigger && (isAtTrigger || items.length || draft === "/技能"));
  useEffect(() => {
    if (!visible || !onDismiss) return;
    const handleOutside = (event: PointerEvent) => {
      const target = event.target as HTMLElement | null;
      if (!target) return;
      if (rootRef.current?.contains(target)) return;
      if (target.closest?.("[data-slash-trigger='true']")) return;
      onDismiss();
    };
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      onDismiss();
    };
    document.addEventListener("pointerdown", handleOutside);
    document.addEventListener("keydown", handleEscape, true);
    return () => {
      document.removeEventListener("pointerdown", handleOutside);
      document.removeEventListener("keydown", handleEscape, true);
    };
  }, [visible, onDismiss]);

  if (!trigger || !visible) return null;
  const safeIndex = items.length ? ((activeIndex % items.length) + items.length) % items.length : -1;

  return (
    <div ref={rootRef} className="ai-composer-mentions" role="listbox" aria-label={trigger.trigger === "/" ? "技能与快捷指令" : "按权限引用店铺、商品、项目与文件"}>
      <div className="ai-composer-mentions-head">
        <span>{trigger.trigger === "/" ? "/技能 与快捷指令 · 按 Enter 选择" : "引用授权范围内业务实体 · ↑↓ 切换 · Enter / Tab 插入"}</span>
        <button
          type="button"
          className="ai-composer-mentions-close"
          aria-label="关闭快捷指令菜单"
          onMouseDown={(e) => {
            e.preventDefault();
            onDismiss?.();
          }}
          onClick={() => onDismiss?.()}
        >
          Esc 关闭 ×
        </button>
      </div>

      {isAtTrigger && (
        <div className="ai-composer-mention-tabs" role="tablist" aria-label="引用分类筛选">
          {MENTION_TABS.map((tab) => (
            <button
              key={tab}
              type="button"
              role="tab"
              aria-selected={mentionKind === tab}
              className={`ai-composer-mention-tab${mentionKind === tab ? " is-active" : ""}`}
              onMouseDown={(e) => {
                e.preventDefault();
                setMentionKind(tab);
                onResetIndex?.();
              }}
            >
              {MENTION_KIND_LABELS[tab]}
            </button>
          ))}
        </div>
      )}

      {isAtTrigger && mentionLoading && (
        <p className="ai-composer-mention-state" role="status">正在检索授权范围内的{MENTION_KIND_LABELS[mentionKind]}…</p>
      )}
      {isAtTrigger && !mentionLoading && mentionError && (
        <p className="ai-composer-mention-state is-error" role="alert">{mentionError}</p>
      )}
      {isAtTrigger && !mentionLoading && !mentionError && !items.length && (
        <p className="ai-composer-mention-state" role="status">
          {atKeyword ? `未在授权范围内找到匹配「${atKeyword}」的${MENTION_KIND_LABELS[mentionKind]}` : `当前分类暂无可引用的${MENTION_KIND_LABELS[mentionKind]}`}
        </p>
      )}
      {!isAtTrigger && !items.length && (
        <p className="ai-composer-note" role="status">当前没有可用技能，可关闭菜单继续编辑。</p>
      )}

      {!mentionLoading && items.map((item, idx) => (
        <button
          key={item.id}
          type="button"
          role="option"
          aria-selected={idx === safeIndex}
          className={`ai-composer-mention-item${idx === safeIndex ? " is-active" : ""}`}
          onMouseDown={(e) => {
            e.preventDefault();
            onSelect(item, trigger.startIndex);
          }}
        >
          <span className="ai-composer-mention-main">
            <span className="ai-composer-mention-title-row">
              {item.platformBadge && (
                <em className={`ai-platform-badge is-${item.platformTone ?? "default"}`}>{item.platformBadge}</em>
              )}
              <strong>{item.label}</strong>
              {item.versionBadge && (
                <em className="ai-file-version-badge">{item.versionBadge}</em>
              )}
            </span>
            <small>{item.hint}</small>
          </span>
          {item.badge && <em className="ai-composer-mention-badge">{item.badge}</em>}
        </button>
      ))}

      {isAtTrigger && mentionScoped && (
        <div className="ai-composer-mentions-foot">仅显示当前账号授权范围内的店铺与资料</div>
      )}
    </div>
  );
}
