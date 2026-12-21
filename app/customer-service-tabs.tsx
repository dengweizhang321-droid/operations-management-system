"use client";

import { moduleSubNavCatalog, type ModuleViewKey } from "./shell/navigation-catalog";

type CustomerServiceView = ModuleViewKey<"customer_service">;

/** In-page tab strip for 客服分析: 会话与聊天记录 / 客服管家 (same look as 网店分析's subnav). */
export default function CustomerServiceTabs({ active, onChange }: { active: CustomerServiceView; onChange: (view: CustomerServiceView) => void }) {
  return <div className="subnav outlet-subnav" role="tablist" aria-label="客服分析子版块">
    {moduleSubNavCatalog.customer_service.map((item) => <button
      type="button"
      key={item.view}
      role="tab"
      aria-selected={active === item.view}
      className={active === item.view ? "active" : ""}
      onClick={() => onChange(item.view)}
    >{item.label}</button>)}
  </div>;
}
