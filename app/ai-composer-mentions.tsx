"use client";

import { useMemo } from "react";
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
  { id: "cmd-review", trigger: "/", label: "/review 经营复盘模式", hint: "切换为结论先行、对比变化与行动建议", badge: "角色", apply: { kind: "preset", preset: "review" } },
  { id: "cmd-report", trigger: "/", label: "/report 报告撰写模式", hint: "按“概述、关键数据、分析、建议”结构化输出", badge: "角色", apply: { kind: "preset", preset: "report" } },
  { id: "cmd-data", trigger: "/", label: "/data 数据核对模式", hint: "只列查询口径、事实与缺口，不做推断", badge: "角色", apply: { kind: "preset", preset: "data" } },
  { id: "cmd-general", trigger: "/", label: "/general 通用助理模式", hint: "恢复默认对话角色", badge: "角色", apply: { kind: "preset", preset: "general" } },
  { id: "cmd-new", trigger: "/", label: "/new 开启新话题", hint: "插入上下文断点，保留历史但不带入后续推理", badge: "快捷", apply: { kind: "replace", text: "新话题" } },
  { id: "cmd-help", trigger: "/", label: "/help 查看可用工具", hint: "列出当前账号有权调用的系统只读工具", badge: "快捷", apply: { kind: "replace", text: "帮助" } },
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
}: {
  draft: string;
  extraSkills?: { id: string; name: string; description?: string }[];
  activeIndex: number;
  onSelect: (item: ComposerSuggestion, triggerStart: number) => void;
}) {
  const trigger = useMemo(() => detectComposerTrigger(draft), [draft]);
  const items = useMemo(() => {
    if (!trigger) return [];
    const skillCommands: ComposerSuggestion[] = (extraSkills ?? []).map((skill) => ({
      id: `skill-${skill.id}`,
      trigger: "/",
      label: `/skill:${skill.id}`,
      hint: skill.description || skill.name,
      badge: "技能",
      apply: { kind: "replace", text: `/skill:${skill.id} ` },
    }));
    const pool = trigger.trigger === "/" ? [...skillCommands, ...SLASH_COMMANDS] : AT_MENTIONS;
    if (!trigger.keyword) return pool.slice(0, 8);
    const kw = trigger.keyword;
    return pool
      .filter((item) =>
        item.label.toLowerCase().includes(kw)
        || item.hint.toLowerCase().includes(kw)
        || (item.badge ?? "").toLowerCase().includes(kw),
      )
      .sort((a, b) => {
        const aLabel = a.label.toLowerCase().includes(kw) ? 1 : 0;
        const bLabel = b.label.toLowerCase().includes(kw) ? 1 : 0;
        return bLabel - aLabel;
      })
      .slice(0, 8);
  }, [trigger, extraSkills]);

  if (!trigger || !items.length) return null;
  const safeIndex = ((activeIndex % items.length) + items.length) % items.length;

  return (
    <div className="ai-composer-mentions" role="listbox" aria-label={trigger.trigger === "/" ? "快捷命令" : "引用业务上下文"}>
      <div className="ai-composer-mentions-head">
        <span>{trigger.trigger === "/" ? "快捷命令 · 按 Enter 选择" : "引用系统业务上下文 · 按 Enter 插入"}</span>
        <small>Esc 关闭</small>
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
