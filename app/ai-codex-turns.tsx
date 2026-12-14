"use client";

import { memo, useEffect, useMemo, useRef, useState, type ComponentType } from "react";
import { piLiveText } from "@/lib/ai/pi-live-text";
import { Icon } from "./ai-composer-controls";
import { AiMarkdown } from "./ai-chat-workbench";
import type { PiEvent, PiFile, PiOperation } from "./ai-pi-agent-view";
import { CodexFileCard, canRead, type FileActions } from "./ai-codex-files";

type Entry = ComponentType<{ item: PiEvent; isCodex: boolean }>;
type Props = {
  events: PiEvent[]; operations: PiOperation[]; files: PiFile[]; caughtUp: boolean;
  actions: FileActions; Entry: Entry;
  stateLabel: (value: string) => string; failure: (code?: string) => string | undefined;
};
type Turn = { id: string; operation?: PiOperation; events: PiEvent[]; inputs: PiFile[]; outputs: PiFile[] };

const text = (e: PiEvent) => typeof e.data.text === "string" ? e.data.text : "";
const terminal = new Set(["failed", "cancelled", "canceled", "aborted", "unknown", "frozen"]);
const skip = new Set(["provider_text_delta", "provider_text_end", "text_delta", "file_ready", "artifact_status", "session_created", "user_message"]);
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

function collectTurns(events: PiEvent[], operations: PiOperation[], files: PiFile[]) {
  const turns = new Map<string, Turn>();
  const byId = new Map<string, PiFile>();
  const ops = new Map(operations.map(op => [op.id, op]));
  function turn(id: string) {
    if (!turns.has(id)) turns.set(id, {id, operation: ops.get(id), events: [], inputs: [], outputs: []});
    return turns.get(id)!;
  }
  for (const event of events) {
    if (event.operationId) turn(event.operationId).events.push(event);
    const file = event.data.file as PiFile | undefined;
    if (["file_ready","artifact_status"].includes(event.type) && file && typeof file.id === "string") byId.set(file.id, file);
  }
  for (const file of files) byId.set(file.id, file);
  for (const file of byId.values()) {
    if (file.operationId && file.direction !== "input") turns.get(file.operationId)?.outputs.push(file);
  }
  for (const t of turns.values()) {
    const ids = t.events.find(e => e.type === "user_message")?.data.fileIds;
    if (Array.isArray(ids)) t.inputs = ids.flatMap(id => byId.get(id) ?? []);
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
    entries.push({event});
  }
  return entries;
}

const Answer = memo(function Answer({ value, files, open }: { value: string; files: PiFile[]; open: FileActions["open"] }) {
  const root = useRef<HTMLDivElement>(null);
  const [headings, setHeadings] = useState<string[]>([]);
  const headingSelector = ".ai-workbench-markdown > :is(h1,h2,h3,h4)";
  useEffect(() => {
    const node = root.current;
    if (!node || value.length < 500) return;
    function update() {
      setHeadings(Array.from(node!.querySelectorAll(headingSelector)).map(h => h.textContent ?? "").slice(0, 100));
    }
    update();
    const observer = new MutationObserver(update);
    observer.observe(node, {childList: true, subtree: true});
    return () => observer.disconnect();
  }, [value]);
  return <div className="cx-answer">
    {headings.length >= 3 && <details className="cx-outline"><summary>答复目录 · {headings.length}</summary>
      {headings.map((h,i) => <button key={i} type="button" className="ai-workbench-text" onClick={() => root.current?.querySelectorAll(headingSelector)[i]?.scrollIntoView({block:"start"})}>{h}</button>)}
    </details>}
    <div ref={root}><AiMarkdown content={value} codex={{ files, open }}/></div>
  </div>;
}, (a,b) => a.value === b.value && a.open === b.open && a.files.length === b.files.length &&
  a.files.every((file,i) => file.id === b.files[i]?.id && file.validationStatus === b.files[i]?.validationStatus && file.previewStatus === b.files[i]?.previewStatus));

function TurnView({ turn, caughtUp, actions, Entry, stateLabel, failure }: { turn: Turn } & Omit<Props, "events"|"operations"|"files">) {
  const {events, operation, inputs, outputs} = turn;
  const entries = timeline(events);
  const status = operation?.status ?? String(events.filter(e => e.type === "status").at(-1)?.data.status ?? "");
  const pending = ["running","queued","canceling"].includes(status);
  const stopped = terminal.has(status);
  const preview = piLiveText(events, turn.id, {clearOnUnboundAnswer:true});
  const user = events.filter(e => e.type === "user_message");
  const replies = entries.filter(({event}) => event.type === "assistant_message");
  const final = caughtUp && status === "succeeded" ? replies.filter(({event}) => event.data.phase === "final_answer").at(-1)?.event : undefined;
  const oldReply = !final && status === "succeeded" && caughtUp && replies.every(({event}) => event.data.phase == null) ? replies.at(-1)?.event : undefined;
  const target = final ?? oldReply;
  const copyText = target ? text(target) : [...replies.filter(e => e.event.data.phase !== "commentary").map(e => text(e.event)), preview].filter(Boolean).join("\n\n");
  const article = useRef<HTMLElement>(null);
  const [copied, setCopied] = useState("");
  useEffect(() => {
    if (!copied) return;
    const id = setTimeout(() => setCopied(""), 2000);
    return () => clearTimeout(id);
  }, [copied]);
  const steps = entries.filter(({event}) => ["tool_start", "tool_end", "subagent"].includes(event.type));
  const latestError = entries.filter(({event}) => event.type === "error").at(-1)?.event;
  const error = operation?.errorCode || String(latestError?.data.code ?? "");
  const ready = outputs.filter(canRead).length;
  const notices = entries.filter(({event}) => ["status","usage","agent_settled","error","workspace_ui"].includes(event.type));
  if (!user.length && !replies.length && !pending && !stopped && !preview && !outputs.length && !steps.length && !entries.some(e => e.event.type === "notice")) return null;
  return <div className="cx-turn" data-cx-turn={turn.id}>
    {user.map((event,index) => <article key={event.eventSeq} className="ai-workbench-message ai-workbench-user">
      <div className="ai-workbench-message-content"><p>{text(event)}</p>
        {!index && inputs.map(f => <button key={f.id} className="cx-inline-file" type="button" onClick={() => actions.open(f)}>{f.fileName}</button>)}
      </div>
    </article>)}
    <article ref={article} className="ai-workbench-message ai-workbench-assistant">
      <div className="ai-workbench-message-heading"><span className="ai-workbench-brand"><Icon name="spark" /></span><strong>小特 · Codex</strong>
        {status && <span className="ai-workbench-stage">{pending && <i className="ai-workbench-spinner"/>}{stateLabel(status)}
          {!pending && elapsed(operation?.createdAt ?? events[0]?.createdAt, operation?.updatedAt ?? events.at(-1)?.createdAt)}
        </span>}
      </div>
      <div className="ai-workbench-message-content">
        {entries.map(({event, end}) => {
          const key = event.eventSeq;
          if (event.type === "assistant_message") {
            if (event.data.phase === "commentary") return <div className="cx-comment" key={key}><AiMarkdown content={text(event)} codex={{ files: outputs, open: actions.open }}/></div>;
            return <div key={key} data-cx-answer={key}>
              {event.data.phase === "partial_answer" && <small>答复片段</small>}
              <Answer value={text(event)} files={outputs} open={actions.open}/>
            </div>;
          }
          if (event.type === "notice") return <div key={key} className="cx-comment"><Entry item={event} isCodex/></div>;
          if (!["tool_start","tool_end","subagent","reasoning_summary"].includes(event.type)) return null;
          const item = end ? {...end, data: {...event.data, ...end.data}} : event;
          const failed = !!item.data.error || typeof item.data.exitCode === "number" && item.data.exitCode !== 0;
          const active = !end && event.type === "tool_start" && pending;
          const note = item.type === "tool_end" ? (failed ? " · 异常" : " · 已结束") : active ? " · 进行中" : "";
          return <details key={key} className="cx-step"><summary>{label(event)}{note}{end && elapsed(event.createdAt, end.createdAt)}</summary>
            <Entry item={item} isCodex/>
          </details>;
        })}
        {preview && <div aria-live="polite" className="cx-live">
          <AiMarkdown content={preview} partial={pending} codex={{files:outputs,open:actions.open}}/>
          {pending && <span className="ai-workbench-cursor"/>}
          {!pending && <small>未确认完整的输出</small>}
        </div>}
        {stopped && <div className="cx-failed" role="status">{stateLabel(status)} · {failure(error) || error || "任务未完成"}。{status === "unknown" ? "结果待核实，请勿重复提交。" : "已保留本轮可见内容。"}</div>}
        {!!outputs.length && <div className="cx-files">{outputs.map(file => <CodexFileCard key={file.id} file={file} actions={actions}/>)}</div>}
        <div className="cx-footer">
          {!!notices.length && <details><summary>记录 · {steps.length} 项操作{!!outputs.length && ` · ${ready}/${outputs.length} 份文件可下载`}</summary>
            {notices.map(({event}) => <div key={event.eventSeq}><Entry item={event} isCodex/></div>)}
          </details>}
          {target && <button type="button" className="ai-workbench-text" onClick={() => article.current?.querySelector(`[data-cx-answer="${target.eventSeq}"]`)?.scrollIntoView({block:"start"})}>{final ? "跳至结论" : "本轮回复"}</button>}
          {!pending && copyText && <button type="button" className="ai-workbench-text" onClick={() => void navigator.clipboard.writeText(copyText).then(() => setCopied("已复制")).catch(() => setCopied("复制失败"))}>{copied || "复制 Markdown"}</button>}
        </div>
      </div>
    </article>
  </div>;
}

export function CodexTurns({events, operations, files, ...props}: Props) {
  const turns = useMemo(() => collectTurns(events,operations,files),[events,operations,files]);
  return <>{events.filter(e => !e.operationId && e.type === "notice").map(item => <div className="cx-comment" key={item.eventSeq}><props.Entry item={item} isCodex/></div>)}{turns.map(turn => <TurnView key={turn.id} turn={turn} {...props}/>)}</>;
}
