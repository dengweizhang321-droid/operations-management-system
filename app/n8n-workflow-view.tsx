"use client";

import { useRef, type KeyboardEvent } from "react";
import fullCatalog from "@/lib/imports/chain-catalog.generated.json";
import DingTalkDeliveryAlertBanner from "./dingtalk-delivery-alert-banner";
import ImportChainRulesView, {
  type AutomationPlatformFilter,
  type QueueJumpTarget,
} from "./import-chain-rules-view";
import type { CurrentUser } from "./module-view-shared";
import ShopFollowupView from "./shop-followup-view";
import { moduleSubNavCatalog, type ModuleViewKey } from "./shell/navigation-catalog";
import "./import-monitor.css";

type Props = {
  currentUser: CurrentUser | null;
  moduleView: ModuleViewKey<"n8n_workflows">;
  onModuleViewChange: (view: ModuleViewKey<"n8n_workflows">) => void;
  onOpenQueueRecord?: (target: QueueJumpTarget) => void;
  onOpenBatches?: () => void;
};

// “问题跟进”不是平台页签：不过滤自动化规则，也不显示规则条数。
type PlatformView = Exclude<ModuleViewKey<"n8n_workflows">, "issues">;

const platformByView: Record<PlatformView, { filter: AutomationPlatformFilter; label: string }> = {
  all: { filter: "全部", label: "全部" },
  tmall: { filter: "天猫", label: "天猫" },
  jd: { filter: "京东", label: "京东" },
  douyin: { filter: "抖音", label: "抖音" },
  pdd: { filter: "拼多多", label: "拼多多" },
  erp: { filter: "ERP", label: "ERP平台" },
};

const entityPlatformByKey = new Map(fullCatalog.entities.map((e) => [e.key, e.platform]));
const chainPlatformByKey = new Map(fullCatalog.chains.map((c) => [c.key, c.platform]));

function countRulesForPlatform(filter: AutomationPlatformFilter): number {
  if (filter === "全部") return fullCatalog.rules.length;
  return fullCatalog.rules.filter((rule) => {
    const platform = entityPlatformByKey.get(rule.entityKeys[0]) ?? chainPlatformByKey.get(rule.chainKey);
    return platform === filter;
  }).length;
}

const workflowTabs = moduleSubNavCatalog.n8n_workflows.map((item) => ({
  key: item.view,
  label: item.label,
  count: item.view === "issues" ? null : countRulesForPlatform(platformByView[item.view].filter),
}));

export default function N8nWorkflowView({
  currentUser,
  moduleView,
  onModuleViewChange,
  onOpenQueueRecord,
  onOpenBatches,
}: Props) {
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const activeMeta = moduleView === "issues" ? platformByView.all : platformByView[moduleView] ?? platformByView.all;
  const activeTabId = `automation-platform-tab-${moduleView}`;
  const activePanelId = `automation-platform-panel-${moduleView}`;

  const handleTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let nextIndex: number | null = null;
    if (event.key === "ArrowRight") nextIndex = (index + 1) % workflowTabs.length;
    else if (event.key === "ArrowLeft") nextIndex = (index - 1 + workflowTabs.length) % workflowTabs.length;
    else if (event.key === "Home") nextIndex = 0;
    else if (event.key === "End") nextIndex = workflowTabs.length - 1;
    if (nextIndex === null) return;
    event.preventDefault();
    const key = workflowTabs[nextIndex].key;
    onModuleViewChange(key);
    tabRefs.current[nextIndex]?.focus();
  };

  return (
    <>
      <div className="subnav" role="tablist" aria-label="工作流分类">
        {workflowTabs.map(({ key, label, count }, index) => {
          const selected = key === moduleView;
          return (
            <button
              key={key}
              ref={(element) => { tabRefs.current[index] = element; }}
              id={`automation-platform-tab-${key}`}
              type="button"
              role="tab"
              aria-selected={selected}
              aria-controls={`automation-platform-panel-${key}`}
              tabIndex={selected ? 0 : -1}
              className={selected ? "active" : ""}
              onClick={() => onModuleViewChange(key)}
              onKeyDown={(event) => handleTabKeyDown(event, index)}
            >
              <span>{label}</span>
              {count !== null && <span className="import-tab-count" aria-label={`${count} 条规则`}>{count}</span>}
            </button>
          );
        })}
      </div>
      <DingTalkDeliveryAlertBanner currentUser={currentUser} showManageLink />
      <div role="tabpanel" id={activePanelId} aria-labelledby={activeTabId}>
        {moduleView === "issues" ? <ShopFollowupView currentUser={currentUser} /> : <ImportChainRulesView
          key={moduleView}
          currentUser={currentUser}
          platformFilter={activeMeta.filter}
          platformLabel={activeMeta.label}
          onOpenQueueRecord={onOpenQueueRecord}
          onOpenBatches={onOpenBatches}
        />}
      </div>
    </>
  );
}
