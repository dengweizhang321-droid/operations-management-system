"use client";

import { memo, useEffect, useMemo, useRef, useState, type ComponentType } from "react";
import { piLiveText } from "@/lib/ai/pi-live-text";
import { useProgressiveStreamText } from "@/lib/ai/stream-reveal";
import { CodexCheckpoints, providerFailure } from "./ai-codex-checkpoints";
import { Icon } from "./ai-composer-controls";
import AiMarkdown, { type CodexLinks } from "./ai-markdown";
import { TurnFiles, localFile, type CodexFileActions } from "./ai-codex-files";
import { canReadPiFile } from "./ai-codex-download";
import type { AnalysisOptions } from "./ai-codex-analysis";
import { renderAnalysisFencesToReadableMarkdown } from "@/lib/ai/codex-analysis";
import type { PiSession, PiEvent, PiOperation, PiFile } from "./ai-pi-agent-view";
import { BROWSER_TOOL_LABELS } from "./ai-browser-control";

const CODEX_LIVE_ANALYSIS: AnalysisOptions = { waiting: true };

type Entry = ComponentType<{ item: PiEvent; isCodex: boolean }>;
type Props = {
  session?: PiSession;
  files?: PiFile[];
  actions?: CodexFileActions;
  events: PiEvent[]; operations: PiOperation[]; caughtUp: boolean;
  Entry: Entry;
  followUp?: AnalysisOptions["followUp"];
  onContinue?: (draft: string) => void;
  stateLabel: (value: string) => string; failure: (code?: string) => string | undefined;
};
type Turn = { id: string; operation?: PiOperation; events: PiEvent[]; capacityRetried?: boolean };

const text = (e: PiEvent) => typeof e.data.text === "string" ? e.data.text : "";
const terminal = new Set(["failed", "cancelled", "canceled", "aborted", "unknown", "frozen"]);
const skip = new Set(["provider_text_delta", "provider_text_end", "text_delta", "session_created", "user_message", "authorization_changed"]);
const recordTitles: Record<string, string> = {
  status: "状态", error: "执行异常", usage: "用量", file_ready: "文件就绪",
  agent_settled: "执行结束", workspace_ui: "工作区", skills_loaded: "技能已加载",
  auto_action_executed: "全程授权自动落库", authorization_changed: "授权模式切换",
};
const titles: Record<string, string> = {
  request_codex_erp_dataset: "申请 ERP 销售核对", request_codex_dataset: "申请授权数据集", check_codex_dataset: "核对数据集状态",
  get_pi_netshop_performance_page: "分页读取网店商品与推广表现",
  web_search: "搜索公开资料", web_fetch: "读取网页", image_generate: "生成图片",
  execute_inventory_plan_action: "执行备货计划与库存监控操作",
  execute_workflow_operation_action: "执行运营事务与工作计划操作",
  execute_auxiliary_config_action: "执行系统辅助配置操作",
  prepare_dingtalk_action_draft: "执行钉钉与系统受控动作",
  run_pandas_analysis: "计算数据", get_data_freshness: "核对数据截止日", get_sales_summary: "查询销售汇总", get_inventory_health: "查询库存健康",
  get_sales_category_analysis: "查看品类分析", query_system_dataset: "读取业务数据", describe_system_datasets: "核对可用字段",
  get_system_dataset_records: "读取逐行记录", get_sales_analysis_records: "读取销售明细", get_sales_shop_detail: "查询店铺销售",
  get_product_performance: "查询商品经营表现", get_netshop_performance: "查询网店表现", get_netshop_promotion_insights: "查询推广表现",
  get_netshop_erp_comparison: "核对网店与 ERP", get_inventory_page_data: "查询库存明细", get_bi_cockpit: "查询经营驾驶舱",
  search_system_knowledge: "检索系统知识", search_personal_memory: "查询个人记忆", request_codex_domain_dataset: "申请跨业务数据集",
  ...BROWSER_TOOL_LABELS,
};
const protectedTools = new Set(["request_codex_erp_dataset", "request_codex_dataset", "check_codex_dataset", "get_pi_netshop_performance_page"]);
function label(event: PiEvent) {
  const data = event.data;
  if (event.type === "assistant_message") return data.phase === "commentary" ? "进度" : data.phase === "partial_answer" ? "答复片段" : data.phase === "final_answer" ? "最终答复" : "回复";
  if (event.type === "reasoning_summary") return "公开思考摘要";
  if (event.type === "notice") return "提示";
  if (event.type === "usage") return "用量";
  if (event.type === "error") return "执行异常";
  if (event.type === "subagent") return "子任务";
  if (data.name === "system_tool") return `来源 #${event.eventSeq} · ${actionName(event)}`;
  return actionName(event);
}
function actionName(event: PiEvent) {
  const data = event.data;
  if (event.type === "subagent") return "子任务";
  if (data.name === "system_tool") return Object.hasOwn(titles, String(data.tool)) ? titles[String(data.tool)] : "查询系统数据";
  if (data.name === "file_change") return "修改文件";
  if (data.name === "exec_command") {
    const command = String(data.command ?? "");
    if (/^(ls|find|rg|grep|cat|head|tail|sed|wc)\b/.test(command)) return "检查文件";
    if (/^(python3?|node)\b/.test(command)) return "运行分析脚本";
    return "执行命令";
  }
  return "工具调用";
}
function elapsed(start?: string, finish?: string) {
  const duration = Date.parse(finish ?? "") - Date.parse(start ?? "");
  if (!Number.isFinite(duration) || duration < 0) return "";
  const secs = Math.floor(duration / 1000);
  return " · " + (secs >= 60 ? Math.floor(secs / 60) + " 分 " : "") + (secs ? secs % 60 + " 秒" : "< 1 秒");
}

// Some older events (for example session notices) have no operation.
// Keep them in sequence without attaching them to an unrelated prompt.
// Transparent capacity-reclaim retries (pi_session_limit -> capacityRequeuedOperationId)
// are folded into the requeued turn so the user never sees a spurious failure banner.
export function collectCodexTurns(events: PiEvent[], operations: PiOperation[]): Turn[] {
  const turns = new Map<string, Turn>();
  const ops = new Map(operations.map(op => [op.id, op]));
  for (const event of events) {
    if (event.type === "session_created" || event.type === "authorization_changed") continue;
    const id = event.operationId || `event-${event.eventSeq}`;
    if (!turns.has(id)) turns.set(id, {id, operation: ops.get(id), events: []});
    turns.get(id)!.events.push(event);
  }
  const hidden = new Set<string>();
  for (const turn of turns.values()) {
    const requeueEvent = turn.events.find(e => e.type === "error" && typeof e.data.capacityRequeuedOperationId === "string");
    const targetId = typeof requeueEvent?.data.capacityRequeuedOperationId === "string" ? requeueEvent.data.capacityRequeuedOperationId : "";
    if (!targetId || targetId === turn.id) continue;
    const target = turns.get(targetId);
    if (!target) continue;
    const hasWork = turn.events.some(e => ["assistant_message", "tool_start", "tool_end", "subagent"].includes(e.type));
    if (hasWork) continue;
    const carriedUser = turn.events.filter(e => e.type === "user_message");
    if (carriedUser.length && !target.events.some(e => e.type === "user_message")) {
      target.events = [...carriedUser, ...target.events];
    }
    target.capacityRetried = true;
    hidden.add(turn.id);
  }
  return Array.from(turns.values()).filter(turn => !hidden.has(turn.id));
}

const agentSettled = new Set(["completed", "failed", "canceled", "cancelled", "aborted"]);
function mergeAgent(previous: PiEvent, incoming: PiEvent): PiEvent {
  // Older runners can emit a delayed started event or omit prompt/count
  // from the final event. Keep a terminal state and only public metadata.
  const settled = agentSettled.has(String(previous.data.status)) && !agentSettled.has(String(incoming.data.status));
  const latest = settled ? previous : incoming;
  return {...latest, data: {
    tool: latest.data.tool, status: latest.data.status, toolCallId: latest.data.toolCallId,
    prompt: previous.data.prompt || incoming.data.prompt,
    receiverCount: latest.data.receiverCount || previous.data.receiverCount || incoming.data.receiverCount,
  }};
}

function recovery(status: string, code: string) {
  if (status === "unknown" || code === "ai_cancellation_check_unavailable") return "请保留原任务，先核实执行结果，不要重复提交。";
  if (status === "frozen") return "请核对原任务状态与权限，再新建对话。";
  if (["canceled","cancelled","aborted"].includes(status)) return "已保留本轮可见内容。继续前请检查已完成的步骤，避免重复执行。";
  if (code === "provider_output_limit") return "可在下一条消息中指定从哪个章节继续。";
  if (code === "ai_context_budget_exceeded") return "请新建对话，只附上必要的摘要和文件。";
  if (["workspace_capacity","codex_artifacts_unavailable","payload_too_large","pi_session_limit","pi_session_creating"].includes(code)) return "";
  return "请先核对执行记录，再说明需要继续的步骤。";
}

function timeline(events: PiEvent[]) {
  const entries: { event: PiEvent; end?: PiEvent }[] = [];
  // IDs are local to a turn. A command or tool name is never a correlation ID.
  const calls = new Map<string, number>();
  for (const event of events) {
    if (skip.has(event.type) || (event.type === "assistant_message" && !text(event))) continue;
    const checklist = publicChecklist(event);
    if (checklist) {
      if (checklist.intro) entries.push({event: {...event, data: {...event.data, text: checklist.intro}}});
      entries.push({event: {...event, type: "task_plan", data: {steps: checklist.steps}}});
      continue;
    }
    const id = event.data.toolCallId;
    if (typeof id === "string" && /^[A-Za-z0-9._:-]{1,160}$/.test(id)) {
      const agent = event.type === "subagent";
      const tool = agent && event.data.tool === "wait_agent" ? "wait" : event.data.tool;
      const key = JSON.stringify([id, agent ? "subagent" : "tool", event.data.name, tool]);
      const previous = calls.get(key);
      if (agent && previous !== undefined) {
        const prior = entries[previous]!;
        prior.end = mergeAgent(prior.end ?? prior.event, event);
        continue;
      }
      if (event.type === "tool_start" || agent) calls.set(key, entries.length);
      if (event.type === "tool_end" && previous !== undefined) {
        entries[previous]!.end = event;
        calls.delete(key);
        continue;
      }
    }
    entries.push({event});
  }
  return entries;
}

function stepState(item: PiEvent) {
  const status = item.data.status;
  if (item.data.error || status === "failed" || (typeof item.data.exitCode === "number" && item.data.exitCode !== 0)) return "异常";
  if (["canceled", "cancelled", "aborted"].includes(String(status))) return "已停止";
  if (item.type === "tool_end" || status === "completed") return "已结束";
  return "待确认";
}

type PlanStep = {step: string; status: "completed" | "in_progress" | "pending"};
const processTypes = new Set(["task_plan","tool_start","tool_end","subagent","reasoning_summary"]);

// Exec builds without a native planner publish complete public commentary
// snapshots. Never infer a plan from user text, tool output or final Markdown.
function publicChecklist(event: PiEvent) {
  if (event.type !== "assistant_message" || event.data.phase !== "commentary") return;
  const raw = text(event).trim();
  if (raw.length > 9000 || !raw.includes("任务计划") || /^(?:\s*`{3}|\s*~{3})/m.test(raw)) return;
  const lines = raw.split(/\r?\n/);
  const index = lines.findIndex(line => /^(?:#{1,4}\s+)?(?:任务计划[：:]?|\*\*任务计划[：:]?\*\*[：:]?)$/.test(line.trim()));
  if (index < 0) return;
  const intro = lines.slice(0,index).join("\n").trim();
  const list = lines.slice(index+1).filter(line => line.trim());
  if (!list.length || list.length > 32) return;
  const steps: PlanStep[] = [];
  for (const line of list) {
    const match = /^[-*] \[([ xX>])\]\s+(.{1,240})$/.exec(line.trim());
    if (!match || /[\u0000-\u001f\u007f-\u009f\u202a-\u202e\u2066-\u2069]/.test(match[2])) return;
    steps.push({step: match[2], status: match[1] === ">" ? "in_progress" : match[1] === " " ? "pending" : "completed"});
  }
  if (steps.filter(s => s.status === "in_progress").length <= 1) return {intro, steps};
}

function readPlan(event?: PiEvent): PlanStep[] {
  const steps = event?.data.steps;
  return Array.isArray(steps) && steps.length <= 32 && steps.every(s => s && typeof s.step === "string"
    && s.step.trim() && s.step.length <= 240 && ["completed","in_progress","pending"].includes(s.status)) ? steps : [];
}

type ChainNode = {label: string; state: string; note?: string};
const chainIcons: Record<string, string> = {"已完成": "✓", "进行中": "◉", "异常": "!"};

// What this turn actually did, in order of first use. Repeated calls to one tool
// share a node; unsuccessful attempts stay counted even when a later one worked.
function workChain(entries: ReturnType<typeof timeline>, pending: boolean): ChainNode[] {
  const groups = new Map<string, string[]>();
  for (const {event, end} of entries) {
    if (!["tool_start", "tool_end", "subagent"].includes(event.type)) continue;
    const item = end ?? event;
    const running = pending && (event.type === "subagent" ? item.data.status === "in_progress" : !end && event.type === "tool_start" && !!event.data.toolCallId);
    const name = actionName(event);
    groups.set(name, [...groups.get(name) ?? [], running ? "进行中" : stepState(item)]);
  }
  return Array.from(groups, ([label, states]) => {
    const count = (state: string) => states.filter(value => value === state).length;
    const state = count("进行中") ? "进行中" : count("已结束") ? "已完成" : count("待确认") ? "待确认" : count("异常") ? "异常" : "已停止";
    const notes = [states.length > 1 && `共 ${states.length} 次`,
      state !== "异常" && count("异常") && `${count("异常")} 次未成功`,
      state !== "待确认" && count("待确认") && `${count("待确认")} 次待确认`,
      state !== "已停止" && count("已停止") && `${count("已停止")} 次已停止`].filter(Boolean);
    return {label, state, note: notes.join("，")};
  });
}

function Progress({entries, notices = [], result, Entry, links, pending, stopped, settled, duration, plan, complete, failed}: {
  entries: ReturnType<typeof timeline>; notices?: ReturnType<typeof timeline>; result: ChainNode[]; Entry: Entry; links: CodexLinks; pending: boolean; stopped: boolean; settled: boolean;
  duration: string; plan: PlanStep[]; complete: number; failed: number;
}) {
  const [manual, setManual] = useState<{phase: string; open: boolean}>();
  // A later turn loading its history must not reset the user's selection.
  const hasSummary = entries.some(({event,end}) => (end ?? event).data.categorySnapshot);
  const phase = pending ? "live" : stopped && !hasSummary ? "stopped" : "done";
  const open = manual?.phase === phase && manual.open;
  const current = plan.findIndex(s => s.status === "in_progress");
  const done = plan.filter(s => s.status === "completed").length;
  const actions = entries.filter(({event}) => event.type !== "task_plan");
  const state = stopped ? "执行中断" : settled ? "已执行" : pending ? "执行中" : "同步中";
  const title = !plan.length ? state + (complete ? ` ${complete} 项操作` : "")
    : settled && done === plan.length ? "已完成 " + done + " 个步骤"
    : pending && current >= 0 ? "执行中 · " + (current+1) + " / " + plan.length
    : state + " · 已完成 " + done + " / " + plan.length + (settled ? " · 其余待确认" : "");
  // The public plan is the work itself when there is one; otherwise use the recorded operations.
  const work: ChainNode[] = plan.length ? plan.map(({step,status}) => ({label: step,
    state: status === "completed" ? "已完成" : status === "in_progress" && pending ? "进行中" :
      stopped ? "未完成" : settled ? "待确认" : "待执行"})) : workChain(actions, pending);
  const chainEl = work.length ? <ol className="cx-chain" data-plan={plan.length ? "" : undefined} aria-label={plan.length ? "任务计划" : "工作完成链路"}>
    {[...work, ...result].map(({label,state,note}, i) => <li key={i} data-state={state} aria-current={state === "进行中" ? "step" : undefined}>
      <span role="img" aria-label={state} title={state}>{chainIcons[state] ?? "○"}</span>
      <div>{label}{note && <small>（{note}）</small>}</div>
    </li>)}
  </ol> : null;
  const hasExpandable = actions.length > 0 || (!pending && work.length > 0) || notices.length > 0;
  const dotTone = pending ? "is-running" : (failed > 0 || stopped) ? "is-warn" : "is-ok";
  return <section className={`cx-progress${open ? " is-open" : ""}${pending ? " is-live" : ""}`} aria-label="本轮执行过程">
    {hasExpandable ? (
      <button type="button" className="cx-progress-pill" aria-expanded={open} onClick={() => setManual({phase, open: !open})}>
        <i className={`cx-progress-dot ${dotTone}`} aria-hidden="true" />
        <span className="cx-progress-title" aria-live="polite">{title}{failed > 0 && " · 异常 " + failed + " 项"}{duration}</span>
        {!!actions.length && <span className="cx-progress-meta">思考与执行明细 · {actions.length} 条</span>}
        <span className="cx-progress-chev" aria-hidden="true">{open ? "▾" : "▸"}</span>
      </button>
    ) : (
      <div className="cx-progress-pill is-static">
        <i className={`cx-progress-dot ${dotTone}`} aria-hidden="true" />
        <span className="cx-progress-title" aria-live="polite">{title}{failed > 0 && " · 异常 " + failed + " 项"}{duration}</span>
      </div>
    )}
    {pending && chainEl}
    <div hidden={!open}>
      {!pending && chainEl}
      {actions.map(({event,end}) => {
          if (event.type === "assistant_message") return <div className="cx-comment" key={event.eventSeq}>
            <AiMarkdown codex={links} content={text(event)}/>
          </div>;
          if (event.type === "reasoning_summary") return <div className="cx-summary" key={event.eventSeq}>
            <strong>公开思考摘要</strong><Entry item={event} isCodex/>
          </div>;
          const key = event.eventSeq;
          const item = end ? (event.type === "subagent" ? end : {...end, data: {...event.data, ...end.data}}) : event;
          const failed = stepState(item) === "异常";
          const active = !end && event.type === "tool_start" && pending && !!event.data.toolCallId;
          const note = event.type === "subagent" ? " · " + (pending && item.data.status === "in_progress" ? "进行中" : stepState(item))
            : item.type === "tool_end" ? " · " + stepState(item)
            : active ? " · 进行中" : event.type === "tool_start" ? (pending ? " · 开始" : " · 待确认") : "";
          return <details key={key} className="cx-step"><summary>{label(event)}{note}{end && elapsed(event.createdAt, end.createdAt)}</summary>
            {event.data.name === "system_tool" && protectedTools.has(String(event.data.tool))
              ? <span>{failed ? "本次读取异常，不能据此确认结果。" : "仅展示本次读取的公开来源与状态。"}</span>
              : <Entry item={item} isCodex/>}
          </details>;
      })}
      {!!notices.length && <details className="cx-step"><summary>系统事件记录 · {notices.length} 条</summary>
        {notices.map(({event}) => <div key={event.eventSeq} className="cx-notice-row">#{event.eventSeq} {recordTitles[event.type] || event.type} · <Entry item={event} isCodex/></div>)}
      </details>}
    </div>
  </section>;
}

type AnswerProps = { analysis?: AnalysisOptions; value: string; links: CodexLinks; identity: string };
const Answer = memo(function Answer({ value, links, analysis }: AnswerProps) {
  const root = useRef<HTMLDivElement>(null);
  const [headings, setHeadings] = useState<string[]>([]);
  const [folded, setFolded] = useState<Set<number>>(() => new Set());
  const headingSelector = ".ai-workbench-markdown > :is(h1,h2,h3,h4)";
  useEffect(() => {
    const node = root.current;
    if (!node || value.length < 500) { setHeadings([]); return; }
    // The headings render alongside this component. Observing all descendants
    // here would also observe code/table controls being remounted by Markdown.
    setHeadings(Array.from(node.querySelectorAll(headingSelector)).map(h => h.textContent ?? "").slice(0, 100));
  }, [value]);
  useEffect(() => {
    const node = root.current;
    if (!node || !headings.length) return;
    // Keep the Markdown document intact, including code blocks and reference links.
    // One outline item controls the blocks up to the next listed heading.
    let hide = false;
    let index = 0;
    for (const child of node.querySelectorAll<HTMLElement>(":scope > .ai-workbench-markdown > *")) {
      if (child.matches("h1,h2,h3,h4")) {
        hide = !!headings.length && folded.has(index++);
      } else {
        child.toggleAttribute("data-cx-folded", hide);
      }
    }
  }, [folded, headings]);
  return <div className="cx-answer">
    {headings.length >= 3 && <details className="cx-outline"><summary>答复目录 · {headings.length}</summary>
      {headings.map((h,i) => <div key={i} className="cx-section-control">
        <button type="button" className="ai-workbench-text" onClick={() => root.current?.querySelectorAll(headingSelector)[i]?.scrollIntoView({block:"start"})}>{h}</button>
        <button type="button" className="ai-workbench-text" aria-expanded={!folded.has(i)}
          aria-label={`${folded.has(i) ? "展开" : "折叠"}章节 ${h}`}
          onClick={() => setFolded(old => {
            const next = new Set(old);
            if (!next.delete(i)) next.add(i);
            return next;
          })}>{folded.has(i) ? "展开" : "折叠"}</button>
      </div>)}
    </details>}
    <div ref={root}><AiMarkdown content={value} codex={links} analysis={analysis} expandTables /></div>
  </div>;
}, (a, b) => a.value === b.value && a.identity === b.identity && a.analysis?.followUp === b.analysis?.followUp
  && a.analysis?.waiting === b.analysis?.waiting && Boolean(a.analysis?.access) === Boolean(b.analysis?.access));

function TurnView({ session, turn, files = [], actions, caughtUp, Entry, stateLabel, failure, followUp, onContinue }: { turn: Turn } & Omit<Props, "events"|"operations">) {
  const {events, operation} = turn;
  const entries = useMemo(() => timeline(events), [events]);
  const status = operation?.status ?? String(events.filter(e => e.type === "status").at(-1)?.data.status ?? "");
  const pending = ["running","queued","canceling","aborting"].includes(status);
  const stopped = terminal.has(status);
  const succeeded = ["succeeded", "completed"].includes(status);
  const settled = caughtUp && succeeded;
  const duration = settled || stopped ? elapsed(operation?.createdAt ?? events[0]?.createdAt,
    operation?.updatedAt ?? events.at(-1)?.createdAt) : "";
  const live = useMemo(() => piLiveText(events, turn.id, {clearOnUnboundAnswer:true}), [events, turn.id]);
  const preview = pending && /^任务计划[：:]?\s*\n- \[/.test(live) ? "" : live;
  const smoothPreview = useProgressiveStreamText(preview, pending);
  const user = events.filter(e => e.type === "user_message");
  const replies = entries.filter(({event}) => event.type === "assistant_message");
  const final = settled ? replies.filter(({event}) => event.data.phase === "final_answer").at(-1)?.event : undefined;
  const answers = replies.filter(({event}) => event.data.phase !== "commentary");
  // A labelled progress note must not disable the legacy unlabelled reply.
  // Conflicting or unknown phases remain visible without conclusion controls.
  const oldReply = settled && answers.every(({event}) => event.data.phase == null) ? answers.at(-1)?.event : undefined;
  const target = final ?? oldReply;
  // Preserve the opening statement. Only fold labelled updates after work
  // begins, and never hide the only remaining text of an interrupted reply.
  const firstAction = entries.find(({event}) => processTypes.has(event.type))?.event;
  const firstWork = entries.find(({event}) => processTypes.has(event.type) && event.type !== "reasoning_summary")?.event;
  const progressNote = (event: PiEvent) => (pending || !!target) && firstWork && event.eventSeq > firstWork.eventSeq
    && (!target || event.eventSeq < target.eventSeq) && event.type === "assistant_message" && event.data.phase === "commentary";
  const process = entries.filter(({event}) => processTypes.has(event.type) || progressNote(event));
  const plan = readPlan(process.filter(({event}) => event.type === "task_plan").at(-1)?.event);
  const copyText = target ? text(target) : [...answers.map(e => text(e.event)), preview].filter(Boolean).join("\n\n");
  const article = useRef<HTMLElement>(null);
  const [copied, setCopied] = useState<{ key: number; message: string } | null>(null);
  useEffect(() => {
    if (!copied) return;
    const id = setTimeout(() => setCopied(null), 2000);
    return () => clearTimeout(id);
  }, [copied]);
  const steps = entries.filter(({event}) => ["tool_start", "tool_end", "subagent"].includes(event.type));
  const inputs = new Set(user.flatMap(e => Array.isArray(e.data.fileIds) ? e.data.fileIds : []));
  const attached = files.filter(file => inputs.has(file.id));
  const outputs = files.filter(file => file.operationId === turn.id && file.direction !== "input" && !inputs.has(file.id));
  // Reuse the Markdown tree on every streaming frame. The preview setter
  // is stable for this view. Replace links when the authorized files change.
  const linkFiles = [...outputs, ...attached];
  const linkIdentity = JSON.stringify([actions ? linkFiles : [], target?.eventSeq, session?.id, session?.epoch, session?.generation, session?.status, Boolean(session?.retired)]);
  const links: CodexLinks = {
    open(url) {
      const match = localFile(url, linkFiles);
      if (actions && match) return () => actions.preview(match);
    },
  };
  const states = steps.map(({event, end}) => stepState(end ?? event));
  const complete = states.filter(value => value === "已结束").length;
  const failedSteps = states.filter(value => value === "异常").length;
  const stoppedSteps = states.filter(value => value === "已停止").length;
  const unconfirmed = states.filter(value => value === "待确认").length;
  const ready = outputs.filter(canReadPiFile).length;
  const delivery = operation?.deliveryStatus ?? (outputs.some(f => f.validationStatus === "failed")
    ? "file_failed" : ready < outputs.length ? "file_pending" : undefined);
  const outcome = delivery === "file_failed" ? "文件校验失败，交付未完成" :
    delivery === "file_pending" ? "正在校验文件" : "已完成";
  const latestError = entries.filter(({event}) => event.type === "error" || (event.type === "status" && event.data.code && event.data.status === status)).at(-1)?.event;
  // The last links of the work chain: files and the reply itself.
  const result: ChainNode[] = [];
  if (outputs.length) result.push({label: "生成文件", note: `${ready}/${outputs.length} 个可下载`,
    state: delivery === "file_failed" ? "异常" : ready === outputs.length ? "已完成" : pending ? "进行中" : "待确认"});
  // A public plan already ends with its own concluding step.
  if (!plan.length) result.push({label: "给出答复", state: target ? "已完成" : pending ? (preview ? "进行中" : "待执行") : stopped ? "未完成" : "待确认"});
  const error = operation?.errorCode || String(latestError?.data.code ?? latestError?.data.errorCode ?? "");
  const explanation = providerFailure(error, latestError?.data.responseDiagnostics) ?? (error === "ai_cancellation_check_unavailable" ? "" : failure(error) || (error && /^[a-z][a-z0-9_]{0,80}$/.test(error) ? error : ""));
  const notices = entries.filter(({event}) =>
    !processTypes.has(event.type) && !["assistant_message","notice","artifact_status","file_ready","auto_action_executed"].includes(event.type));
  const autoReceipts = entries.filter(({event}) => event.type === "auto_action_executed").map(({event}) => event);
  if (!user.length && !entries.length && !preview) return null;
  if (!events[0]?.operationId && !user.length && !replies.length && !preview) {
    return <div className="cx-comment"><Entry item={events[0]!} isCodex /></div>;
  }
  async function copyReply(key: number, value: string) {
    try {
      await navigator.clipboard.writeText(renderAnalysisFencesToReadableMarkdown(value));
      setCopied({key, message: "已复制"});
    } catch {
      setCopied({key, message: "复制失败"});
    }
  }
  return <div className="cx-turn" data-cx-turn={turn.id}>
    {user.map(event => <article key={event.eventSeq} className="ai-workbench-message ai-workbench-user">
      <div className="ai-workbench-message-content"><p>{text(event)}</p></div>
    </article>)}
    <TurnFiles actions={actions} files={attached} title="本轮引用"/>
    <article ref={article} className="ai-workbench-message ai-workbench-assistant">
      <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>AI 助理</strong>
        {status && (pending || stopped || (succeeded && !caughtUp) || delivery === "file_failed" || delivery === "file_pending" || turn.capacityRetried) && (
          <span className="ai-workbench-stage">
            {pending && <i className="ai-workbench-spinner"/>}
            {status === "running" && !preview && !firstAction && !replies.length ? "思考中" : succeeded && !caughtUp ? "正在核对交付" : settled && delivery ? outcome : stateLabel(status)}
            {!firstAction && duration}
            {turn.capacityRetried && <small> · 已自动腾出环境重试</small>}
          </span>
        )}
      </div>
      <div className="ai-workbench-message-content">
        {entries.map(({event}) => {
          const key = event.eventSeq;
          if (event.type === "assistant_message") {
            if (progressNote(event)) return null;
            if (event.data.phase === "commentary") return <div className="cx-comment" key={key}><AiMarkdown codex={links} content={text(event)}/></div>;
            return <div className="cx-reply" key={key} data-cx-answer={key}>
              {event.data.phase === "partial_answer" && <small>答复片段</small>}
              <Answer value={text(event)} links={links} identity={linkIdentity}
                analysis={event === target ? { followUp, access: session?.engine === "codex" && !session.retired &&
                  !["revoked","frozen","unknown"].includes(session.status)
                    ? { session, event, onDenied: actions?.onDenied } : undefined }
                  : event.data.phase === "final_answer" && !stopped && !settled ? {waiting:true} : undefined}/>
              {event !== target && (pending || replies.length > 1) && <button className="ai-workbench-text" type="button" onClick={() => void copyReply(key, text(event))}>{copied?.key === key ? copied.message : "复制此段"}</button>}
            </div>;
          }
          if (event.type === "notice") return <div key={key} className="cx-comment"><Entry item={event} isCodex/></div>;
          return event === firstAction ? <Progress key="progress" entries={process} notices={notices} result={result} Entry={Entry} links={links}
            pending={pending} settled={settled} stopped={stopped} duration={duration} plan={plan}
            complete={complete} failed={failedSteps} /> : null;
        })}
        {smoothPreview && <div aria-live="polite" className="cx-live">
          <AiMarkdown codex={links} content={smoothPreview} partial={pending} analysis={CODEX_LIVE_ANALYSIS}/>
          {pending && <span className="ai-workbench-cursor"/>}
          {!pending && <small>未确认完整的输出</small>}
        </div>}
        {(pending || (stopped && !target)) && <CodexCheckpoints events={events} interrupted={stopped}
          onContinue={caughtUp && status === "unknown" && error === "provider_error" &&
            session?.activeOperationId === turn.id ? onContinue : undefined}/>}
        {autoReceipts.map(receiptEvent => {
          const d = receiptEvent.data;
          const summaryObj = (d.receiptSummary && typeof d.receiptSummary === "object") ? d.receiptSummary as Record<string, unknown> : {};
          const objectUrl = typeof d.objectUrl === "string" && d.objectUrl.startsWith("/") ? d.objectUrl : "";
          return <div key={`auto-rcpt-${receiptEvent.eventSeq}`} className="ai-auto-receipt-card" role="status">
            <div className="ai-auto-receipt-head">
              <span className="ai-auto-receipt-badge">⚡ 全程自动授权 · {summaryObj.shortfall ? "部分未成功" : "已自动落库"}</span>
              <strong>{String(d.title || "系统业务动作")}</strong>
              {typeof d.payloadDigest === "string" && d.payloadDigest && <code className="ai-auto-receipt-sha">SHA:{d.payloadDigest}</code>}
            </div>
            {typeof d.summary === "string" && d.summary && <p className="ai-auto-receipt-summary">{d.summary}</p>}
            {typeof summaryObj.shortfall === "string" && summaryObj.shortfall && <p className="ai-auto-receipt-summary" role="alert">⚠️ 没有全部成功：{summaryObj.shortfall}</p>}
            <div className="ai-auto-receipt-meta">
              {typeof summaryObj.warehouse === "string" && summaryObj.warehouse && <span>仓库：<strong>{summaryObj.warehouse}</strong></span>}
              {typeof summaryObj.buyer === "string" && summaryObj.buyer && <span>采购员：<strong>{summaryObj.buyer}</strong></span>}
              {typeof summaryObj.importedCount === "number" && <span>写入品项：<strong>{summaryObj.importedCount} 项</strong></span>}
              {typeof summaryObj.totalQuantity === "number" && <span>总数量：<strong>{summaryObj.totalQuantity} 件</strong></span>}
              {typeof summaryObj.updatedCount === "number" && <span>更新条数：<strong>{summaryObj.updatedCount} 条</strong></span>}
              {typeof summaryObj.taskId === "string" && summaryObj.taskId && <span>计划 ID：<code>{summaryObj.taskId}</code></span>}
              {typeof summaryObj.planId === "string" && summaryObj.planId && <span>备货单 ID：<code>{summaryObj.planId}</code></span>}
              {typeof summaryObj.targetGroupName === "string" && summaryObj.targetGroupName && <span>通知群：<strong>{summaryObj.targetGroupName}</strong></span>}
              {objectUrl && <a className="ai-auto-receipt-link" href={objectUrl}>查看已落库单据 ↗</a>}
            </div>
          </div>;
        })}
        <TurnFiles actions={actions} files={outputs} title="本轮生成"/>
        {caughtUp && !pending && (outputs.length > 0 || stoppedSteps > 0 || unconfirmed > 0) && <div className="cx-outcome">
          {settled && outputs.length > 0 && <strong>{outcome}</strong>}
          {stoppedSteps > 0 && <span>已停止 {stoppedSteps} 项</span>}
          {unconfirmed > 0 && <span>待确认 {unconfirmed} 项</span>}
          {outputs.length > 0 && <span>可下载 {ready}/{outputs.length} 个文件</span>}
        </div>}
        {stopped && <div className="cx-failed" role="status"><strong>{stateLabel(status)}</strong>{explanation && " · " + explanation} {recovery(status, error)}</div>}
        <div className="cx-footer">
          {!firstAction && !!notices.length && <details><summary>执行记录 · {notices.length} 条</summary>
            {notices.map(({event}) => <div key={event.eventSeq}>#{event.eventSeq} {recordTitles[event.type] || event.type} · <Entry item={event} isCodex/></div>)}
          </details>}
          {!pending && copyText && <button type="button" className="ai-workbench-text" onClick={() => void copyReply(-1, copyText)}><Icon name={copied?.key === -1 ? "check" : "copy"} /><span>{copied?.key === -1 ? copied.message : "复制"}</span></button>}
          {target && copyText.length >= 1200 && <button type="button" className="ai-workbench-text" onClick={() => article.current?.querySelector(`[data-cx-answer="${target.eventSeq}"]`)?.scrollIntoView({block:"start"})}>{final ? "跳至结论" : "本轮回复"}</button>}
        </div>
      </div>
    </article>
  </div>;
}

export function CodexTurns({events, operations, ...props}: Props) {
  const turns = useMemo(() => collectCodexTurns(events, operations), [events, operations]);
  const unique = useMemo(() => Array.from(new Map((props.files ?? []).map(file => [file.id, file])).values()), [props.files]);
  return <>{turns.map(turn => <TurnView key={turn.id} turn={turn} {...props} files={unique}/>)}</>;
}
