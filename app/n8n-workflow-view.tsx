"use client";

import ImportChainRulesView from "./import-chain-rules-view";
import type { CurrentUser } from "./module-view-shared";
import { moduleSubNavCatalog, type ModuleViewKey } from "./shell/navigation-catalog";
import "./import-monitor.css";

type View = ModuleViewKey<"n8n_workflows">;
type Props = {
  currentUser: CurrentUser | null;
  moduleView: View;
  onModuleViewChange: (view: View) => void;
};

// Preserve existing deep links. The two promotion views have distinct accounts.
export default function N8nWorkflowView({ currentUser, moduleView, onModuleViewChange }: Props) {
  const ruleKey = moduleView === "jd_promotion_cut_meat" ? "jd-promotion-cutmeat-daily"
    : moduleView === "jd_promotion" ? "jd-promotion-equipment-daily" : undefined;
  return <>
    <nav className="import-chain-actions" aria-label="自动化链路">
      {moduleSubNavCatalog.n8n_workflows.map(({ view, label }) => (
        <button key={view} type="button" aria-pressed={view === moduleView}
          className={view === moduleView ? "primary-button" : "secondary-button"}
          onClick={() => onModuleViewChange(view)}>{label}</button>
      ))}
    </nav>
    <ImportChainRulesView key={moduleView} currentUser={currentUser}
      chainKey={ruleKey ? "jd_promotion" : moduleView} ruleKey={ruleKey} />
  </>;
}
