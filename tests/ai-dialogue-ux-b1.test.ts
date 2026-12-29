import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { setTimeout as wait } from "node:timers/promises";
import { build } from "esbuild";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import AiChatWorkbench, {
  AiChatClarificationCard,
  computeExecPopoverBelow,
  computeExecPopoverMaxHeight,
  ExecutionPopover,
  ToolStepsTimeline,
  type AiWorkbenchProps,
} from "../app/ai-chat-workbench";
import AiMarkdown from "../app/ai-markdown";
import { piFailureLabel } from "../app/ai-pi-agent-view";
import AiArtifactCanvas, { formatCanvasTableCell } from "../app/ai-artifact-canvas";
import { AiMessageArtifacts, shouldReleasePendingAiChatRequest } from "../app/ai-assistant-view";
import {
  formatArtifactColumnHeader,
  formatArtifactDisplayCell,
  formatArtifactRowSummary,
  formatArtifactToolTitle,
  isCentsColumn,
  isIdentifierColumn,
  isPctColumn,
  isRateColumn,
  isRateOrPctColumn,
  normalizeArtifactNumericCell,
  presentArtifactForCanvas,
} from "../lib/ai/artifact-format";
import type { AiExecutionInfo, AiToolStepInfo } from "../lib/ai/model-generation";

function makeProps(overrides: Partial<AiWorkbenchProps> = {}): AiWorkbenchProps {
  const noop = () => {};
  return {
    compact: false,
    currentTitle: "测试对话",
    activeConversationId: "conv-1",
    conversations: [{ id: "conv-1", title: "测试对话", updatedAt: "2026-12-28T08:00:00Z" }],
    conversationTotal: 1,
    hasMoreConversations: false,
    loadingMoreConversations: false,
    messages: [],
    hasOlderMessages: false,
    loadingOlderMessages: false,
    models: [{ id: "m1", name: "主力模型", modelType: "text", isDefault: true }],
    selectedModelId: "m1",
    canChat: true,
    busy: false,
    sending: false,
    stopping: false,
    loading: false,
    recoveryBlocked: false,
    draft: "",
    error: "",
    notice: "",
    context: null,
    contextError: "",
    liveAnswer: null,
    onDraft: noop,
    onSend: noop,
    onStop: noop,
    onNew: noop,
    onOpen: noop,
    onDelete: noop,
    onModel: noop,
    onExpand: noop,
    onMore: noop,
    onOlder: noop,
    onRefresh: noop,
    onRemoveContext: noop,
    renderArtifacts: () => null,
    ...overrides,
  };
}

function collectFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    const st = statSync(full);
    if (st.isDirectory()) out.push(...collectFiles(full));
    else if (/\.(ts|tsx|js|jsx|mjs|css)$/.test(entry)) out.push(full);
  }
  return out;
}

test("ToolStepsTimeline accurately separates succeeded, failed, and truncated counts", () => {
  const mixedSteps: AiToolStepInfo[] = [
    { id: "1", name: "sales", title: "销售明细", status: "succeeded", ok: true, durationMs: 420 },
    { id: "2", name: "stock", title: "库存快照", status: "failed", ok: false, durationMs: 180 },
    { id: "3", name: "profit", title: "毛利汇总", status: "succeeded", ok: true, durationMs: 600, truncated: true },
  ];
  const mixedHtml = renderToStaticMarkup(
    createElement(ToolStepsTimeline, {
      steps: mixedSteps,
      progressNotes: ["先按店铺汇总销售，再补查库存口径。"],
    }),
  );
  assert.match(mixedHtml, /已核实 2 项数据（1 项预览） · 1 次未成功 · 1\.20s/);
  assert.doesNotMatch(mixedHtml, /已核实 3 项/);
  assert.ok(
    mixedHtml.indexOf("先按店铺汇总销售，再补查库存口径。") < mixedHtml.indexOf("销售明细"),
    "progressNotes should appear before tool steps inside the collapsible block",
  );

  const conflictingHtml = renderToStaticMarkup(
    createElement(ToolStepsTimeline, {
      steps: [
        { id: "c1", name: "x", title: "冲突步骤", status: "succeeded", ok: false, truncated: true, durationMs: 300, rowCount: -5 },
        { id: "c2", name: "y", title: "正常步骤", status: "succeeded", ok: true, durationMs: 200, rowCount: 12 },
      ],
    }),
  );
  assert.match(conflictingHtml, /已核实 1 项数据 · 1 次未成功 · 0\.50s/);
  assert.doesNotMatch(conflictingHtml, /1 项预览/);
  assert.doesNotMatch(conflictingHtml, /-5行/);
  assert.match(conflictingHtml, /12行/);

  const dirtyTimelineHtml = renderToStaticMarkup(
    createElement(ToolStepsTimeline, {
      steps: [null, "bad", { status: "unknown" }] as unknown as AiToolStepInfo[],
      progressNotes: [null, 42, "  合法说明  "] as unknown as string[],
    }),
  );
  assert.match(dirtyTimelineHtml, /工具记录（1 项）/);
  assert.match(dirtyTimelineHtml, /状态未知/);
  assert.match(dirtyTimelineHtml, /合法说明/);

  const failedOnlyHtml = renderToStaticMarkup(
    createElement(ToolStepsTimeline, {
      steps: [
        { id: "1", name: "a", title: "查询A", status: "failed", ok: false, durationMs: 250 },
        { id: "2", name: "b", title: "查询B", status: "failed", ok: false, durationMs: 250 },
      ],
    }),
  );
  assert.match(failedOnlyHtml, /数据查询未成功（2 次失败） · 0\.50s/);

  const truncatedOnlyHtml = renderToStaticMarkup(
    createElement(ToolStepsTimeline, {
      steps: [
        { id: "1", name: "a", title: "查询A", status: "succeeded", ok: true, truncated: true },
        { id: "2", name: "b", title: "查询B", status: "succeeded", ok: true },
      ],
    }),
  );
  assert.match(truncatedOnlyHtml, /已核实 2 项数据（1 项预览）/);

  const notesOnlyHtml = renderToStaticMarkup(
    createElement(ToolStepsTimeline, {
      progressNotes: ["正在切换到按渠道口径复核。"],
    }),
  );
  assert.match(notesOnlyHtml, /过程说明（1 条）/);
  assert.match(notesOnlyHtml, /正在切换到按渠道口径复核。/);
});

test("AiChatWorkbench renders incompleteConclusion notice and ExecutionPopover shows stageTimings and autoThinkingSelected", () => {
  const execution: AiExecutionInfo = {
    durationMs: 3400,
    providerCalls: 2,
    toolCalls: 3,
    incompleteConclusion: true,
    stageTimings: {
      firstTokenMs: 480,
      providerMs: 2100,
      toolMs: 850,
      contextMs: 120,
      admitMs: 30,
    },
    conversationSettings: {
      thinkingLevel: null,
      effectiveThinkingLevel: "low",
      promptPreset: "general",
      extraInstructions: false,
      autoThinkingSelected: true,
    },
  };
  const workbenchHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        messages: [
          {
            id: "msg-1",
            conversationId: "conv-1",
            role: "assistant",
            content: "已完成前两步数据核查。",
            messageKind: "message",
            createdAt: "2026-12-28T08:01:00Z",
            contentTruncated: false,
            execution,
          },
        ],
      }),
    ),
  );
  assert.match(workbenchHtml, /查询轮次已达上限，以上为阶段进展，尚未生成最终结论。/);

  const popHtml = renderToStaticMarkup(
    createElement(ExecutionPopover, { value: execution, open: true }),
  );
  assert.match(popHtml, /首字 480ms/);
  assert.match(popHtml, /模型推理 2\.10s/);
  assert.match(popHtml, /工具耗时 850ms/);
  assert.match(popHtml, /自动低档提速/);

  const badTimingPopHtml = renderToStaticMarkup(
    createElement(ExecutionPopover, {
      value: {
        durationMs: 1000,
        providerCalls: 1,
        stageTimings: { firstTokenMs: Number.NaN, providerMs: -10, toolMs: Number.POSITIVE_INFINITY },
      },
      open: true,
    }),
  );
  assert.doesNotMatch(badTimingPopHtml, /分段耗时/);
  assert.doesNotMatch(badTimingPopHtml, /NaN|Infinity/);
});

test("composer unlocks typing during streaming, renders queue bar and stop-and-ask controls, and disables on recoveryBlocked", () => {
  const noop = () => {};
  const streamingHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        sending: true,
        draft: "补充对比去年同期",
        queuedFollowUp: "再拆到各店铺",
        onQueueFollowUp: noop,
        onCancelQueuedFollowUp: noop,
        onEditQueuedFollowUp: noop,
        onStopAndAsk: noop,
        liveAnswer: {
          prompt: "查本月净销售额",
          content: "正在整理",
          stage: "正在核查数据",
          tools: [],
          progressNotes: ["先核查天猫店铺。"],
        },
      }),
    ),
  );
  const textareaMatch = streamingHtml.match(/<textarea[^>]*aria-label="输入 AI 问题"[^>]*>/);
  assert.ok(textareaMatch, "textarea should render");
  assert.doesNotMatch(textareaMatch[0], /\bdisabled(?:=|(?:\s|>))/i, "textarea must remain editable while sending");
  assert.match(streamingHtml, /排入下一轮/);
  assert.match(streamingHtml, /停下改问/);
  assert.match(streamingHtml, /已排队/);
  assert.match(streamingHtml, /title="再拆到各店铺"/);
  assert.match(streamingHtml, /再拆到各店铺/);
  assert.match(streamingHtml, />编辑</);
  assert.match(streamingHtml, />撤回</);
  assert.match(streamingHtml, /先核查天猫店铺。/);

  const stoppingHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        sending: true,
        stopping: true,
        draft: "想改问的新问题",
        onQueueFollowUp: noop,
        onStopAndAsk: noop,
      }),
    ),
  );
  assert.match(stoppingHtml, /<button[^>]*class="ai-composer-queue-btn"[^>]*disabled[^>]*>排入下一轮<\/button>/);
  assert.match(stoppingHtml, /<button[^>]*class="ai-composer-queue-btn is-stop-ask"[^>]*disabled[^>]*>停下改问<\/button>/);
  assert.match(stoppingHtml, /正在停止当前回复…/);

  const blockedHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        recoveryBlocked: true,
      }),
    ),
  );
  const blockedTextarea = blockedHtml.match(/<textarea[^>]*aria-label="输入 AI 问题"[^>]*>/);
  assert.ok(blockedTextarea, "textarea should render when recoveryBlocked");
  assert.match(blockedTextarea[0], /\bdisabled/i, "textarea must be disabled when recoveryBlocked");
});

test("AiChatClarificationCard enforces option bounds, never pre-selects, and collapses when resolved or dismissed", () => {
  const activeHtml = renderToStaticMarkup(
    createElement(AiChatClarificationCard, {
      messageId: "m-1",
      clarification: {
        question: "请问要看哪个时间范围？",
        options: [
          { label: "近 7 天", description: "快速判断近期波动", recommended: true },
          { label: "近 30 天", description: "观察趋势" },
          { label: "本月至今" },
          { label: "上月全月" },
          { label: "超出上限的第五项" },
        ],
        allowFreeform: true,
      },
    }),
  );
  assert.match(activeHtml, /请问要看哪个时间范围？/);
  assert.match(activeHtml, /推荐/);
  assert.doesNotMatch(activeHtml, /aria-checked="true"/, "must never auto-select an option");
  assert.doesNotMatch(activeHtml, /超出上限的第五项/, "must cap options at 4");
  assert.match(activeHtml, /其他 \/ 自由补充/);
  assert.match(activeHtml, /确认并继续/);
  assert.match(activeHtml, /忽略/);
  assert.match(activeHtml, /用于明确查询范围，不代表授权执行业务写入/);
  assert.match(activeHtml, /<button[^>]*class="ai-clarify-confirm"[^>]*disabled/);

  const tooFewHtml = renderToStaticMarkup(
    createElement(AiChatClarificationCard, {
      messageId: "m-2",
      clarification: {
        question: "只有一个选项",
        options: [{ label: "唯一选项" }],
      },
    }),
  );
  assert.equal(tooFewHtml, "", "cards with fewer than 2 valid options should not render");

  const dupAndDirtyHtml = renderToStaticMarkup(
    createElement(AiChatClarificationCard, {
      messageId: "m-dup",
      clarification: {
        question: "重复项应去重",
        options: [
          { label: " 近 7 天 " },
          { label: "近 7 天" },
        ],
      },
    }),
  );
  assert.equal(dupAndDirtyHtml, "", "cards with fewer than 2 unique options should not render");

  const dirtyClarifyHtml = renderToStaticMarkup(
    createElement(AiChatClarificationCard, {
      messageId: "m-dirty",
      clarification: {
        question: "脏数据防护",
        options: [
          null,
          { label: "选项一", description: 123, recommended: "yes" },
          { label: "选项二", description: "  说明  ", recommended: true },
        ],
      } as unknown as NonNullable<AiExecutionInfo["clarification"]>,
    }),
  );
  assert.match(dirtyClarifyHtml, /选项一/);
  assert.match(dirtyClarifyHtml, /选项二/);
  assert.match(dirtyClarifyHtml, /说明/);
  assert.equal((dirtyClarifyHtml.match(/ai-clarify-badge/g) ?? []).length, 1, "only strict recommended === true gets badge");

  assert.equal(
    renderToStaticMarkup(
      createElement(AiChatClarificationCard, {
        messageId: "m-null",
        clarification: null as unknown as NonNullable<AiExecutionInfo["clarification"]>,
      }),
    ),
    "",
  );

  const resolvedHtml = renderToStaticMarkup(
    createElement(AiChatClarificationCard, {
      messageId: "m-3",
      clarification: {
        question: "请问要看哪个时间范围？",
        options: [{ label: "近 7 天" }, { label: "近 30 天" }],
      },
      resolved: true,
    }),
  );
  assert.match(resolvedHtml, /data-clarify-state="resolved"/);
  assert.match(resolvedHtml, /已继续/);
  assert.doesNotMatch(resolvedHtml, /确认并继续/);

  const dismissedHtml = renderToStaticMarkup(
    createElement(AiChatClarificationCard, {
      messageId: "m-4",
      clarification: {
        question: "请问要看哪个时间范围？",
        options: [{ label: "近 7 天" }, { label: "近 30 天" }],
      },
      dismissed: true,
    }),
  );
  assert.match(dismissedHtml, /data-clarify-state="dismissed"/);
  assert.match(dismissedHtml, /已忽略/);

  const workbenchResolvedHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        messages: [
          {
            id: "a-1",
            conversationId: "conv-1",
            role: "assistant",
            content: "请先确认范围。",
            messageKind: "message",
            createdAt: "2026-12-28T08:00:00Z",
            contentTruncated: false,
            execution: {
              clarification: {
                question: "按哪个平台统计？",
                options: [{ label: "京东" }, { label: "天猫" }],
              },
            },
          },
          {
            id: "u-2",
            conversationId: "conv-1",
            role: "user",
            content: "看京东",
            messageKind: "message",
            createdAt: "2026-12-28T08:01:00Z",
            contentTruncated: false,
          },
        ],
      }),
    ),
  );
  assert.match(workbenchResolvedHtml, /data-clarify-state="resolved"/);
  assert.match(workbenchResolvedHtml, /已继续/);

  const workbenchStreamingClarifyHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        sending: true,
        messages: [
          {
            id: "a-2",
            conversationId: "conv-1",
            role: "assistant",
            content: "请先确认范围。",
            messageKind: "message",
            createdAt: "2026-12-28T08:00:00Z",
            contentTruncated: false,
            execution: {
              clarification: {
                question: "按哪个平台统计？",
                options: [{ label: "京东" }, { label: "天猫" }],
              },
            },
          },
        ],
      }),
    ),
  );
  assert.match(workbenchStreamingClarifyHtml, /<button[^>]*class="ai-clarify-dismiss"[^>]*disabled/);

  const workbenchContextResetHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        messages: [
          {
            id: "a-old",
            conversationId: "conv-1",
            role: "assistant",
            content: "请先确认范围。",
            messageKind: "message",
            createdAt: "2026-12-28T08:00:00Z",
            contentTruncated: false,
            execution: {
              clarification: {
                question: "按哪个平台统计？",
                options: [{ label: "京东" }, { label: "天猫" }],
              },
            },
          },
          {
            id: "r-1",
            conversationId: "conv-1",
            role: "assistant",
            content: "上下文已压缩。",
            messageKind: "context_reset",
            createdAt: "2026-12-28T08:02:00Z",
            contentTruncated: false,
          },
        ],
      }),
    ),
  );
  assert.match(workbenchContextResetHtml, /data-clarify-state="resolved"/);

  const workbenchBusyClarifyHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        busy: true,
        messages: [
          {
            id: "a-busy",
            conversationId: "conv-1",
            role: "assistant",
            content: "请先确认范围。",
            messageKind: "message",
            createdAt: "2026-12-28T08:00:00Z",
            contentTruncated: false,
            execution: {
              clarification: {
                question: "按哪个平台统计？",
                options: [{ label: "京东" }, { label: "天猫" }],
              },
            },
          },
        ],
      }),
    ),
  );
  assert.match(workbenchBusyClarifyHtml, /<button[^>]*class="ai-clarify-dismiss"[^>]*disabled/);

  const workbenchContextErrClarifyHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        context: {
          version: 1,
          module: "sales",
          moduleLabel: "销售分析",
          view: "overview",
          period: null,
          importSource: null,
          suggestedTools: [],
          filters: {},
        },
        contextError: "上下文失效",
        messages: [
          {
            id: "a-ctx",
            conversationId: "conv-1",
            role: "assistant",
            content: "请先确认范围。",
            messageKind: "message",
            createdAt: "2026-12-28T08:00:00Z",
            contentTruncated: false,
            execution: {
              clarification: {
                question: "按哪个平台统计？",
                options: [{ label: "京东" }, { label: "天猫" }],
              },
            },
          },
        ],
      }),
    ),
  );
  assert.match(workbenchContextErrClarifyHtml, /<button[^>]*class="ai-clarify-dismiss"[^>]*disabled/);
});

test("app/ has zero remaining legacy 小特 wording and Pi active foreground polling is 1000ms", () => {
  const appFiles = collectFiles(join(process.cwd(), "app"));
  const hits: string[] = [];
  for (const file of appFiles) {
    const text = readFileSync(file, "utf8");
    if (text.includes("小特")) hits.push(file);
  }
  assert.deepEqual(hits, [], `Found remaining 小特 in: ${hits.join(", ")}`);

  const piSource = readFileSync(join(process.cwd(), "app/ai-pi-agent-view.tsx"), "utf8");
  assert.match(
    piSource,
    /!inView\s*\?\s*10_000\s*:\s*isOperationActive \|\| hasPendingForSession\s*\?\s*1000\s*:\s*15_000/,
  );

  const assistantSource = readFileSync(join(process.cwd(), "app/ai-assistant-view.tsx"), "utf8");
  assert.match(assistantSource, /value\.progressNote/);
  assert.match(assistantSource, /thinking: false,\s*progressNotes: nextNotes/);
  assert.match(assistantSource, /上一轮未完成，排队消息已退回输入框草稿/);
  assert.match(assistantSource, /原请求结果尚未确认，排队消息已退回输入框草稿；请刷新核对原请求，也可新建对话。/);
  assert.match(assistantSource, /queuedFollowUp=\{queuedFollowUp && queuedFollowUp\.conversationKey === currentConversationKey \? queuedFollowUp\.text : ""\}/);
  assert.doesNotMatch(assistantSource, /queuedFollowUp=\{[^}]*turnGenerationRef\.current/);
  assert.match(assistantSource, /queued\.conversationKey === exactConversationKey/);
  assert.match(assistantSource, /if \(!trimmed \|\| !canChat \|\| recoveryBlockedRef\.current \|\| !sending \|\| stopping \|\| !sendControllerRef\.current \|\| stopRequestRef\.current\?\.active\) return false;/);
  assert.match(assistantSource, /const sentDraft = overrideMessage === undefined \? messageDraft : "";/);
  assert.match(assistantSource, /if \(overrideMessage === undefined\) \{\s*setMessageDraft\(""\);/);
  assert.match(assistantSource, /originalPrompt && current\.trim\(\) === originalPrompt\.trim\(\) \? "" : current/);
  assert.match(assistantSource, /clearQueuedFollowUp\(true\);\s*setActiveConversationId\(newConv\.id\);/);
  assert.match(assistantSource, /const handleSelectClarification = \(_messageId: string, answerText: string\): boolean =>/);
  assert.match(assistantSource, /\[autoSendPending, sending, stopping, recoveryBlocked/);
});

test("stopAndAsk auto-sends after terminal stop receipt and parks safely with new-chat CTA on unknown/stopping", async t => {
  type Node = { type: unknown; props: { children?: unknown[] } };
  type Ref = { current: unknown };
  type HooksState = { values: unknown[]; refs: Ref[]; callbacks: Array<{ fn: unknown; deps?: unknown[] }>; effectDeps: Array<unknown[] | undefined>; stateIndex: number; refIndex: number; callbackIndex: number; effectIndex: number; effects: Array<() => unknown> };
  type Post = { clientRequestId: string; message: string; conversationId?: string; extraInstructions?: string; promptPreset?: string; thinkingLevel?: string };
  let active: HooksState;
  const depsEqual = (prev: unknown[] | undefined, next: unknown[] | undefined) =>
    Boolean(prev && next && prev.length === next.length && prev.every((v, i) => Object.is(v, next[i])));
  const hooks = {
    useState(initial: unknown) {
      const current = active;
      const index = current.stateIndex++;
      if (!(index in current.values)) current.values[index] = typeof initial === "function" ? initial() : initial;
      return [current.values[index], (value: unknown) => {
        current.values[index] = typeof value === "function" ? value(current.values[index]) : value;
      }];
    },
    useRef(initial: unknown) { return active.refs[active.refIndex++] ??= { current: initial }; },
    useEffect(effect: () => unknown, deps?: unknown[]) {
      const current = active;
      const index = current.effectIndex++;
      const hasPrev = index in current.effectDeps;
      const prev = current.effectDeps[index];
      if (!hasPrev || !deps || !depsEqual(prev, deps)) {
        current.effectDeps[index] = deps;
        current.effects.push(effect);
      }
    },
    useCallback(fn: unknown, deps?: unknown[]) {
      const current = active;
      const index = current.callbackIndex++;
      const prev = current.callbacks[index];
      if (!prev || !deps || !depsEqual(prev.deps, deps)) {
        current.callbacks[index] = { fn, deps };
        return fn;
      }
      return prev.fn;
    },
  };
  const globals = globalThis as unknown as Record<string, unknown>;
  const saved = Object.fromEntries(["__stopAndAskHooks", "window", "sessionStorage", "localStorage", "fetch"].map(
    key => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
  ));
  globals.__stopAndAskHooks = hooks;
  globals.window = {
    setTimeout: (fn: () => void, ms?: number) => setTimeout(fn, ms && ms >= 400 ? 1 : ms),
    clearTimeout,
  };
  t.after(() => {
    for (const [key, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });

  const compiled = await build({
    entryPoints: ["app/ai-assistant-view.tsx"], bundle: true, write: false,
    platform: "node", format: "esm", jsx: "automatic", jsxImportSource: "fixture-stopask",
    plugins: [{ name: "stopask-leaves", setup(builder) {
      builder.onResolve({ filter: /^(react|fixture-stopask\/jsx-runtime)$/ },
        args => ({ path: args.path, namespace: "fixture" }));
      builder.onResolve({ filter: /^\.\/(ui\/searchable-select|ai-chat-workbench|ai-model-generation-fields)$/ },
        args => ({ path: args.path, namespace: "fixture" }));
      builder.onLoad({ filter: /.*/, namespace: "fixture" }, args => ({
        loader: "js",
        contents: args.path === "react" ? "export const {useState,useRef,useEffect,useCallback}=globalThis.__stopAndAskHooks;"
          : args.path === "fixture-stopask/jsx-runtime" ? "export const jsx=(type,props)=>({type,props}); export const jsxs=jsx; export const Fragment=Symbol.for('fragment');"
          : args.path.includes("searchable-select") ? 'export const SearchableSelect="Select";'
          : args.path.includes("workbench") ? 'export default "Workbench";' : 'export default "Generation";',
      }));
    } }],
  });
  const { default: View } = await import(
    `data:text/javascript;base64,${Buffer.from(compiled.outputFiles[0].text).toString("base64")}`
  ) as { default: (props: object) => Node };
  const workbenchOf = (tree: Node) => tree.props.children?.find(
    (node): node is { type: "Workbench"; props: AiWorkbenchProps } =>
      Boolean(node && typeof node === "object" && "type" in node && node.type === "Workbench"),
  )?.props;

  const email = "stopask@example.invalid";
  const recoveryKey = `teruisi.ai.pending.v1:${email}:sales`;

  async function mountScenario(
    cancelReceipt: object,
    pollReceipts: object[],
    options: { settingsEnabled?: boolean; initialConvSettings?: Record<string, string> } = {},
  ) {
    active = { values: [], refs: [], callbacks: [], effectDeps: [], stateIndex: 0, refIndex: 0, callbackIndex: 0, effectIndex: 0, effects: [] };
    const storage = new Map<string, string>();
    const localMap = new Map<string, string>(Object.entries(options.initialConvSettings ?? {}));
    const posts: Post[] = [];
    let pollList = pollReceipts;
    let pollIdx = 0;
    globals.sessionStorage = {
      setItem: (k: string, v: string) => storage.set(k, v),
      getItem: (k: string) => storage.get(k) ?? null,
      removeItem: (k: string) => storage.delete(k),
    };
    globals.localStorage = {
      setItem: (k: string, v: string) => localMap.set(k, v),
      getItem: (k: string) => localMap.get(k) ?? null,
      removeItem: (k: string) => localMap.delete(k),
    };
    globalThis.fetch = async (input, fetchOpts) => {
      const url = new URL(String(input), "https://fixture.invalid");
      if (url.pathname === "/api/ai/chat" && fetchOpts?.method === "POST") {
        const body = JSON.parse(String(fetchOpts.body)) as Post;
        posts.push(body);
        if (posts.length === 1) {
          return await new Promise<Response>((_resolve, reject) => {
            fetchOpts.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
          });
        }
        return Response.json({
          conversationId: body.conversationId || "new-conv",
          assistantMessageId: `reply-${posts.length}`,
          reply: `已回复：${body.message}`,
        });
      }
      if (url.pathname === "/api/ai/chat/cancel") {
        return Response.json({ ok: true, request: cancelReceipt });
      }
      if (url.pathname === "/api/ai/conversations") {
        return Response.json({ items: [{ id: "conv-1" }], models: [] });
      }
      if (url.pathname === "/api/ai/chat" && url.searchParams.has("clientRequestId")) {
        const next = pollList[Math.min(pollIdx, pollList.length - 1)] ?? { status: "unknown" };
        pollIdx += 1;
        return Response.json({ request: next });
      }
      if (url.pathname === "/api/ai/chat" && url.searchParams.has("conversationId")) {
        const cid = url.searchParams.get("conversationId")!;
        return Response.json({
          conversation: { id: cid },
          items: url.searchParams.has("messageId")
            ? [{ id: url.searchParams.get("messageId"), conversationId: cid }]
            : [],
        });
      }
      throw new Error(`Unexpected route ${url.pathname}`);
    };
    const currentUser = { email, displayName: "t", role: "analyst" as const, roleLabel: "analyst" };
    const render = () => {
      active.stateIndex = active.refIndex = active.callbackIndex = active.effectIndex = 0;
      active.effects = [];
      const ui = workbenchOf(View({
        currentUser,
        workspaceModule: "sales",
        ...(options.settingsEnabled ? { composerModeControl: "mode-switch" } : {}),
      }));
      for (const eff of active.effects) eff();
      return ui;
    };
    const renderReady = () => render()!;
    const until = async (pred: (ui: AiWorkbenchProps) => boolean) => {
      let last: AiWorkbenchProps | undefined;
      for (let i = 0; i < 150; i++) {
        const ui = render();
        last = ui;
        if (ui && pred(ui)) return ui;
        await wait(2);
      }
      throw new Error(`stopAndAsk fixture timed out (posts=${posts.length}, sending=${last?.sending}, stopping=${last?.stopping}, busy=${last?.busy}, blocked=${last?.recoveryBlocked}, parked=${last?.pendingStoppedAsk}, notice=${last?.notice})`);
    };
    const ready = await until(ui => !ui.busy);
    ready.onDraft("原问题");
    renderReady().onSend();
    await until(ui => ui.sending);
    return {
      posts,
      storage,
      render: renderReady,
      until,
      getPollCount: () => pollIdx,
      setPollReceipts: (next: object[]) => { pollList = next; pollIdx = 0; },
    };
  }

  // Branch A: stopping -> polled stopped -> auto-send replacement in same conversation
  const a = await mountScenario(
    { status: "stopping", cancelRequested: true, conversationId: "conv-1" },
    [
      { status: "stopping", cancelRequested: true, conversationId: "conv-1" },
      { status: "stopped", cancelRequested: true, conversationId: "conv-1" },
    ],
  );
  a.render().onStopAndAsk?.("改问新问题");
  const afterA = await a.until(() => a.posts.length === 2);
  assert.equal(a.getPollCount(), 2);
  assert.equal(a.posts[1].message, "改问新问题");
  assert.equal(a.posts[1].conversationId, "conv-1");
  assert.equal(afterA.recoveryBlocked, false);
  assert.equal(afterA.pendingStoppedAsk, "");

  // Branch A2: stopping -> polled succeeded with saved reply -> auto-send replacement
  const a2 = await mountScenario(
    { status: "stopping", cancelRequested: true, conversationId: "conv-1" },
    [{ status: "succeeded", conversationId: "conv-1", assistantMessageId: "saved-msg" }],
  );
  a2.render().onStopAndAsk?.("追问第二题");
  const afterA2 = await a2.until(() => a2.posts.length === 2);
  assert.equal(a2.posts[1].message, "追问第二题");
  assert.equal(a2.posts[1].conversationId, "conv-1");
  assert.equal(afterA2.recoveryBlocked, false);

  // Branch B: stopping stays stopping/unknown -> keep recoveryBlocked=true, park new question, allow send in new conversation
  const b = await mountScenario(
    { status: "stopping", cancelRequested: true, conversationId: "conv-1" },
    [{ status: "unknown", cancelRequested: true, conversationId: "conv-1" }],
  );
  const originalId = b.posts[0].clientRequestId;
  b.render().onStopAndAsk?.("新问题暂存");
  const parked = await b.until(ui => !ui.stopping && Boolean(ui.pendingStoppedAsk));
  assert.equal(b.posts.length, 1, "must NOT replay while original request is unknown");
  assert.equal(parked.recoveryBlocked, true, "must keep recoveryBlocked=true on original conversation");
  assert.equal(parked.pendingStoppedAsk, "新问题暂存");
  assert.equal(parked.draft, "", "must clear disabled textarea draft instead of locking text in grey input");
  assert.equal(b.storage.get(recoveryKey), originalId);

  parked.onSendPendingStoppedAskInNew?.();
  const afterNew = await b.until(() => b.posts.length === 2);
  assert.equal(b.posts[1].message, "新问题暂存");
  assert.equal(b.posts[1].conversationId, undefined, "new-chat CTA must start a brand-new conversation");
  assert.notEqual(b.posts[1].clientRequestId, originalId, "must use a fresh clientRequestId");
  assert.equal(afterNew.pendingStoppedAsk, "");

  // Branch B dismiss: clears pendingStoppedAsk while keeping recoveryBlocked=true
  const c = await mountScenario(
    { status: "unknown", cancelRequested: true, conversationId: "conv-1" },
    [],
  );
  c.render().onStopAndAsk?.("放弃的问题");
  const parkedC = await c.until(ui => !ui.stopping && ui.pendingStoppedAsk === "放弃的问题");
  parkedC.onDismissPendingStoppedAsk?.();
  const dismissedC = c.render();
  assert.equal(dismissedC.pendingStoppedAsk, "");
  assert.equal(dismissedC.recoveryBlocked, true);
  assert.equal(c.posts.length, 1);

  // [P1-1] Refresh recovery after pendingStoppedAsk: succeeded restores draft & clears amber bar
  const rOk = await mountScenario(
    { status: "unknown", cancelRequested: true, conversationId: "conv-1" },
    [{ status: "succeeded", conversationId: "conv-1", assistantMessageId: "saved-reply" }],
  );
  rOk.render().onStopAndAsk?.("恢复后保留的新问题");
  const parkedOk = await rOk.until(ui => !ui.stopping && ui.pendingStoppedAsk === "恢复后保留的新问题");
  parkedOk.onRefresh();
  const unlockedOk = await rOk.until(ui => !ui.busy && !ui.recoveryBlocked);
  assert.equal(unlockedOk.pendingStoppedAsk, "");
  assert.equal(unlockedOk.draft, "恢复后保留的新问题");
  assert.match(unlockedOk.notice, /暂存的新问题已退回输入框草稿/);

  // [P1-1] Refresh recovery after pendingStoppedAsk: terminal stopped restores draft & clears amber bar
  const rStop = await mountScenario(
    { status: "unknown", cancelRequested: true, conversationId: "conv-1" },
    [{ status: "stopped", cancelRequested: true, conversationId: "conv-1" }],
  );
  rStop.render().onStopAndAsk?.("停止后退回的新问题");
  const parkedStop = await rStop.until(ui => !ui.stopping && ui.pendingStoppedAsk === "停止后退回的新问题");
  parkedStop.onRefresh();
  const unlockedStop = await rStop.until(ui => !ui.busy && !ui.recoveryBlocked);
  assert.equal(unlockedStop.pendingStoppedAsk, "");
  assert.equal(unlockedStop.draft, "停止后退回的新问题");
  assert.match(unlockedStop.notice, /暂存的新问题已退回输入框草稿/);

  // [P1-2] settingsEnabled=true: sendPendingStoppedAskInNew must NOT leak old conversation chatSettings
  const oldSettingsKey = `teruisi.ai.settings.v1:${email}:sales:conv-1`;
  const s = await mountScenario(
    { status: "unknown", cancelRequested: true, conversationId: "conv-1" },
    [],
    {
      settingsEnabled: true,
      initialConvSettings: {
        [oldSettingsKey]: JSON.stringify({
          promptPreset: "concise",
          extraInstructions: "旧会话专属指令",
          thinkingLevel: "high",
        }),
      },
    },
  );
  s.render().onStopAndAsk?.("新会话干净问题");
  const parkedS = await s.until(ui => !ui.stopping && ui.pendingStoppedAsk === "新会话干净问题");
  parkedS.onSendPendingStoppedAskInNew?.();
  await s.until(() => s.posts.length === 2);
  assert.equal(s.posts[1].conversationId, undefined);
  assert.equal(s.posts[1].message, "新会话干净问题");
  assert.equal(s.posts[1].extraInstructions, undefined, "must not leak old conversation extraInstructions");
  assert.equal(s.posts[1].promptPreset, undefined, "must not leak old conversation promptPreset");
  assert.equal(s.posts[1].thinkingLevel, undefined, "must not leak old conversation thinkingLevel");

  // Workbench UI renders the amber bar and keeps the primary button enabled under recoveryBlocked
  const barHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        recoveryBlocked: true,
        pendingStoppedAsk: "帮我重算毛利率",
        onSendPendingStoppedAskInNew: () => {},
        onDismissPendingStoppedAsk: () => {},
      }),
    ),
  );
  assert.match(barHtml, /ai-pending-stopped-ask-bar/);
  assert.match(barHtml, /原回复结果待核实（已保留原请求号，不会重复扣费）。新问题已暂存：「帮我重算毛利率」/);
  assert.match(barHtml, /<button[^>]*class="ai-pending-stopped-ask-primary"[^>]*>在新对话发送<\/button>/);
  assert.doesNotMatch(barHtml, /<button[^>]*class="ai-pending-stopped-ask-primary"[^>]*disabled/);
  assert.match(barHtml, />放弃</);

  // [P2-1] + [P2-2] stopping sets textarea readOnly and updates stop-and-ask tooltip
  const stoppingReadOnlyHtml = renderToStaticMarkup(
    createElement(
      AiChatWorkbench,
      makeProps({
        sending: true,
        stopping: true,
        draft: "正在停止的新问题",
        onStopAndAsk: () => {},
      }),
    ),
  );
  const roTextarea = stoppingReadOnlyHtml.match(/<textarea[^>]*aria-label="输入 AI 问题"[^>]*>/);
  assert.ok(roTextarea, "textarea should render while stopping");
  assert.match(roTextarea[0], /\breadonly\b/i, "textarea must be readOnly while stopping");
  assert.match(stoppingReadOnlyHtml, /title="立即停止当前回复；确认停止后自动发送新问题，若结果待核实则安全暂存供一键新开对话发送"/);
});

test("ExecutionPopover flips dynamically with max-height fallback, streaming clarify hides raw JSON, and piFailureLabel covers new codes", () => {
  // Dynamic popover direction (368px upward-preference threshold)
  assert.equal(computeExecPopoverBelow(400, 420), false, "prefers opening upward when spaceAbove >= 368");
  assert.equal(computeExecPopoverBelow(368, 500), false, "stays upward at the 368px boundary");
  assert.equal(computeExecPopoverBelow(340, 400), true, "flips below in the 300-367px dead zone when below has more room");
  assert.equal(computeExecPopoverBelow(200, 150), false, "stays upward when below has even less room");

  // Dynamic max-height clamping
  assert.equal(computeExecPopoverMaxHeight(500), 360);
  assert.equal(computeExecPopoverMaxHeight(260), 248);
  assert.equal(computeExecPopoverMaxHeight(100), 150);

  const inlinePopHtml = renderToStaticMarkup(
    createElement(ExecutionPopover, {
      value: { durationMs: 1200, providerCalls: 1 },
      open: true,
      maxHeight: 248,
    }),
  );
  assert.match(inlinePopHtml, /style="max-height:248px"/);

  const css = readFileSync(join(process.cwd(), "app/ai-chat-workbench.css"), "utf8");
  assert.match(css, /\.ai-workbench-message-actions\s*\{[^}]*position:\s*relative;/);
  assert.match(css, /\.ai-exec-pop\s*\{[^}]*max-height:\s*min\(360px,\s*55vh\);[^}]*overflow-y:\s*auto;/);
  assert.match(css, /\.ai-workbench-compact\s+\.ai-exec-pop\s*\{[^}]*max-width:\s*calc\(100%\s*-\s*8px\);/);

  const workbenchSrc = readFileSync(join(process.cwd(), "app/ai-chat-workbench.tsx"), "utf8");
  assert.doesNotMatch(workbenchSrc, /below=\{messageIdx\s*<=\s*1\}/);
  assert.match(workbenchSrc, /below=\{openExecBelow\}/);
  assert.match(workbenchSrc, /maxHeight=\{openExecMaxHeight\}/);

  // Streaming clarify code fence hidden during partial or waiting render
  const clarifyReply = '先确认查询范围：\n\n```clarify\n{"question":"看哪个平台？","options":[{"label":"京东"},{"label":"天猫"}]}\n```';
  const partialHtml = renderToStaticMarkup(createElement(AiMarkdown, { content: clarifyReply, partial: true }));
  assert.match(partialHtml, /正在整理确认选项…/);
  assert.doesNotMatch(partialHtml, /复制代码/);
  assert.doesNotMatch(partialHtml, /"question"/);

  const waitingHtml = renderToStaticMarkup(
    createElement(AiMarkdown, { content: clarifyReply, partial: false, analysis: { waiting: true } }),
  );
  assert.match(waitingHtml, /正在整理确认选项…/);
  assert.doesNotMatch(waitingHtml, /复制代码/);
  assert.doesNotMatch(waitingHtml, /"question"/);

  // Pi failure labels
  assert.equal(
    piFailureLabel("pi_state_poll_transient"),
    "状态轮询连续瞬断，结果待核实。请稍候刷新确认，不要重复提交。",
  );
  assert.equal(
    piFailureLabel("pi_runner_unknown"),
    "执行器响应校验异常，结果待核实。请保留原任务并联系管理员核查。",
  );
});

test("artifact-format maps tool names, Chinese headers, cents-to-yuan/rates safely, row summaries, and canvas payload", () => {
  assert.equal(formatArtifactToolTitle("get_sales_summary", "get_sales_summary"), "销售经营汇总");
  assert.equal(formatArtifactToolTitle("get_sales_summary", ""), "销售经营汇总");
  assert.equal(formatArtifactToolTitle("get_sales_summary", "昨日销售汇总"), "昨日销售汇总");
  assert.equal(formatArtifactToolTitle("get_inventory_age", "get_inventory_age"), "库龄明细");
  assert.equal(formatArtifactToolTitle("get_inventory_health", "get_inventory_health"), "库存健康诊断");
  assert.equal(formatArtifactToolTitle("get_inventory_page_data", "get_inventory_page_data"), "库存明细");
  assert.equal(formatArtifactToolTitle("list_replenishment_plans", "list_replenishment_plans"), "备货计划列表");
  assert.equal(formatArtifactToolTitle("get_netshop_performance", "get_netshop_performance"), "网店经营表现");
  assert.equal(formatArtifactToolTitle("get_netshop_page_data", "get_netshop_page_data"), "网店数据明细");
  assert.equal(formatArtifactToolTitle("get_netshop_product_insights", "get_netshop_product_insights"), "网店商品洞察");
  assert.equal(formatArtifactToolTitle("get_netshop_promotion_insights", "get_netshop_promotion_insights"), "网店推广洞察");
  assert.equal(formatArtifactToolTitle("get_netshop_erp_comparison", "get_netshop_erp_comparison"), "网店与 ERP 对账");
  assert.equal(formatArtifactToolTitle("get_finance_page_data", "get_finance_page_data"), "财务数据明细");
  assert.equal(formatArtifactToolTitle("get_sales_subdivision_analysis", "get_sales_subdivision_analysis"), "品类细分销售分析");
  assert.equal(formatArtifactToolTitle("get_market_top_ranking_items", "get_market_top_ranking_items"), "市场热销榜单");
  assert.equal(formatArtifactToolTitle("get_market_brand_analysis", "get_market_brand_analysis"), "市场品牌分析");
  assert.equal(formatArtifactToolTitle("get_market_price_band_analysis", "get_market_price_band_analysis"), "市场价格带分析");
  assert.equal(formatArtifactToolTitle("run_analysis_plan", "run_analysis_plan"), "分析计划结果");
  assert.equal(formatArtifactToolTitle("run_pandas_analysis", "run_pandas_analysis"), "数据分析结果");
  assert.equal(formatArtifactToolTitle("回复表格", "回复表格"), "回复表格");
  assert.equal(formatArtifactToolTitle("get_sales_summary", "get_sales_shop_detail"), "店铺销售明细");

  assert.equal(formatArtifactColumnHeader("date"), "日期");
  assert.equal(formatArtifactColumnHeader("grossSalesCents"), "正向销售额（元）");
  assert.equal(formatArtifactColumnHeader("netSalesCents"), "净销售额（元）");
  assert.equal(formatArtifactColumnHeader("netSalesExcludingAccessoriesCents"), "剔除配件净销售额（元）");
  assert.equal(formatArtifactColumnHeader("costAmountCents"), "成本额（元）");
  assert.equal(formatArtifactColumnHeader("grossProfitCents"), "毛利额（元）");
  assert.equal(formatArtifactColumnHeader("bigGrossProfitCents"), "大毛利额（元）");
  assert.equal(formatArtifactColumnHeader("averageOrderValueCents"), "客单价（元）");
  assert.equal(formatArtifactColumnHeader("lineCount"), "明细行数");
  assert.equal(formatArtifactColumnHeader("positiveQuantity"), "正向销量");
  assert.equal(formatArtifactColumnHeader("returnQuantity"), "退货数");
  assert.equal(formatArtifactColumnHeader("productCount"), "货品数");
  assert.equal(formatArtifactColumnHeader("grossMarginRate"), "大毛利率（%）");
  assert.equal(formatArtifactColumnHeader("refundRate"), "退货率（%）");
  assert.equal(formatArtifactColumnHeader("cvr"), "转化率（%）");
  assert.equal(formatArtifactColumnHeader("shareRate"), "占比（%）");
  assert.equal(formatArtifactColumnHeader("itemRate"), "款数占比（%）");
  assert.equal(formatArtifactColumnHeader("quantityRate"), "数量占比（%）");
  assert.equal(formatArtifactColumnHeader("valueRate"), "货值占比（%）");
  assert.equal(formatArtifactColumnHeader("customRate"), "customRate（%）");
  assert.equal(formatArtifactColumnHeader("毛利率_rate"), "毛利率（%）");
  assert.equal(formatArtifactColumnHeader("毛利率Rate"), "毛利率（%）");
  assert.equal(formatArtifactColumnHeader("discountPct"), "discount（%）");
  assert.equal(formatArtifactColumnHeader("discount_pct"), "discount（%）");
  assert.equal(formatArtifactColumnHeader("毛利率（%）_rate"), "毛利率（%）");
  assert.equal(formatArtifactColumnHeader("yearOverYearRate"), "同比（%）");
  assert.equal(formatArtifactColumnHeader("salesYearOverYearRate"), "同比（%）");
  assert.equal(formatArtifactColumnHeader("weekOverWeekRate"), "环比（%）");
  assert.equal(formatArtifactColumnHeader("monthOverMonthRate"), "环比（%）");
  assert.equal(formatArtifactColumnHeader("customFeeCents"), "customFee（元）");
  assert.equal(formatArtifactColumnHeader("express_fee_cents"), "express_fee（元）");
  assert.equal(formatArtifactColumnHeader("净销售额_cents"), "净销售额（元）");
  assert.equal(formatArtifactColumnHeader("净销售额（元）_cents"), "净销售额（元）");
  assert.equal(formatArtifactColumnHeader("净销售额（元）"), "净销售额（元）");
  assert.equal(formatArtifactColumnHeader("percent"), "percent");

  assert.equal(isCentsColumn("grossSalesCents"), true);
  assert.equal(isCentsColumn("net_sales_cents"), true);
  assert.equal(isCentsColumn("net_sales_CENTS"), true);
  assert.equal(isCentsColumn("净销售额_cents"), true);
  assert.equal(isCentsColumn("percent"), false);
  assert.equal(isCentsColumn("grossMarginPercent"), false);
  assert.equal(isCentsColumn("recents"), false);
  assert.equal(isCentsColumn("cents"), false);
  assert.equal(isCentsColumn(null as unknown as string), false);

  assert.equal(isRateColumn("cvr"), true);
  assert.equal(isRateColumn("CVR"), true);
  assert.equal(isRateColumn("grossMarginRate"), true);
  assert.equal(isRateColumn("share_rate"), true);
  assert.equal(isRateColumn("accurate"), false);
  assert.equal(isRateColumn("corporate"), false);
  assert.equal(isRateColumn("separate"), false);
  assert.equal(isRateColumn("grossMarginPct"), false);
  assert.equal(isPctColumn("grossMarginPct"), true);
  assert.equal(isPctColumn("discount_pct"), true);
  assert.equal(isPctColumn("cvr"), false);
  assert.equal(isRateOrPctColumn("cvr"), true);
  assert.equal(isRateOrPctColumn(undefined as unknown as string), false);

  assert.equal(isIdentifierColumn("skuId"), true);
  assert.equal(isIdentifierColumn("specCode"), true);
  assert.equal(isIdentifierColumn("sku_id"), true);
  assert.equal(isIdentifierColumn("id"), true);
  assert.equal(isIdentifierColumn("SKU"), true);
  assert.equal(isIdentifierColumn("amountPaid"), false);
  assert.equal(isIdentifierColumn("cpcBid"), false);
  assert.equal(isIdentifierColumn(123 as unknown as string), false);

  assert.equal(normalizeArtifactNumericCell("netSalesCents", 32632398), 326323.98);
  assert.equal(normalizeArtifactNumericCell("净销售额_cents", 32632398), 326323.98);
  assert.equal(normalizeArtifactNumericCell("grossMarginRate", 0.466), 46.6);
  assert.equal(normalizeArtifactNumericCell("shareRate", 0.0042), 0.42);
  assert.equal(normalizeArtifactNumericCell("cvr", 0.05), 5);
  assert.equal(normalizeArtifactNumericCell("yearOverYearRate", 1.8), 180);
  assert.equal(normalizeArtifactNumericCell("grossMarginPct", 12.345), 12.35);
  assert.equal(normalizeArtifactNumericCell("percent", 42.5), 42.5);

  assert.equal(formatArtifactDisplayCell("netSalesCents", 32632398), "326,323.98");
  assert.equal(formatArtifactDisplayCell("grossSalesCents", 41348268), "413,482.68");
  assert.equal(formatArtifactDisplayCell("percent", 42.5), "42.5");
  assert.equal(formatArtifactDisplayCell("grossMarginRate", 0.3512), "35.12%");
  assert.equal(formatArtifactDisplayCell("grossMarginRate", 0.466), "46.60%");
  assert.equal(formatArtifactDisplayCell("shareRate", 0.0042), "0.42%");
  assert.equal(formatArtifactDisplayCell("cvr", 0.05), "5.00%");
  assert.equal(formatArtifactDisplayCell("yearOverYearRate", 1.8), "180.00%");
  assert.equal(formatArtifactDisplayCell("grossMarginPct", 12.3), "12.30%");
  assert.equal(formatArtifactDisplayCell("skuId", 100012345), "100012345");
  assert.equal(formatArtifactDisplayCell("amountPaid", 1234), "1,234");
  assert.equal(formatArtifactDisplayCell("cpcBid", 1234), "1,234");
  assert.equal(formatArtifactDisplayCell("orderCount", 1234), "1,234");
  assert.equal(formatArtifactDisplayCell("netSalesCents", Number.NaN), "—");
  assert.equal(formatArtifactDisplayCell("orderCount", Number.POSITIVE_INFINITY), "—");
  assert.equal(formatArtifactDisplayCell("date", null), "—");
  assert.equal(formatArtifactDisplayCell("date", ""), "—");
  assert.equal(formatArtifactDisplayCell("flag", true), "是");
  assert.equal(formatArtifactDisplayCell("flag", false), "否");

  assert.equal(
    formatArtifactRowSummary({ rows: [{}], rowCount: 1, truncated: true }),
    "展示 1 行 · 部分字段或后续结果已截断",
  );
  assert.equal(
    formatArtifactRowSummary({ rows: Array.from({ length: 10 }, () => ({})), rowCount: 10, truncated: true }),
    "展示 10 行 · 部分字段或后续结果已截断",
  );
  assert.equal(
    formatArtifactRowSummary({ rows: [], rowCount: 0, truncated: true }),
    "共 0 行 · 结果已截断",
  );
  assert.equal(
    formatArtifactRowSummary({ rows: [], rowCount: 5, truncated: true }),
    "展示 0/5 行 · 已截断",
  );
  assert.equal(
    formatArtifactRowSummary({ rows: [{}], rowCount: 10, truncated: true }),
    "展示 1/10 行 · 已截断",
  );
  assert.equal(
    formatArtifactRowSummary({ rows: [{}, {}], rowCount: 2, truncated: false }),
    "共 2 行",
  );

  const rawArtifact = {
    id: "art-1",
    kind: "table" as const,
    title: "get_sales_summary",
    sourceTool: "get_sales_summary",
    columns: ["date", "grossSalesCents", "netSalesCents", "净销售额_cents", "grossMarginRate", "cvr", "percent", "skuId"],
    rows: [["2026-12-28", 41348268, 32632398, 32632398, 0.466, 0.05, 78.9, 100012345]],
    rowCount: 1,
    truncated: true,
    fileName: "sales.csv",
    mimeType: "text/csv; charset=utf-8" as const,
    contentDigest: "sha256:abc",
    downloadUrl: "/api/ai/artifacts/art-1?sig=keep-me",
    createdAt: "2026-12-29T00:00:00Z",
  };
  const presented = presentArtifactForCanvas(rawArtifact);
  assert.equal(presented.title, "销售经营汇总");
  assert.deepEqual(presented.columns, ["日期", "正向销售额（元）", "净销售额（元）", "净销售额（元）", "大毛利率（%）", "转化率（%）", "percent", "SKU"]);
  assert.deepEqual(presented.rows, [["2026-12-28", 413482.68, 326323.98, 326323.98, 46.6, 5, 78.9, 100012345]]);
  assert.equal(presented.downloadUrl, rawArtifact.downloadUrl);
  assert.equal(presented.fileName, rawArtifact.fileName);
  assert.equal(presented.id, rawArtifact.id);
  assert.equal(presented.contentDigest, rawArtifact.contentDigest);
});

test("AiMessageArtifacts defaults to collapsed details with Chinese headers/yuan values and AiArtifactCanvas uses friendly summary and pct formatting", () => {
  const artifact = {
    id: "art-sales-1",
    kind: "table" as const,
    title: "get_sales_summary",
    sourceTool: "get_sales_summary",
    columns: ["date", "grossSalesCents", "netSalesCents", "netSalesExcludingAccessoriesCents", "costAmountCents", "grossProfitCents", "bigGrossProfitCents", "cvr"],
    rows: [["2026-12-28", 41348268, 32632398, 32632350, 18000000, 14632398, 15000000, 0.05]],
    rowCount: 1,
    truncated: true,
    fileName: "sales-summary.csv",
    mimeType: "text/csv; charset=utf-8" as const,
    contentDigest: "sha256:xyz",
    downloadUrl: "/api/ai/artifacts/art-sales-1?sig=1",
    createdAt: "2026-12-29T00:00:00Z",
  };
  const html = renderToStaticMarkup(
    createElement(AiMessageArtifacts, {
      artifacts: [artifact],
      onOpenCanvas: () => {},
    }),
  );
  const detailsTag = html.match(/<details[^>]*class="ai-artifact-card ai-artifact-fold"[^>]*>/);
  assert.ok(detailsTag, "should render a collapsed <details> card");
  assert.doesNotMatch(detailsTag[0], /\bopen(?:=|(?:\s|>))/i, "artifact <details> must be collapsed by default");
  assert.match(html, /class="ai-artifact-fold-title-text">附带原始数据表 · 销售经营汇总 · 展示 1 行 · 部分字段或后续结果已截断<\/span>/);
  assert.match(html, />图表\/画布</);
  assert.match(html, /href="\/api\/ai\/artifacts\/art-sales-1\?sig=1"/);
  assert.match(html, />下载 CSV</);
  assert.doesNotMatch(html, /get_sales_summary/);
  assert.doesNotMatch(html, /grossSalesCents|netSalesCents|costAmountCents|grossProfitCents|bigGrossProfitCents/);
  assert.doesNotMatch(html, /41348268|32632398/);
  assert.match(html, /正向销售额（元）/);
  assert.match(html, />毛利额（元）</);
  assert.match(html, />大毛利额（元）</);
  assert.match(html, />转化率（%）</);
  assert.match(html, /413,482\.68/);
  assert.match(html, /326,323\.98/);
  assert.match(html, /326,323\.50/);
  assert.match(html, /5\.00%/);

  // Guard against double-division on Chinese *_cents columns and double-x100 on normalized （%） columns
  const chineseCentsPresented = presentArtifactForCanvas({
    id: "art-zh-cents",
    title: "get_sales_summary",
    sourceTool: "get_sales_summary",
    columns: ["date", "净销售额_cents", "grossMarginRate", "cvr"],
    rows: [["2026-12-28", 32632398, 0.466, 0.05]],
    rowCount: 1,
    truncated: false,
  });
  assert.equal(chineseCentsPresented.columns[1], "净销售额（元）");
  assert.equal(
    formatCanvasTableCell(chineseCentsPresented.columns[1], chineseCentsPresented.columns[1], chineseCentsPresented.rows[0][1]),
    "326,323.98",
  );
  assert.equal(
    formatCanvasTableCell(chineseCentsPresented.columns[2], chineseCentsPresented.columns[2], chineseCentsPresented.rows[0][2]),
    "46.60%",
  );
  assert.equal(
    formatCanvasTableCell(chineseCentsPresented.columns[3], chineseCentsPresented.columns[3], chineseCentsPresented.rows[0][3]),
    "5.00%",
  );

  // Guard against double-x100 on unmapped *Rate and Chinese *_rate columns, and ensure donut is disabled
  const unmappedRatePresented = presentArtifactForCanvas({
    id: "art-unmapped-rate",
    title: "get_sales_summary",
    sourceTool: "get_sales_summary",
    columns: ["date", "customRate", "毛利率_rate"],
    rows: [["2026-12-28", 0.25, 0.25]],
    rowCount: 1,
    truncated: false,
    fileName: "rates.csv",
    downloadUrl: "/api/ai/artifacts/art-unmapped-rate?sig=1",
  });
  assert.deepEqual(unmappedRatePresented.columns, ["日期", "customRate（%）", "毛利率（%）"]);
  assert.equal(
    formatCanvasTableCell(unmappedRatePresented.columns[1], unmappedRatePresented.columns[1], unmappedRatePresented.rows[0][1]),
    "25.00%",
  );
  assert.equal(
    formatCanvasTableCell(unmappedRatePresented.columns[2], unmappedRatePresented.columns[2], unmappedRatePresented.rows[0][2]),
    "25.00%",
  );
  const unmappedRateChartHtml = renderToStaticMarkup(
    createElement(AiArtifactCanvas, {
      payload: { kind: "table", artifact: unmappedRatePresented },
      onClose: () => {},
    }),
  );
  assert.match(unmappedRateChartHtml, /customRate（%）/);
  assert.match(unmappedRateChartHtml, /25\.00%/);
  assert.doesNotMatch(unmappedRateChartHtml, /2,500\.00%|2500\.00%/);
  assert.match(unmappedRateChartHtml, /<button[^>]*role="tab"[^>]*disabled=""[^>]*>占比分布<\/button>/);

  // Bar chart axis also displays % when the selected metric column is （%）
  const rateChartHtml = renderToStaticMarkup(
    createElement(AiArtifactCanvas, {
      payload: {
        kind: "table",
        artifact: presentArtifactForCanvas({
          id: "art-rate-chart",
          title: "get_sales_summary",
          sourceTool: "get_sales_summary",
          columns: ["date", "cvr"],
          rows: [["2026-12-28", 0.05]],
          rowCount: 1,
          truncated: false,
          fileName: "cvr.csv",
          downloadUrl: "/api/ai/artifacts/art-rate-chart?sig=1",
        }),
      },
      onClose: () => {},
    }),
  );
  assert.match(rateChartHtml, /5\.00%/);
  assert.doesNotMatch(rateChartHtml, />0\.05</);

  const canvasArtifact = presentArtifactForCanvas(artifact);
  const canvasHtml = renderToStaticMarkup(
    createElement(AiArtifactCanvas, {
      payload: { kind: "table", artifact: canvasArtifact },
      onClose: () => {},
    }),
  );
  assert.doesNotMatch(canvasHtml, /get_sales_summary/);
  assert.doesNotMatch(canvasHtml, /展示 1\/1 行 · 已截断/);
  assert.doesNotMatch(canvasHtml, /已展示全部 1 行/);
  assert.match(canvasHtml, /销售经营汇总/);
  assert.match(canvasHtml, /展示 1 行 · 部分字段或后续结果已截断/);
  assert.match(canvasHtml, /41\.35万/);

  // Non-chartable artifact renders detail table directly with friendly tool title and row summary
  const textOnlyCanvasHtml = renderToStaticMarkup(
    createElement(AiArtifactCanvas, {
      payload: {
        kind: "table",
        artifact: presentArtifactForCanvas({
          id: "art-text-1",
          title: "get_sales_summary",
          sourceTool: "get_sales_summary",
          columns: ["date", "shopName"],
          rows: [["2026-12-28", "官方旗舰店"]],
          rowCount: 1,
          truncated: true,
          fileName: "shops.csv",
          downloadUrl: "/api/ai/artifacts/art-text-1?sig=1",
        }),
      },
      onClose: () => {},
    }),
  );
  assert.doesNotMatch(textOnlyCanvasHtml, /get_sales_summary/);
  assert.doesNotMatch(textOnlyCanvasHtml, /展示 1\/1 行 · 已截断/);
  assert.match(textOnlyCanvasHtml, /来源工具：销售经营汇总 · 展示 1 行 · 部分字段或后续结果已截断/);
  assert.match(textOnlyCanvasHtml, /官方旗舰店/);
});

test("shouldReleasePendingAiChatRequest releases pre-connect DNS errors only, and real hook restores draft without locking", async t => {
  assert.equal(shouldReleasePendingAiChatRequest("provider_dns_unavailable"), true);
  assert.equal(shouldReleasePendingAiChatRequest("provider_dns_timeout"), true);
  assert.equal(shouldReleasePendingAiChatRequest("provider_timeout"), false);
  assert.equal(shouldReleasePendingAiChatRequest("provider_unavailable"), false);
  assert.equal(shouldReleasePendingAiChatRequest("ai_chat_result_unknown"), false);

  type HookNode = { type: unknown; props: { children?: unknown[] } };
  type Ref = { current: unknown };
  type HookState = {
    values: unknown[];
    refs: Ref[];
    callbacks: Array<{ fn: unknown; deps?: unknown[] }>;
    effectDeps: Array<unknown[] | undefined>;
    stateIndex: number;
    refIndex: number;
    callbackIndex: number;
    effectIndex: number;
    effects: Array<() => unknown>;
  };
  let active: HookState;
  const depsEqual = (prev?: unknown[], next?: unknown[]) =>
    Boolean(prev && next && prev.length === next.length && prev.every((v, i) => Object.is(v, next[i])));
  const hooks = {
    useState(initial: unknown) {
      const current = active;
      const index = current.stateIndex++;
      if (!(index in current.values)) current.values[index] = typeof initial === "function" ? initial() : initial;
      return [current.values[index], (value: unknown) => {
        current.values[index] = typeof value === "function" ? value(current.values[index]) : value;
      }];
    },
    useRef(initial: unknown) { return active.refs[active.refIndex++] ??= { current: initial }; },
    useEffect(effect: () => unknown, deps?: unknown[]) {
      const current = active;
      const index = current.effectIndex++;
      const hasPrev = index in current.effectDeps;
      const prev = current.effectDeps[index];
      if (!hasPrev || !deps || !depsEqual(prev, deps)) {
        current.effectDeps[index] = deps;
        current.effects.push(effect);
      }
    },
    useCallback(fn: unknown, deps?: unknown[]) {
      const current = active;
      const index = current.callbackIndex++;
      const prev = current.callbacks[index];
      if (!prev || !deps || !depsEqual(prev.deps, deps)) {
        current.callbacks[index] = { fn, deps };
        return fn;
      }
      return prev.fn;
    },
  };
  const globals = globalThis as unknown as Record<string, unknown>;
  const saved = Object.fromEntries(["__dnsReleaseHooks", "window", "sessionStorage", "localStorage", "fetch"].map(
    key => [key, Object.getOwnPropertyDescriptor(globalThis, key)],
  ));
  globals.__dnsReleaseHooks = hooks;
  globals.window = { setTimeout, clearTimeout };
  t.after(() => {
    for (const [key, descriptor] of Object.entries(saved)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globals[key];
    }
  });

  const compiled = await build({
    entryPoints: ["app/ai-assistant-view.tsx"], bundle: true, write: false,
    platform: "node", format: "esm", jsx: "automatic", jsxImportSource: "fixture-dns",
    plugins: [{ name: "dns-leaves", setup(builder) {
      builder.onResolve({ filter: /^(react|fixture-dns\/jsx-runtime)$/ },
        args => ({ path: args.path, namespace: "fixture" }));
      builder.onResolve({ filter: /^\.\/(ui\/searchable-select|ai-chat-workbench|ai-model-generation-fields)$/ },
        args => ({ path: args.path, namespace: "fixture" }));
      builder.onLoad({ filter: /.*/, namespace: "fixture" }, args => ({
        loader: "js",
        contents: args.path === "react" ? "export const {useState,useRef,useEffect,useCallback}=globalThis.__dnsReleaseHooks;"
          : args.path === "fixture-dns/jsx-runtime" ? "export const jsx=(type,props)=>({type,props}); export const jsxs=jsx; export const Fragment=Symbol.for('fragment');"
          : args.path.includes("searchable-select") ? 'export const SearchableSelect="Select";'
          : args.path.includes("workbench") ? 'export default "Workbench";' : 'export default "Generation";',
      }));
    } }],
  });
  const { default: View } = await import(
    `data:text/javascript;base64,${Buffer.from(compiled.outputFiles[0].text).toString("base64")}`
  ) as { default: (props: object) => HookNode };
  const workbenchOf = (tree: HookNode) => tree.props.children?.find(
    (node): node is { type: "Workbench"; props: AiWorkbenchProps } =>
      Boolean(node && typeof node === "object" && "type" in node && node.type === "Workbench"),
  )?.props;

  const email = "dns-check@example.invalid";
  const recoveryKey = `teruisi.ai.pending.v1:${email}:sales`;

  async function runDnsScenario(code: "provider_dns_unavailable" | "provider_dns_timeout", withPartialDelta = false) {
    active = { values: [], refs: [], callbacks: [], effectDeps: [], stateIndex: 0, refIndex: 0, callbackIndex: 0, effectIndex: 0, effects: [] };
    const storage = new Map<string, string>();
    const localMap = new Map<string, string>();
    globals.sessionStorage = {
      setItem: (k: string, v: string) => storage.set(k, v),
      getItem: (k: string) => storage.get(k) ?? null,
      removeItem: (k: string) => storage.delete(k),
    };
    globals.localStorage = {
      setItem: (k: string, v: string) => localMap.set(k, v),
      getItem: (k: string) => localMap.get(k) ?? null,
      removeItem: (k: string) => localMap.delete(k),
    };
    globalThis.fetch = async (input, fetchOpts) => {
      const url = new URL(String(input), "https://fixture.invalid");
      if (url.pathname === "/api/ai/chat" && fetchOpts?.method === "POST") {
        const events = withPartialDelta
          ? [
              `id: 1\nevent: delta\ndata: ${JSON.stringify({ content: "已收到片段" })}\n\n`,
              `id: 2\nevent: failure\ndata: ${JSON.stringify({ code, error: "DNS 解析暂时不可用，请重试" })}\n\n`,
            ].join("")
          : `id: 1\nevent: failure\ndata: ${JSON.stringify({ code, error: "DNS 解析暂时不可用，请重试" })}\n\n`;
        return new Response(events, { headers: { "content-type": "text/event-stream" } });
      }
      if (url.pathname === "/api/ai/conversations") {
        return Response.json({ items: [], models: [] });
      }
      throw new Error(`Unexpected route ${url.pathname}`);
    };
    const currentUser = { email, displayName: "t", role: "analyst" as const, roleLabel: "analyst" };
    const render = () => {
      active.stateIndex = active.refIndex = active.callbackIndex = active.effectIndex = 0;
      active.effects = [];
      const ui = workbenchOf(View({ currentUser, workspaceModule: "sales" }));
      for (const eff of active.effects) eff();
      return ui;
    };
    const until = async (pred: (ui: AiWorkbenchProps) => boolean) => {
      let last: AiWorkbenchProps | undefined;
      for (let i = 0; i < 150; i++) {
        const ui = render();
        last = ui;
        if (ui && pred(ui)) return ui;
        await wait(2);
      }
      throw new Error(`DNS fixture timed out for ${code} (sending=${last?.sending}, busy=${last?.busy}, blocked=${last?.recoveryBlocked}, error=${last?.error}, notice=${last?.notice}, draft=${last?.draft})`);
    };
    const ready = await until(ui => !ui.busy);
    ready.onDraft("昨天卖了多少");
    render()!.onSend();
    const after = await until(ui => !ui.sending && ui.error.includes("DNS"));
    return { after, storage };
  }

  for (const code of ["provider_dns_unavailable", "provider_dns_timeout"] as const) {
    const { after, storage } = await runDnsScenario(code);
    assert.equal(after.recoveryBlocked, false, `${code} must NOT lock composer`);
    assert.equal(after.liveAnswer, null, `${code} with empty content must clear liveAnswer`);
    assert.equal(after.draft, "昨天卖了多少", `${code} must restore original draft to input`);
    assert.equal(storage.has(recoveryKey), false, `${code} must clear pending recovery key`);
  }

  const partial = await runDnsScenario("provider_dns_unavailable", true);
  assert.equal(partial.after.recoveryBlocked, false);
  assert.equal(partial.after.liveAnswer?.incomplete, false);
  assert.equal(partial.after.liveAnswer?.stage, "本次回复未保存，可直接重试");
  assert.equal(partial.after.draft, "昨天卖了多少");
});
