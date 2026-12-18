"use client";

import { lazy, Suspense, type KeyboardEvent } from "react";
import { useMemo, useState } from "react";

import type { AiPageContext } from "@/lib/ai/page-context";
import type { ModuleViewKey } from "./shell/navigation-catalog";
import type { AppCurrentUser } from "./shell/view-contract";

const AiAssistantView = lazy(() => import("./ai-assistant-view"));
const AiConversationWorkspace = lazy(() => import("./ai-conversation-workspace"));
const AiAgentWorkflowView = lazy(() => import("./ai-agent-workflow-view"));
const AiMemoryView = lazy(() => import("./ai-memory-view"));
const AiSpaceView = lazy(() => import("./ai-space-view"));
const AiSpaceManagementView = lazy(() => import("./ai-space-management-view"));
const AiNetworkToolsSettingsView = lazy(() => import("./ai-network-tools-settings-view"));
const AiReportWorkbenchView = lazy(() => import("./ai-report-workbench-view"));
const AiPromptSettingsView = lazy(() => import("./ai-prompt-settings-view"));
const AiDailyTaskDrafts = lazy(() => import("./ai-daily-task-drafts"));
const AiProjectsPanel = lazy(() => import("./ai-projects-panel"));
const AiKnowledgeBaseView = lazy(() => import("./ai-knowledge-base-view"));
const AiDingTalkSchedulesView = lazy(() => import("./ai-dingtalk-schedules-view"));
const AiCustomerServiceAutoAnalysisSettingsView = lazy(() => import("./ai-customer-service-auto-analysis-settings-view"));

type AiView = ModuleViewKey<"ai">;
type AgentsSubTab = "projects" | "drafts" | "workflows";
type ScheduledSubTab = "dingtalk" | "auto_analysis";
type ManagementSubTab = "models" | "image" | "channels" | "tools";

const aiViews: readonly AiView[] = ["agents", "space", "pipelines", "reports", "skills", "scheduled", "memory", "configuration", "management"];

const aiViewLabels: Record<AiView, string> = {
  assistant: "AI 对话",
  agents: "项目与任务",
  space: "AI 空间",
  pipelines: "分析流水线",
  reports: "报告模板",
  skills: "技能库",
  scheduled: "定时任务",
  memory: "个人记忆",
  configuration: "口径与知识",
  management: "AI 管理",
};

const aiViewZones: readonly { id: string; label: string; views: readonly AiView[] }[] = [
  { id: "work", label: "日常工作", views: ["agents", "space"] },
  { id: "automation", label: "报告与自动", views: ["pipelines", "reports", "skills", "scheduled"] },
  { id: "knowledge", label: "记忆与知识", views: ["memory", "configuration"] },
  { id: "governance", label: "底座治理", views: ["management"] },
];

type QuickFeatureEntry = {
  id: string;
  title: string;
  zone: string;
  view: AiView;
  subTab?: string;
  adminOnly?: boolean;
  keywords: string;
};

const QUICK_FEATURES: readonly QuickFeatureEntry[] = [
  { id: "drafts", title: "待确认执行卡（钉钉 DWS / 推广草稿）", zone: "项目与任务", view: "agents", subTab: "drafts", keywords: "确认卡 dws 钉钉待办 审批 推广建议 草稿 执行" },
  { id: "projects", title: "专题项目空间（共享资料与置顶备忘）", zone: "项目与任务", view: "agents", subTab: "projects", keywords: "项目 专项 作战室 资料 备忘 线程" },
  { id: "workflows", title: "后台 Agent 任务与 DAG 工作流", zone: "项目与任务", view: "agents", subTab: "workflows", keywords: "agent dag 工作流 跑批 节点 复核" },
  { id: "space", title: "商品视觉生成与素材库", zone: "AI 空间", view: "space", keywords: "生图 主图 sku 规格图 详情图 海报 视觉 素材" },
  { id: "pipeline-runs", title: "我的经营报告任务与标准流水线", zone: "分析流水线", view: "pipelines", subTab: "standard", adminOnly: true, keywords: "周报 库存报告 推广复盘 报告下载 复核 流水线" },
  { id: "business-workbench", title: "深度取数工作台与京东词货筛查", zone: "分析流水线", view: "pipelines", subTab: "workbench", adminOnly: true, keywords: "经营分析工作台 取数 证据采集 词货 筛查 关键词" },
  { id: "report-templates", title: "报告模板（章节骨架与写作规范）", zone: "报告模板", view: "reports", adminOnly: true, keywords: "报告模板 章节 格式 html excel 写作规则" },
  { id: "skill-packages", title: "核心 Skill 技能包（本地同步 / ZIP）", zone: "技能库", view: "skills", subTab: "packages", adminOnly: true, keywords: "skill 技能包 zip 同步 脚本 Codex技能" },
  { id: "text-skills", title: "轻量文字分析方法（触发词匹配）", zone: "技能库", view: "skills", subTab: "methods", adminOnly: true, keywords: "文字技能 触发词 方法 md 导入导出" },
  { id: "skill-candidates", title: "Agent 提炼方法候选审核发布", zone: "技能库", view: "skills", subTab: "candidates", adminOnly: true, keywords: "提炼 候选 发布 审核方法" },
  { id: "dingtalk-schedules", title: "钉钉定时推送（问数 / 截图 / 报告）", zone: "定时任务", view: "scheduled", subTab: "dingtalk", adminOnly: true, keywords: "定时任务 钉钉推送 截图 日报 周报 投递账本" },
  { id: "cs-auto-analysis", title: "客服会话后台自动分析开关", zone: "定时任务", view: "scheduled", subTab: "auto_analysis", adminOnly: true, keywords: "客服 自动分析 历史积压 开关" },
  { id: "memory", title: "个人记忆（偏好 / 术语 / 业务背景）", zone: "个人记忆", view: "memory", keywords: "个人记忆 偏好 术语 习惯 仅自己生效" },
  { id: "business-rules", title: "业务口径规则（通用与分领域口径）", zone: "口径与知识", view: "configuration", subTab: "business", adminOnly: true, keywords: "业务口径 指标 公式 领域规则 毛利 退货 库存口径" },
  { id: "knowledge-rag", title: "产品知识库（参数表 / 说明书 RAG）", zone: "口径与知识", view: "configuration", subTab: "knowledge", adminOnly: true, keywords: "产品知识库 rag 向量 参数表 说明书 售后问答 召回" },
  { id: "global-prompt", title: "全局提示词（角色与回答风格）", zone: "口径与知识", view: "configuration", subTab: "global", adminOnly: true, keywords: "全局提示词 system prompt 角色 语气 小特" },
  { id: "codex-guidance", title: "Codex 智能体独立指令与预算仿真", zone: "口径与知识", view: "configuration", subTab: "codex", adminOnly: true, keywords: "codex 智能体 指令 试点 预算 token 规则v2" },
  { id: "models-cost", title: "对话/视觉/向量模型配置与近 7 天费用", zone: "AI 管理", view: "management", subTab: "models", adminOnly: true, keywords: "模型 api key 密钥 默认模型 费用 账单 token 连通测试 embedding rerank" },
  { id: "image-models", title: "生图模型与电商场景提示词模板", zone: "AI 管理", view: "management", subTab: "image", adminOnly: true, keywords: "图片模型 生图模板 尺寸 准入测试 openai images" },
  { id: "channels-network", title: "聊天通知渠道与 AI 联网搜索设置", zone: "AI 管理", view: "management", subTab: "channels", adminOnly: true, keywords: "渠道 webhook 钉钉机器人 企业微信 联网搜索 bocha 博查 tavily" },
  { id: "tool-catalog", title: "中央 AI 工具目录（权限与超时核查）", zone: "AI 管理", view: "management", subTab: "tools", adminOnly: true, keywords: "中央工具 工具目录 只读工具 白名单 超时" },
];

function AiViewLoading({ label }: { label: string }) {
  return <section className="panel data-state" role="status" aria-live="polite">
    <span className="state-spinner" />
    <strong>正在加载{label}</strong>
    <p>仅载入当前工作区所需的界面与数据…</p>
  </section>;
}

export default function AiModuleView({
  currentUser,
  externalChat = false,
  initialContextPrompt = "",
  initialPageContext = null,
  moduleView,
  onModuleViewChange,
}: {
  currentUser: AppCurrentUser | null;
  externalChat?: boolean;
  initialContextPrompt?: string;
  initialPageContext?: AiPageContext | null;
  moduleView: AiView;
  onModuleViewChange: (view: AiView) => void;
}) {
  const canManage = currentUser?.role === "admin" && !currentUser.scopeRestricted;
  const availableViews = canManage
    ? aiViews
    : aiViews.filter((view) => view === "agents" || view === "space" || view === "memory");

  const hasAgentContextHandoff = Boolean(initialContextPrompt.trim() || initialPageContext);
  const [agentsTab, setAgentsTab] = useState<AgentsSubTab>(hasAgentContextHandoff ? "workflows" : "projects");
  const [pendingDraftCount, setPendingDraftCount] = useState(0);
  const [scheduledTab, setScheduledTab] = useState<ScheduledSubTab>("dingtalk");
  const [managementTab, setManagementTab] = useState<ManagementSubTab>("models");
  const [requestedSubTab, setRequestedSubTab] = useState<{ view: AiView; tab: string; nonce: number } | null>(null);
  const [finderQuery, setFinderQuery] = useState("");
  const [finderOpen, setFinderOpen] = useState(false);

  const effectiveAgentsTab: AgentsSubTab = hasAgentContextHandoff && requestedSubTab?.view !== "agents"
    ? "workflows"
    : agentsTab;

  const visibleQuickFeatures = useMemo(() => {
    const allowed = QUICK_FEATURES.filter((item) => !item.adminOnly || canManage);
    const q = finderQuery.trim().toLocaleLowerCase();
    if (!q) return allowed.slice(0, 8);
    return allowed.filter((item) =>
      `${item.title} ${item.zone} ${item.keywords}`.toLocaleLowerCase().includes(q),
    );
  }, [canManage, finderQuery]);

  const jumpToFeature = (entry: QuickFeatureEntry) => {
    if (entry.view !== moduleView) onModuleViewChange(entry.view);
    if (entry.subTab) {
      if (entry.view === "agents") setAgentsTab(entry.subTab as AgentsSubTab);
      if (entry.view === "scheduled") setScheduledTab(entry.subTab as ScheduledSubTab);
      if (entry.view === "management") setManagementTab(entry.subTab as ManagementSubTab);
      setRequestedSubTab({ view: entry.view, tab: entry.subTab, nonce: Date.now() });
    }
    setFinderQuery("");
    setFinderOpen(false);
  };

  const changeWithKeyboard = (event: KeyboardEvent<HTMLButtonElement>, current: AiView) => {
    if (!(["ArrowLeft", "ArrowRight", "Home", "End"] as string[]).includes(event.key)) return;
    event.preventDefault();
    const index = availableViews.indexOf(current);
    const next = event.key === "Home"
      ? availableViews[0]!
      : event.key === "End"
        ? availableViews.at(-1)!
        : availableViews[(index + (event.key === "ArrowRight" ? 1 : -1) + availableViews.length) % availableViews.length]!;
    onModuleViewChange(next);
    window.setTimeout(() => document.getElementById(`ai-tab-${next}`)?.focus(), 0);
  };

  const visibleZones = aiViewZones
    .map((zone) => ({ ...zone, items: zone.views.filter((view) => availableViews.includes(view)) }))
    .filter((zone) => zone.items.length > 0);

  return <>
    {moduleView !== "assistant" && <div className="ai-module-nav-bar">
      <div className="subnav ai-module-tabs ai-module-grouped-tabs" role="tablist" aria-label="AI 工作区">
        <button
          type="button"
          className="ai-back-to-chat-btn"
          aria-label="返回 AI 对话"
          onClick={() => onModuleViewChange("assistant")}
        >← AI 对话</button>
        {visibleZones.map((zone) => (
          <div key={zone.id} className="ai-tab-zone" role="group" aria-label={zone.label}>
            <span className="ai-tab-zone-label" aria-hidden="true">{zone.label}</span>
            {zone.items.map((view) => (
              <button
                key={view}
                id={`ai-tab-${view}`}
                type="button"
                role="tab"
                className={moduleView === view ? "active" : ""}
                aria-selected={moduleView === view}
                aria-controls={`ai-panel-${view}`}
                tabIndex={moduleView === view ? 0 : -1}
                onClick={() => onModuleViewChange(view)}
                onKeyDown={(event) => changeWithKeyboard(event, view)}
              >
                {aiViewLabels[view]}
                {view === "agents" && pendingDraftCount > 0 && (
                  <span className="ai-tab-count-badge" title={`${pendingDraftCount} 项待确认执行卡`}>{pendingDraftCount}</span>
                )}
              </button>
            ))}
          </div>
        ))}
      </div>

      <div className="ai-feature-finder">
        <label className="ai-feature-finder-input">
          <span aria-hidden="true">⌕</span>
          <input
            type="search"
            value={finderQuery}
            placeholder="找功能：口径 / 知识库 / 费用 / 联网 / 确认卡…"
            aria-label="快速查找 AI 助理功能"
            onFocus={() => setFinderOpen(true)}
            onBlur={() => window.setTimeout(() => setFinderOpen(false), 180)}
            onChange={(event) => { setFinderQuery(event.target.value); setFinderOpen(true); }}
            onKeyDown={(event) => {
              if (event.key === "Escape") { setFinderOpen(false); setFinderQuery(""); }
              if (event.key === "Enter" && visibleQuickFeatures[0]) {
                event.preventDefault();
                jumpToFeature(visibleQuickFeatures[0]);
              }
            }}
          />
        </label>
        {finderOpen && (
          <div className="panel ai-feature-finder-menu" role="listbox" aria-label="AI 功能直达列表">
            <div className="ai-feature-finder-head">
              <span>{finderQuery.trim() ? `匹配到 ${visibleQuickFeatures.length} 项功能（回车直达首项）` : "常用功能一键直达"}</span>
            </div>
            {visibleQuickFeatures.length === 0 ? (
              <p className="ai-feature-finder-empty">未找到匹配功能，可尝试搜“模型”“口径”“知识库”“定时”“Skill”</p>
            ) : (
              visibleQuickFeatures.map((entry) => (
                <button
                  key={entry.id}
                  type="button"
                  className="ai-feature-finder-option"
                  onMouseDown={(event) => { event.preventDefault(); jumpToFeature(entry); }}
                >
                  <strong>{entry.title}</strong>
                  <span>{entry.zone} →</span>
                </button>
              ))
            )}
          </div>
        )}
      </div>
    </div>}

    {moduleView === "assistant" && !externalChat && <div id="ai-panel-assistant" role="region" aria-label="AI 对话" tabIndex={0}>
      <Suspense fallback={<AiViewLoading label={aiViewLabels.assistant} />}>
        {false && <AiAssistantView currentUser={currentUser} workspace="chat" />}
        <AiConversationWorkspace currentUser={currentUser} initialContextPrompt={initialContextPrompt} initialPageContext={initialPageContext} workspace="chat" />
      </Suspense>
    </div>}

    {moduleView === "agents" && <div id="ai-panel-agents" role="tabpanel" aria-labelledby="ai-tab-agents" tabIndex={0}>
      <div className="ai-subview-bar">
        <div className="ai-subview-pills" role="tablist" aria-label="项目与任务分区">
          <button type="button" role="tab" aria-selected={effectiveAgentsTab === "projects"} className={effectiveAgentsTab === "projects" ? "active" : ""} onClick={() => { setAgentsTab("projects"); setRequestedSubTab({ view: "agents", tab: "projects", nonce: Date.now() }); }}>
            专题项目空间
          </button>
          <button type="button" role="tab" aria-selected={effectiveAgentsTab === "drafts"} className={effectiveAgentsTab === "drafts" ? "active" : ""} onClick={() => { setAgentsTab("drafts"); setRequestedSubTab({ view: "agents", tab: "drafts", nonce: Date.now() }); }}>
            待确认执行卡{pendingDraftCount > 0 ? ` (${pendingDraftCount})` : ""}
          </button>
          <button type="button" role="tab" aria-selected={effectiveAgentsTab === "workflows"} className={effectiveAgentsTab === "workflows" ? "active" : ""} onClick={() => { setAgentsTab("workflows"); setRequestedSubTab({ view: "agents", tab: "workflows", nonce: Date.now() }); }}>
            后台 Agent 与工作流
          </button>
        </div>
        {pendingDraftCount > 0 && effectiveAgentsTab !== "drafts" && (
          <button type="button" className="ai-pending-alert-chip" onClick={() => { setAgentsTab("drafts"); setRequestedSubTab({ view: "agents", tab: "drafts", nonce: Date.now() }); }}>
            有 {pendingDraftCount} 项待人工确认的业务动作草稿 → 立即处理
          </button>
        )}
      </div>
      <Suspense fallback={<AiViewLoading label={aiViewLabels.agents} />}>
        <div hidden={effectiveAgentsTab === "workflows"}>
          <AiProjectsPanel
            section={effectiveAgentsTab === "drafts" ? "drafts" : "projects"}
            onPendingDraftCountChange={setPendingDraftCount}
          />
        </div>
        <div hidden={effectiveAgentsTab !== "workflows"}>
          <AiAgentWorkflowView
            currentUser={currentUser}
            initialContextPrompt={initialContextPrompt}
            initialPageContext={initialPageContext}
          />
        </div>
      </Suspense>
    </div>}

    {moduleView === "space" && <div id="ai-panel-space" role="tabpanel" aria-labelledby="ai-tab-space" tabIndex={0}>
      <Suspense fallback={<AiViewLoading label={aiViewLabels.space} />}>
        <AiSpaceView onOpenManagement={() => {
          setManagementTab("image");
          onModuleViewChange("management");
        }} />
      </Suspense>
    </div>}

    {(["pipelines", "reports", "skills"] as string[]).includes(moduleView) && (canManage ? <div id={"ai-panel-" + moduleView} role="tabpanel" aria-labelledby={"ai-tab-" + moduleView}>
      <Suspense fallback={<AiViewLoading label={aiViewLabels[moduleView]} />}>
        <AiReportWorkbenchView
          key={moduleView}
          kind={moduleView === "reports" ? "templates" : moduleView === "skills" ? "skills" : "pipelines"}
          requestedSubTab={requestedSubTab?.view === moduleView ? requestedSubTab : null}
        />
      </Suspense>
    </div> : <section className="panel" role="alert">报告与方法管理仅允许无数据范围限制的管理员访问。</section>)}

    {moduleView === "scheduled" && canManage && <div id="ai-panel-scheduled" role="tabpanel" aria-labelledby="ai-tab-scheduled" tabIndex={0}>
      <div className="ai-subview-bar">
        <div className="ai-subview-pills" role="tablist" aria-label="定时与自动任务分区">
          <button type="button" role="tab" aria-selected={scheduledTab === "dingtalk"} className={scheduledTab === "dingtalk" ? "active" : ""} onClick={() => setScheduledTab("dingtalk")}>
            钉钉定时推送（问数 / 截图 / 报告）
          </button>
          <button type="button" role="tab" aria-selected={scheduledTab === "auto_analysis"} className={scheduledTab === "auto_analysis" ? "active" : ""} onClick={() => setScheduledTab("auto_analysis")}>
            业务后台自动分析开关
          </button>
        </div>
      </div>
      <Suspense fallback={<AiViewLoading label={aiViewLabels.scheduled} />}>
        <div hidden={scheduledTab !== "dingtalk"}>
          <AiDingTalkSchedulesView />
        </div>
        <div hidden={scheduledTab !== "auto_analysis"} style={{ display: scheduledTab === "auto_analysis" ? "grid" : undefined, gap: 16 }}>
          <AiCustomerServiceAutoAnalysisSettingsView />
          <details className="panel ai-admin-card">
            <summary style={{ cursor: "pointer", fontWeight: 600 }}>每日任务草稿箱（仅本机演示草稿，未接入自动调度）</summary>
            <div style={{ marginTop: 12 }}>
              <AiDailyTaskDrafts key={currentUser.email} owner={currentUser.email} />
            </div>
          </details>
        </div>
      </Suspense>
    </div>}

    {moduleView === "memory" && <div id="ai-panel-memory" role="tabpanel" aria-labelledby="ai-tab-memory" tabIndex={0}>
      <Suspense fallback={<AiViewLoading label={aiViewLabels.memory} />}>
        <AiMemoryView currentUser={currentUser} />
      </Suspense>
    </div>}

    {moduleView === "configuration" && (canManage ? <div id="ai-panel-configuration" role="tabpanel" aria-labelledby="ai-tab-configuration">
      <Suspense fallback={<AiViewLoading label="口径与知识" />}>
        <AiPromptSettingsView
          requestedTab={requestedSubTab?.view === "configuration" ? requestedSubTab : null}
          knowledgeSlot={<AiKnowledgeBaseView />}
        />
      </Suspense>
    </div> : <section className="panel" role="alert">口径与知识仅允许无数据范围限制的管理员访问。</section>)}

    {moduleView === "management" && canManage && <div id="ai-panel-management" role="tabpanel" aria-labelledby="ai-tab-management" tabIndex={0}>
      <div className="ai-subview-bar">
        <div className="ai-subview-pills" role="tablist" aria-label="AI 管理底座分区">
          <button type="button" role="tab" aria-selected={managementTab === "models"} className={managementTab === "models" ? "active" : ""} onClick={() => setManagementTab("models")}>
            对话模型与费用
          </button>
          <button type="button" role="tab" aria-selected={managementTab === "image"} className={managementTab === "image" ? "active" : ""} onClick={() => setManagementTab("image")}>
            生图模型与模板
          </button>
          <button type="button" role="tab" aria-selected={managementTab === "channels"} className={managementTab === "channels" ? "active" : ""} onClick={() => setManagementTab("channels")}>
            渠道与联网搜索
          </button>
          <button type="button" role="tab" aria-selected={managementTab === "tools"} className={managementTab === "tools" ? "active" : ""} onClick={() => setManagementTab("tools")}>
            中央工具目录
          </button>
        </div>
      </div>
      <Suspense fallback={<AiViewLoading label={aiViewLabels.management} />}>
        {(managementTab === "models" || managementTab === "channels") && (
          <AiAssistantView currentUser={currentUser} workspace="management" managementSection={managementTab} />
        )}
        {managementTab === "channels" && <div style={{ marginTop: 16 }}><AiNetworkToolsSettingsView /></div>}
        {(managementTab === "image" || managementTab === "tools") && (
          <AiSpaceManagementView currentUser={currentUser} section={managementTab} />
        )}
      </Suspense>
    </div>}

    {moduleView === "scheduled" && !canManage && <section className="panel ai-permission-card" role="alert">
      <h2>定时任务不可用</h2><p>仅无数据范围限制的管理员可见并维护 AI 定时与自动任务。</p>
    </section>}
    {moduleView === "management" && !canManage && <section className="panel ai-permission-card" role="alert">
      <h2>AI 管理不可用</h2><p>仅无数据范围限制的管理员可见并维护 AI 管理工作区。</p>
    </section>}
  </>;
}
