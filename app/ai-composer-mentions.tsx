"use client";

import { useEffect, useMemo, useRef } from "react";
import type { PromptPreset } from "./ai-composer-controls";

export type ComposerSuggestion = {
  id: string;
  trigger: "/" | "@";
  label: string;
  hint: string;
  badge?: string;
  apply:
    | { kind: "preset"; preset: PromptPreset }
    | { kind: "replace"; text: string }
    | { kind: "insert"; text: string };
};

const SLASH_COMMANDS: ComposerSuggestion[] = [
  { id: "cmd-new", trigger: "/", label: "/new 开启新话题", hint: "插入上下文断点，保留历史但不带入后续推理", badge: "快捷", apply: { kind: "replace", text: "新话题" } },
  { id: "cmd-help", trigger: "/", label: "/help 查看可用工具", hint: "列出当前账号有权调用的系统只读查询工具", badge: "快捷", apply: { kind: "replace", text: "帮助" } },
];

const BUILTIN_SKILL_SHORTCUTS: ComposerSuggestion[] = [
  { id: "builtin-review", trigger: "/", label: "/技能:月度经营复盘", hint: "按店铺与品类复盘净销售额、销量与大毛利率变化", badge: "技能", apply: { kind: "replace", text: "请按店铺与品类复盘本期净销售额、销量与大毛利率变化：" } },
  { id: "builtin-stock", trigger: "/", label: "/技能:多仓库存预警", hint: "盘点京东仓、天猫履约仓、广东仓与自营仓缺货风险", badge: "技能", apply: { kind: "replace", text: "请核对京东仓、天猫履约仓、广东仓与自营仓的紧急补货与缺货预警 SKU：" } },
  { id: "builtin-promo", trigger: "/", label: "/技能:推广投产诊断", hint: "拆分重点店铺推广花费、成交与投产比异常", badge: "技能", apply: { kind: "replace", text: "请诊断近 7 天重点店铺推广花费与投产比异常原因：" } },
];

const AT_MENTIONS: ComposerSuggestion[] = [
  { id: "at-freshness", trigger: "@", label: "@数据水位", hint: "先核对销售、库存与网店最新同步截止日期", badge: "口径", apply: { kind: "insert", text: "请先核对当前系统数据新鲜度与截止日期，再" } },
  { id: "at-sales", trigger: "@", label: "@销售分析", hint: "按 ERP 销售品类与店铺口径查询净销售额、销量与大毛利率", badge: "模块", apply: { kind: "insert", text: "【销售分析范围】" } },
  { id: "at-inventory", trigger: "@", label: "@库存健康", hint: "统计京东仓、天猫履约仓、广东仓与自营仓健康分布（排除刷刷仓）", badge: "模块", apply: { kind: "insert", text: "【库存健康与补货范围】" } },
  { id: "at-netshop", trigger: "@", label: "@网店与推广", hint: "查询京东/天猫店铺表现、SKU/SPU 转化与推广花费", badge: "模块", apply: { kind: "insert", text: "【网店与推广表现范围】" } },
  { id: "at-market", trigger: "@", label: "@市场榜单", hint: "查看行业 TOP 榜单、价格带与品牌集中度摘要", badge: "模块", apply: { kind: "insert", text: "【市场 TOP 榜单范围】" } },
  { id: "at-cs", trigger: "@", label: "@客服分析", hint: "聚合客服会话质检与问题分类统计（不含原始隐私）", badge: "模块", apply: { kind: "insert", text: "【客服分析统计范围】" } },
  { id: "at-finance", trigger: "@", label: "@财务与目标", hint: "查看月度营收、费用结构与经营目标达成情况", badge: "模块", apply: { kind: "insert", text: "【财务与目标进度范围】" } },
  { id: "at-jd-zhigao", trigger: "@", label: "@京东·志高商用设备旗舰店", hint: "精确引用店铺名（支持 1-7 天推广深度诊断）", badge: "店铺", apply: { kind: "insert", text: "京东志高商用设备旗舰店" } },
];

export function detectComposerTrigger(draft: string): { trigger: "/" | "@"; keyword: string; startIndex: number } | null {
  if (!draft) return null;
  if (draft.startsWith("/") && !/\s/.test(draft)) {
    return { trigger: "/", keyword: draft.slice(1).toLowerCase(), startIndex: 0 };
  }
  const atMatch = /(?:^|\s)@([^\s@]{0,24})$/.exec(draft);
  if (atMatch) {
    const startIndex = draft.lastIndexOf("@");
    return { trigger: "@", keyword: (atMatch[1] ?? "").toLowerCase(), startIndex };
  }
  return null;
}

export function ComposerSuggestionMenu({
  draft,
  extraSkills,
  activeIndex,
  onSelect,
  onDismiss,
}: {
  draft: string;
  extraSkills?: { id: string; name: string; description?: string }[];
  activeIndex: number;
  onSelect: (item: ComposerSuggestion, triggerStart: number) => void;
  onDismiss?: () => void;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const trigger = useMemo(() => detectComposerTrigger(draft), [draft]);
  const items = useMemo(() => {
    if (!trigger) return [];
    const skillCommands: ComposerSuggestion[] = (extraSkills ?? []).map((skill) => ({
      id: `skill-${skill.id}`,
      trigger: "/",
      label: `/技能:${skill.name}`,
      hint: `${skill.description || skill.name}（/skill:${skill.id}）`,
      badge: "技能",
      apply: { kind: "replace", text: `/skill:${skill.id} ` },
    }));
    const slashPool = skillCommands.length > 0
      ? [...skillCommands, ...SLASH_COMMANDS]
      : [...BUILTIN_SKILL_SHORTCUTS, ...SLASH_COMMANDS];
    const pool = trigger.trigger === "/" ? slashPool : AT_MENTIONS;
    if (!trigger.keyword) return pool.slice(0, 8);
    const kw = trigger.keyword;
    const normalizedKw = kw.replace(/^(技能|skill)[:：]?/, "");
    const skillOnly = kw.startsWith("技能") || kw.startsWith("skill");
    return pool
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
  }, [trigger, extraSkills]);

  const visible = Boolean(trigger && items.length);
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

  if (!trigger || !items.length) return null;
  const safeIndex = ((activeIndex % items.length) + items.length) % items.length;

  return (
    <div ref={rootRef} className="ai-composer-mentions" role="listbox" aria-label={trigger.trigger === "/" ? "技能与快捷指令" : "引用业务上下文"}>
      <div className="ai-composer-mentions-head">
        <span>{trigger.trigger === "/" ? "/技能 与快捷指令 · 按 Enter 选择" : "引用系统业务上下文 · 按 Enter 插入"}</span>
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
      {items.map((item, idx) => (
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
            <strong>{item.label}</strong>
            <small>{item.hint}</small>
          </span>
          {item.badge && <em className="ai-composer-mention-badge">{item.badge}</em>}
        </button>
      ))}
    </div>
  );
}
