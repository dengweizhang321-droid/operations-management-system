import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import AiChatWorkbench, {
  AiChatClarificationCard,
  ExecutionPopover,
  ToolStepsTimeline,
  type AiWorkbenchProps,
} from "../app/ai-chat-workbench";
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
