"use client";

import type { ModuleViewKey } from "../../shell/navigation-catalog";

export const netshopViews = ["outlets", "analysis", "platforms", "products", "promotion"] as const;
export type NetshopView = ModuleViewKey<"shop">;
const labels = ["网店总览", "店铺分析", "平台对比", "商品表现", "推广分析"];

/** Shared shell slot. Columns supply their own component; only active is called.
 * I owns the final map, so no column needs to edit the legacy module file.
 */
export function NetshopModuleSlot({ active, renderers }: {
  active: NetshopView;
  renderers: Partial<Record<NetshopView, () => React.ReactNode>>;
}) {
  return renderers[active]?.() ?? null;
}

export function NetshopNavigation({
  active,
  onChange,
  onPrepareView,
  b2bActive = false,
  onOpenB2b,
  onOpenCustomerService,
  trailing,
}: {
  active: NetshopView;
  onChange: (view: NetshopView) => void;
  onPrepareView?: (view: NetshopView) => void;
  /** 企业购分析独立子视图激活态（不改动 navigation-catalog.ts） */
  b2bActive?: boolean;
  onOpenB2b?: () => void;
  /** 打开「客服分析 › 客服管家」；未提供时按钮保持灰色。 */
  onOpenCustomerService?: () => void;
  /** 极简行内状态胶囊（复用现有子导航栏最右侧空白，不新增横幅行、不改变现有模板布局） */
  trailing?: React.ReactNode;
}) {
  return <div className="subnav outlet-subnav" role="tablist" aria-label="网店分析子版块">
    {netshopViews.map((view, i) => <button
      type="button"
      key={view}
      role="tab"
      aria-selected={!b2bActive && active === view}
      className={!b2bActive && active === view ? "active" : ""}
      onMouseEnter={() => onPrepareView?.(view)}
      onFocus={() => onPrepareView?.(view)}
      onClick={() => onChange(view)}
    >{labels[i]}</button>)}
    {onOpenB2b
      ? <button
          type="button"
          role="tab"
          aria-selected={b2bActive}
          className={b2bActive ? "active" : ""}
          title="京东商智企业购分析（独立子集）"
          onClick={onOpenB2b}
        >企业购分析</button>
      : <button type="button" disabled title="待接入企业购明细">企业购分析</button>}
    {onOpenCustomerService
      ? <button type="button" title="打开客服分析 › 客服管家" onClick={onOpenCustomerService}>客服分析</button>
      : <button type="button" disabled title="待接入客服报表">客服分析</button>}
    {trailing}
  </div>;
}
