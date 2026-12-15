"use client";

import { memo, useEffect, useMemo, useRef, useState, type ComponentType } from "react";
import { piLiveText } from "@/lib/ai/pi-live-text";
import { Icon } from "./ai-composer-controls";
import AiMarkdown from "./ai-markdown";
import type { PiEvent, PiOperation } from "./ai-pi-agent-view";

type Entry = ComponentType<{ item: PiEvent; isCodex: boolean }>;
type Props = {
  events: PiEvent[]; operations: PiOperation[]; caughtUp: boolean;
  Entry: Entry;
  stateLabel: (value: string) => string; failure: (code?: string) => string | undefined;
};
type Turn = { id: string; operation?: PiOperation; events: PiEvent[]; };

const text = (e: PiEvent) => typeof e.data.text === "string" ? e.data.text : "";
const terminal = new Set(["failed", "cancelled", "canceled", "aborted", "unknown", "frozen"]);
const skip = new Set(["provider_text_delta", "provider_text_end", "text_delta", "session_created", "user_message"]);
const recordTitles: Record<string, string> = {
  status: "状态", error: "执行异常", usage: "用量", file_ready: "文件就绪",
  agent_settled: "执行结束", workspace_ui: "工作区", skills_loaded: "技能已加载",
};
const titles: Record<string, string> = {
  get_data_freshness: "核对数据截止日", get_sales_summary: "查询销售汇总", get_inventory_health: "查询库存健康",
  get_sales_category_analysis: "查看品类分析", query_system_dataset: "读取业务数据", describe_system_datasets: "核对可用字段",
};
function label(event: PiEvent) {
  const data = event.data;
  if (event.type === "assistant_message") return data.phase === "commentary" ? "进度" : data.phase === "partial_answer" ? "答复片段" : data.phase === "final_answer" ? "最终答复" : "回复";
  if (event.type === "reasoning_summary") return "公开思考摘要";
  if (event.type === "notice") return "提示";
  if (event.type === "usage") return "用量";
  if (event.type === "error") return "执行异常";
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
function collectTurns(events: PiEvent[], operations: PiOperation[]) {
  const turns = new Map<string, Turn>();
  const ops = new Map(operations.map(op => [op.id, op]));
  for (const event of events) {
    if (event.type === "session_created") continue;
    const id = event.operationId || `event-${event.eventSeq}`;
    if (!turns.has(id)) turns.set(id, {id, operation: ops.get(id), events: []});
    turns.get(id)!.events.push(event);
  }
  return Array.from(turns.values());
}

function timeline(events: PiEvent[]) {
  const entries: { event: PiEvent; end?: PiEvent }[] = [];
  const calls = new Map<string, number>();
  for (const event of events) {
    if (skip.has(event.type) || (event.type === "assistant_message" && !text(event))) continue;
    const key = event.data.toolCallId;
    if (key && typeof key === "string") {
      if (event.type === "tool_start") calls.set(key, entries.length);
      if (event.type === "tool_end" && calls.has(key)) {
        entries[calls.get(key)!]!.end = event;
        calls.delete(key);
        continue;
      }
    }
    // The current service omits toolCallId. Only collapse adjacent matching
    // steps when they have the same explicit command or system tool.
    const previous = entries.at(-1);
    if (!key && event.type === "tool_end" && previous && !previous.end &&
        previous.event.type === "tool_start" && !previous.event.data.toolCallId) {
      const a = previous.event.data, b = event.data;
      if (a.name === b.name && ((a.name === "exec_command" && a.command && a.command === b.command) ||
          (a.name === "system_tool" && a.tool && a.tool === b.tool))) {
        previous.end = event;
        continue;
      }
    }
    entries.push({event});
  }
  return entries;
}

const Answer = memo(function Answer({ value }: { value: string }) {
  const root = useRef<HTMLDivElement>(null);
  const [headings, setHeadings] = useState<string[]>([]);
  const headingSelector = ".ai-workbench-markdown > :is(h1,h2,h3,h4)";
  useEffect(() => {
    const node = root.current;
    if (!node || value.length < 500) { setHeadings([]); return; }
    // The headings render alongside this component. Observing all descendants
    // here would also observe code/table controls being remounted by Markdown.
    setHeadings(Array.from(node.querySelectorAll(headingSelector)).map(h => h.textContent ?? "").slice(0, 100));
  }, [value]);
  return <div className="cx-answer">
    {headings.length >= 3 && <details className="cx-outline"><summary>答复目录 · {headings.length}</summary>
      {headings.map((h,i) => <button key={i} type="button" className="ai-workbench-text" onClick={() => root.current?.querySelectorAll(headingSelector)[i]?.scrollIntoView({block:"start"})}>{h}</button>)}
    </details>}
    <div ref={root}><AiMarkdown content={value} expandTables /></div>
  </div>;
});

function TurnView({ turn, caughtUp, Entry, stateLabel, failure }: { turn: Turn } & Omit<Props, "events"|"operations">) {
  const {events, operation} = turn;
  const entries = timeline(events);
  const status = operation?.status ?? String(events.filter(e => e.type === "status").at(-1)?.data.status ?? "");
  const pending = ["running","queued","canceling","aborting"].includes(status);
  const stopped = terminal.has(status);
  const preview = piLiveText(events, turn.id, {clearOnUnboundAnswer:true});
  const user = events.filter(e => e.type === "user_message");
  const replies = entries.filter(({event}) => event.type === "assistant_message");
  const final = caughtUp && ["succeeded","completed"].includes(status) ? replies.filter(({event}) => event.data.phase === "final_answer").at(-1)?.event : undefined;
  const oldReply = !final && ["succeeded","completed"].includes(status) && caughtUp && replies.every(({event}) => event.data.phase == null) ? replies.at(-1)?.event : undefined;
  const target = final ?? oldReply;
  const copyText = target ? text(target) : [...replies.filter(e => e.event.data.phase !== "commentary").map(e => text(e.event)), preview].filter(Boolean).join("\n\n");
  const article = useRef<HTMLElement>(null);
  const [copied, setCopied] = useState<{ key: number; message: string } | null>(null);
  useEffect(() => {
    if (!copied) return;
    const id = setTimeout(() => setCopied(null), 2000);
    return () => clearTimeout(id);
  }, [copied]);
  const steps = entries.filter(({event}) => ["tool_start", "tool_end", "subagent"].includes(event.type));
  const latestError = entries.filter(({event}) => event.type === "error").at(-1)?.event;
  const error = operation?.errorCode || String(latestError?.data.code ?? "");
  const notices = entries.filter(({event}) =>
    !["assistant_message","notice","tool_start","tool_end","subagent","reasoning_summary"].includes(event.type));
  if (!user.length && !entries.length && !preview) return null;
  if (!events[0]?.operationId && !user.length && !replies.length && !preview) {
    return <div className="cx-comment"><Entry item={events[0]!} isCodex /></div>;
  }
  async function copyReply(key: number, value: string) {
    try {
      await navigator.clipboard.writeText(value);
      setCopied({key, message: "已复制"});
    } catch {
      setCopied({key, message: "复制失败"});
    }
  }
  return <div className="cx-turn" data-cx-turn={turn.id}>
    {user.map(event => <article key={event.eventSeq} className="ai-workbench-message ai-workbench-user">
      <div className="ai-workbench-message-content"><p>{text(event)}</p></div>
    </article>)}
    <article ref={article} className="ai-workbench-message ai-workbench-assistant">
      <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>小特 · Codex</strong>
        {status && <span className="ai-workbench-stage">{pending && <i className="ai-workbench-spinner"/>}{status === "running" && !preview && !steps.length && !replies.length ? "思考中" : stateLabel(status)}
          {!pending && elapsed(operation?.createdAt ?? events[0]?.createdAt, operation?.updatedAt ?? events.at(-1)?.createdAt)}
        </span>}
      </div>
      <div className="ai-workbench-message-content">
        {entries.map(({event, end}) => {
          const key = event.eventSeq;
          if (event.type === "assistant_message") {
            if (event.data.phase === "commentary") return <div className="cx-comment" key={key}><AiMarkdown content={text(event)}/></div>;
            return <div className="cx-reply" key={key} data-cx-answer={key}>
              {event.data.phase === "partial_answer" && <small>答复片段</small>}
              <Answer value={text(event)}/>
              {event !== target && (pending || replies.length > 1) && <button className="ai-workbench-text" type="button" onClick={() => void copyReply(key, text(event))}>{copied?.key === key ? copied.message : "复制此段"}</button>}
            </div>;
          }
          if (event.type === "notice") return <div key={key} className="cx-comment"><Entry item={event} isCodex/></div>;
          if (!["tool_start","tool_end","subagent","reasoning_summary"].includes(event.type)) return null;
          const item = end ? {...end, data: {...event.data, ...end.data}} : event;
          const failed = !!item.data.error || typeof item.data.exitCode === "number" && item.data.exitCode !== 0;
          const active = !end && event.type === "tool_start" && pending && entries.at(-1)?.event === event;
          const note = item.type === "tool_end" ? (failed ? " · 异常" : " · 已结束") : active ? " · 进行中" : event.type === "tool_start" ? " · 开始" : "";
          return <details key={key} className="cx-step"><summary>{label(event)}{note}{end && elapsed(event.createdAt, end.createdAt)}</summary>
            <Entry item={item} isCodex/>
          </details>;
        })}
        {preview && <div aria-live="polite" className="cx-live">
          <AiMarkdown content={preview} partial={pending}/>
          {pending && <span className="ai-workbench-cursor"/>}
          {!pending && <small>未确认完整的输出</small>}
        </div>}
        {stopped && <div className="cx-failed" role="status">{stateLabel(status)} · {failure(error) || error || "任务未完成"}　{status === "unknown" ? "结果待核实，请勿重复提交。" : "已保留本轮可见内容。"}</div>}
        <div className="cx-footer">
          {!!notices.length && <details><summary>执行记录 · {notices.length} 条</summary>
            {notices.map(({event}) => <div key={event.eventSeq}>#{event.eventSeq} {recordTitles[event.type] || event.type} · <Entry item={event} isCodex/></div>)}
          </details>}
          {target && <button type="button" className="ai-workbench-text" onClick={() => article.current?.querySelector(`[data-cx-answer="${target.eventSeq}"]`)?.scrollIntoView({block:"start"})}>跳至结论</button>}
          {!pending && copyText && <button type="button" className="ai-workbench-text" onClick={() => void copyReply(-1, copyText)}>{copied?.key === -1 ? copied.message : "复制 Markdown"}</button>}
        </div>
      </div>
    </article>
  </div>;
}

export function CodexTurns({events, operations, ...props}: Props) {
  const turns = useMemo(() => collectTurns(events, operations), [events, operations]);
  return <>{turns.map(turn => <TurnView key={turn.id} turn={turn} {...props}/>)}</>;
}
