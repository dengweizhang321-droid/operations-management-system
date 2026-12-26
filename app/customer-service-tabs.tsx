"use client";

import type { PageId } from "@/lib/auth/page-catalog";
import { getModuleSubNavItems, type ModuleViewKey } from "./shell/navigation-catalog";

type CustomerServiceView = ModuleViewKey<"customer_service">;

/** In-page tab strip for 客服分析: 会话与聊天记录 / 客服管家 (same look as 网店分析's subnav). */
export default function CustomerServiceTabs({
  active,
  onChange,
  allowedPages,
}: {
  active: CustomerServiceView;
  onChange: (view: CustomerServiceView) => void;
  allowedPages?: readonly PageId[];
}) {
  const items = getModuleSubNavItems("customer_service", { allowedPages });
  return <div className="subnav outlet-subnav" role="tablist" aria-label="客服分析子版块">
    {items.map((item) => <button
      type="button"
      key={item.view}
      role="tab"
      aria-selected={active === item.view}
      className={active === item.view ? "active" : ""}
      onClick={() => onChange(item.view as CustomerServiceView)}
    >{item.label}</button>)}
  </div>;
}
