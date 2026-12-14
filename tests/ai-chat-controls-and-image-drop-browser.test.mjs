import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { build } from "esbuild";
import { browserPath } from "./ai-browser-path.mjs";
import { chromium } from "playwright-core";

function createFixtureServer() {
  const models = [
    { id: "m-sonnet", name: "Sonnet 5.5", protocol: "anthropic", modelType: "vision", modelName: "claude-sonnet-5.5", isDefault: true, supportedThinkingLevels: ["off", "low", "medium", "high"] },
    { id: "m-gpt", name: "GPT-5 Vision", protocol: "openai_compatible", modelType: "vision", modelName: "gpt-5", isDefault: false, supportedThinkingLevels: ["low", "high", "xhigh"] },
    { id: "m-plain", name: "Plain Text", protocol: "openai_compatible", modelType: "text", modelName: "plain-text", isDefault: false, supportedThinkingLevels: [] },
  ];
  const now = new Date().toISOString();
  const f = (window.testFixture = {
    chatPosts: [],
    convPatches: [],
    convDeletes: [],
    piFiles: [],
    piMessages: [],
    piControls: [],
    workspaceGets: 0,
    openedViews: [],
    conversations: [
      { id: "c1", title: "直饮机数据分析", modelId: "m-sonnet", createdBy: "qa@example.invalid", createdAt: now, updatedAt: now, workspaceModule: "ai" },
      { id: "c2", title: "毛利率复盘", modelId: "m-gpt", createdBy: "qa@example.invalid", createdAt: now, updatedAt: now, workspaceModule: "ai" },
    ],
    messagesByConv: {
      c1: [
        { id: "u1", conversationId: "c1", role: "user", content: "初始问题", messageKind: "message", createdAt: now, artifacts: [], contentBytes: 12, contentTruncated: false, execution: {} },
        { id: "a1", conversationId: "c1", role: "assistant", content: "初始回复内容", messageKind: "message", createdAt: now, artifacts: [], contentBytes: 18, contentTruncated: false, execution: { durationMs: 1200, providerCalls: 1, toolCalls: 0, stopReason: "end_turn", guidance: { version: 5, digest: "d", rules: [{ id: "r1", name: "销售大毛口径" }] }, skills: { version: 2, digest: "s", skills: [] }, conversationSettings: { thinkingLevel: "high", effectiveThinkingLevel: "medium", promptPreset: "general", extraInstructions: false } } },
      ],
      c2: [],
    },
    piMode: "execute",
    piThinking: "medium",
    piSession: { id: "pi-1", title: "Agent 综合测试会话", status: "idle", latestOperationStatus: "succeeded", epoch: 1, generation: 1, scope: null, updatedAt: now },
    piUploadedFiles: [],
    piEvents: [
      { eventSeq: 1, operationId: "op-1", type: "user_message", data: { text: "测试 Agent 任务" }, createdAt: now },
      { eventSeq: 2, operationId: "op-1", type: "assistant_message", data: { text: "Agent 初始回复" }, createdAt: now },
    ],
  });

  window.confirm = () => true;
  let seq = 100;
  const json = (data, status = 200) => new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "x-ai-revision": "1" },
  });

  window.fetch = async (input, init = {}) => {
    const raw = typeof input === "string" ? input : input.url;
    const url = new URL(raw.startsWith("/") ? `https://qa.invalid${raw}` : raw);
    const p = url.pathname;
    const method = (init.method || "GET").toUpperCase();
    const body = init.body ? JSON.parse(String(init.body)) : null;

    if (p === "/api/ai/conversations" && method === "GET") {
      return json({ items: f.conversations, models, skills: [{id:"sales",name:"销售复盘"}], pagination: { page: 1, pageSize: 30, total: f.conversations.length, returned: f.conversations.length, truncated: false, hasMore: false } });
    }
    if (p === "/api/ai/conversations" && method === "PATCH") {
      f.convPatches.push(body);
      const item = f.conversations.find((c) => c.id === body.conversationId) || f.conversations[0];
      if (body.modelId) item.modelId = body.modelId;
      return json({ item });
    }
    if (p === "/api/ai/conversations" && method === "DELETE") {
      const id = url.searchParams.get("id");
      f.convDeletes.push(id);
      f.conversations = f.conversations.filter((c) => c.id !== id);
      return json({ ok: true, deleted: true });
    }
    if (p === "/api/ai/chat" && method === "GET") {
      const cid = url.searchParams.get("conversationId") || "";
      const conv = f.conversations.find((c) => c.id === cid) || f.conversations[0];
      const items = f.messagesByConv[cid] || [];
      return json({ items, conversation: conv, pagination: { pageSize: 30, total: items.length, returned: items.length, truncated: false, hasMore: false, nextBefore: null } });
    }
    if (p === "/api/ai/chat" && method === "POST") {
      f.chatPosts.push(body);
      const cid = body.conversationId || `c-new-${++seq}`;
      if (!f.conversations.some((c) => c.id === cid)) {
        f.conversations.unshift({ id: cid, title: body.title || "新对话", modelId: body.modelId || "m-sonnet", createdBy: "qa@example.invalid", createdAt: now, updatedAt: now, workspaceModule: "ai" });
        f.messagesByConv[cid] = [];
      }
      const attachments = (body.images || []).map((img, i) => ({ name: img.name, mimeType: img.mimeType, sizeBytes: Math.round(img.base64.length * 0.75), sha256: `sha-${i}` }));
      const uid = `u-${++seq}`;
      const aid = `a-${++seq}`;
      f.messagesByConv[cid].push({ id: uid, conversationId: cid, role: "user", content: body.message || "请查看并分析附带的图片", messageKind: "message", createdAt: now, artifacts: [], contentBytes: 10, contentTruncated: false, execution: attachments.length ? { attachments } : {} });
      const reply = `收到回复 #${f.chatPosts.length}`;
      f.messagesByConv[cid].push({ id: aid, conversationId: cid, role: "assistant", content: reply, messageKind: "message", createdAt: now, artifacts: [], contentBytes: 20, contentTruncated: false, execution: { durationMs: 400, providerCalls: 1, toolCalls: 0, stopReason: "end_turn" } });
      const result = { conversationId: cid, assistantMessageId: aid, reply, modelId: body.modelId || "m-sonnet", outcome: "answered", artifacts: [], execution: { durationMs: 400, providerCalls: 1, toolCalls: 0, stopReason: "end_turn" } };
      const sse = `id: 1\nevent: delta\ndata: ${JSON.stringify({ content: reply })}\n\nid: 2\nevent: done\ndata: ${JSON.stringify(result)}\n\n`;
      return new Response(new TextEncoder().encode(sse), { status: 200, headers: { "content-type": "text/event-stream; charset=utf-8", "x-ai-revision": "1" } });
    }

    if (p === "/api/ai/pi/skills") {
      return json({
        items: [{ id: "skill-promo", name: "推广诊断技能", description: "拆解京东推广数据", status: "enabled", version: "1.0", packageVersion: "1.0.0", sha256: "a".repeat(64) }],
        models: models.map((m) => ({ id: m.id, name: m.name, modelName: m.modelName, isDefault: m.isDefault, supportedThinkingLevels: m.supportedThinkingLevels })),
        scope: null,
      });
    }
    if (p === "/api/ai/pi/sessions" && method === "GET") return json({ items: [f.piSession], hasMore: false });
    if (p === "/api/ai/pi/sessions" && method === "POST") f.unexpectedCreate = true;
    if (p === "/api/ai/pi/sessions/pi-1" && method === "GET" && f.delayDetail) {
      await new Promise(resolve => { f.release = resolve; });
    }
    if (p === "/api/ai/pi/sessions/pi-1" && method === "GET") return json({ session: f.piSession, operations: [{ id: "op-1", kind: "prompt", status: "succeeded", modelId: "m-sonnet" }], files: f.piUploadedFiles });
    if (p === "/api/ai/pi/sessions/pi-1/events") return json({ items: f.piEvents, after: 2, hasMore: false, session: f.piSession });
    if (p === "/api/ai/pi/sessions/pi-1/business-actions") return json({ items: [] });
    if (p === "/api/ai/pi/sessions/pi-1/files" && method === "POST") {
      f.piFiles.push(body);
      const file = { id: `pf-${++seq}`, clientRequestId: body.clientRequestId, fileName: body.fileName, mimeType: body.mimeType, sizeBytes: Math.round(body.base64.length * 0.75), sha256: "b".repeat(64), direction: "input" };
      f.piUploadedFiles.push(file);
      return json({ file }, 201);
    }
    if (p === "/api/ai/pi/sessions/pi-1/messages" && method === "POST") {
      f.piMessages.push(body);
      return json({ session: f.piSession, operation: { id: `op-${++seq}`, kind: "prompt", status: "succeeded", clientRequestId: body.clientRequestId } });
    }
    if (p === "/api/ai/pi/sessions/pi-1/workspace") {
      if (method === "GET") {
        f.workspaceGets += 1;
        return json({
          native: {
            rootSessionId: "pi-1",
            mode: f.piMode,
            transitionStatus: "stable",
            modeRevision: 1,
            admissionEpoch: 1,
            treeVersion: 1,
            planRevision: 1,
            thinking: { supported: ["off", "low", "medium", "high"], requested: f.piThinking, effective: f.piThinking },
            agents: [{ id: "pi-1", sessionId: "pi-1", title: "主代理", status: "idle" }],
          },
          controls: [],
          workspace: { status: "ready", initialized: true, state: { terminals: [] } },
        });
      }
      f.piControls.push(body);
      if (body.command === "thinking_set") f.piThinking = body.payload.level;
      if (body.command === "mode_set") f.piMode = body.payload.mode;
      return json({ control: { id: `ctl-${++seq}`, controlSeq: seq, command: body.command, clientRequestId: body.clientRequestId, status: "completed", result: {} }, workspace: { status: "ready", state: {} } });
    }
    return json({ ok: true });
  };
  if (location.hash !== "#blank") localStorage.setItem("ai-pi-v1:qa@example.invalid:session", "pi-1");
}

test("every Chat & Agent workspace control button works end-to-end (context, prompt, model, thinking, permission, image drop, sidebar, Agent controls)", { timeout: 60000 }, async () => {
  const dir = await mkdtemp(path.join(process.cwd(), ".codex-tmp-controls-qa-"));
  let browser;
  try {
    const entry = `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import Workspace from "./app/ai-conversation-workspace";
      const pageContext = { module: "netshop", moduleLabel: "网店分析", view: "overview", filters: { platform: "京东" }, period: { startDate: "2026-11-01", endDate: "2026-11-30" } };
      createRoot(document.getElementById("root")).render(
        <Workspace
          currentUser={{ email: "qa@example.invalid", displayName: "测试管理员", role: "admin", roleLabel: "管理员", scopeRestricted: false }}
          workspaceModule="ai"
          initialPageContext={pageContext}
          onModuleViewChange={(view) => window.testFixture.openedViews.push(view)}
        />
      );
    `;
    const bundle = await build({
      stdin: { contents: entry, resolveDir: process.cwd(), loader: "tsx" },
      bundle: true,
      write: false,
      platform: "browser",
      format: "iife",
      define: { "process.env.NODE_ENV": '"production"' },
    });
    const css = (await Promise.all(["app/styles/tokens.css", "app/ai-chat-workbench.css", "app/ai-pi-agent.css"].map((p) => readFile(p, "utf8")))).join("\n");
    const html = `<!doctype html><meta charset="utf-8"><style>html,body,#root{height:100%;margin:0;display:flex;flex:1}${css}</style><div id="root"></div><script>(${createFixtureServer.toString()})();${bundle.outputFiles[0].text}</script>`;
    const indexPath = path.join(dir, "index.html");
    await writeFile(indexPath, html, "utf8");

    browser = await chromium.launch({ executablePath: browserPath, headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));

    await page.goto(pathToFileURL(indexPath).href);
    await page.locator(".ai-unified-header").getByText("直饮机数据分析", { exact: true }).waitFor();

    const chat = page.getByLabel("输入 AI 问题");
    await chat.fill("请按周汇总销售");
    const slash = page.locator("[data-slash-trigger]:visible");
    await slash.click();
    await chat.press("Escape");
    assert.equal(await chat.inputValue(), "请按周汇总销售");
    await slash.click();
    await slash.click();
    assert.equal(await chat.inputValue(), "请按周汇总销售");

    await slash.click();
    await page.getByRole("option", {name:/销售复盘/}).click();
    assert.equal(await chat.inputValue(), "/skill:sales 请按周汇总销售");
    await chat.fill("");

    // 1. Context button & page context chip
    await page.getByText("网店分析 · 2026-11-01 至 2026-11-30").waitFor();
    await page.getByRole("button", { name: "对话详情", exact: true }).click();
    await page.locator(".ai-workbench-details").getByText("页面上下文").waitFor();
    await page.locator(".ai-workbench-details").getByText("网店分析").waitFor();
    await page.getByRole("button", { name: "关闭对话详情" }).click();

    // 1b. Reply execution popover shows requested vs. actual thinking level
    await page.locator('[data-exec-toggle="a1"]').click();
    const execDialog = page.getByRole("dialog", { name: "本轮执行与用量" });
    await execDialog.getByText("请求 High · 实际 Medium").waitFor();
    await page.locator('[data-exec-toggle="a1"]').click();

    // 2. Prompt preset + extra instructions popover -> verify request payload
    await page.getByRole("button", { name: /提示词：通用助理/ }).click();
    const promptDialog = page.getByRole("dialog", { name: "提示词" });
    await promptDialog.getByRole("radio", { name: /数据核对/ }).click();
    await promptDialog.locator("textarea").fill("金额统一用万元并列出口径");
    await promptDialog.getByRole("button", { name: "应用", exact: true }).click();
    await page.getByRole("button", { name: /提示词：数据核对/ }).waitFor();
    await page.getByRole("button", { name: "移除本对话附加要求" }).waitFor();

    // Reload the exact conversation. Hidden instructions must remain inspectable and removable.
    await page.reload();
    await page.getByRole("button", { name: /提示词：数据核对/ }).click();
    assert.equal(await promptDialog.locator("textarea").inputValue(), "金额统一用万元并列出口径");
    await promptDialog.locator("textarea").fill("取消的编辑不能生效");
    await promptDialog.getByRole("button", { name: "取消" }).click();

    // 3. Thinking level popover -> select "高" -> verify button & payload
    await page.getByRole("button", { name: /模型：.*Auto/ }).click();
    const thinkDialog = page.getByRole("dialog", { name: "模型" });
    await thinkDialog.getByRole("radio", { name: /^High/ }).click();
    await page.getByRole("button", { name: /模型：.*High/ }).waitFor();

    // 4. Permission popover content check
    await page.getByRole("button", { name: /权限：仅查数/ }).click();
    await page.getByRole("dialog", { name: "权限" }).getByText(/仅读取账号授权范围内的业务数据/).waitFor();
    await page.keyboard.press("Escape");

    // 5. Drag PNG image into Chat + verify thumbnail + lightbox + send payload
    await page.evaluate(() => {
      const c = document.createElement("canvas");
      c.width = 120; c.height = 80;
      const ctx = c.getContext("2d");
      ctx.fillStyle = "#396149"; ctx.fillRect(0, 0, 120, 80);
      const bin = atob(c.toDataURL("image/png").split(",")[1]);
      const arr = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
      const dt = new DataTransfer();
      dt.items.add(new File([arr], "截图验收.png", { type: "image/png" }));
      document.querySelector(".ai-workbench-conversation").dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    });
    await page.locator(".ai-composer-image-item").getByText("截图验收.png").waitFor();
    await page.locator(".ai-composer-image-thumb").click();
    await page.getByRole("dialog", { name: "图片预览 截图验收.png" }).waitFor();
    await page.keyboard.press("Escape");

    // Send with promptPreset + extraInstructions + thinkingLevel + pageContext + image
    await page.getByLabel("输入 AI 问题").fill("按新设置核对数据");
    await page.getByRole("button", { name: "发送消息" }).click();
    await page.waitForFunction(() => window.testFixture.chatPosts.length === 1);
    const firstPost = await page.evaluate(() => window.testFixture.chatPosts[0]);
    assert.equal(firstPost.promptPreset, "data");
    assert.equal(firstPost.extraInstructions, "金额统一用万元并列出口径");
    assert.equal(firstPost.thinkingLevel, "high");
    assert.equal(firstPost.pageContext.module, "netshop");
    assert.equal(firstPost.images.length, 1);
    assert.equal(firstPost.images[0].name, "截图验收.png");
    assert.equal(firstPost.images[0].mimeType, "image/png");

    // 6. Remove context & extra instructions, switch to a model WITHOUT thinking levels
    await page.getByRole("button", { name: "移除当前页面上下文" }).click();
    await page.getByRole("button", { name: "移除本对话附加要求" }).click();
    await page.locator(".ai-composer-model-thinking-trigger:visible").click();
    await page.getByRole("radio", { name: /Plain Text/ }).click();
    await page.waitForFunction(() => window.testFixture.convPatches.some((p) => p.modelId === "m-plain"));
    // Thinking button falls back to 默认 because Plain Text has no supportedThinkingLevels
    await page.getByRole("button", { name: /模型：.*Auto/ }).click();
    await page.getByRole("dialog", { name: "模型" }).getByText(/暂未开放档位切换/).waitFor();
    await page.keyboard.press("Escape");

    // 7. Send image-only (empty text) message -> allowed
    await page.evaluate(() => {
      const c = document.createElement("canvas"); c.width = 40; c.height = 40;
      const bin = atob(c.toDataURL("image/png").split(",")[1]);
      const arr = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
      const dt = new DataTransfer();
      dt.items.add(new File([arr], "纯图发送.png", { type: "image/png" }));
      document.querySelector(".ai-workbench-conversation").dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    });
    await page.locator(".ai-composer-image-item").getByText("纯图发送.png").waitFor();
    await page.getByRole("button", { name: "发送消息" }).click();
    await page.waitForFunction(() => window.testFixture.chatPosts.length === 2);
    const secondPost = await page.evaluate(() => window.testFixture.chatPosts[1]);
    assert.equal(secondPost.message, "");
    assert.equal(secondPost.images[0].name, "纯图发送.png");
    assert.equal(secondPost.pageContext, null);
    assert.equal(secondPost.thinkingLevel, undefined);
    assert.equal(secondPost.extraInstructions, undefined);

    // 8. Sidebar controls: search, pin, collapse/expand, workspace shortcut, config gear, delete
    await page.locator(".ai-claude-sidebar").getByLabel("搜索历史对话").fill("毛利率");
    assert.equal(await page.locator(".ai-claude-sidebar .ai-workbench-history-row").count(), 1);
    await page.locator(".ai-claude-sidebar").getByLabel("搜索历史对话").fill("");
    await page.getByRole("button", { name: "置顶对话 毛利率复盘" }).click({ force: true });
    await page.locator(".ai-workbench-history-group", { hasText: "置顶" }).waitFor();
    await page.getByRole("button", { name: "AI 空间" }).click();
    await page.getByRole("button", { name: "AI 配置设置" }).click();
    assert.deepEqual(await page.evaluate(() => window.testFixture.openedViews), ["space", "configuration"]);
    await page.getByRole("button", { name: "删除对话 毛利率复盘" }).click({ force: true });
    await page.waitForFunction(() => window.testFixture.convDeletes.includes("c2"));

    // 9. Hold a restored session open before its first GET completes.
    await page.evaluate(() => { window.testFixture.delayDetail = true; });
    await page.getByRole("button", { name: "智能体", exact: true }).click();
    const task = page.getByLabel("智能体任务", {exact:true});
    await page.waitForFunction(() => !!window.testFixture.release);
    assert.equal(await task.isDisabled(), true);
    assert.equal(await page.getByRole("button", {name:"发送任务"}).isDisabled(), true);
    await page.locator(".ai-pi form.ai-pi-composer").evaluate(form => form.requestSubmit());
    await page.evaluate(() => {
      const f = window.testFixture;
      f.delayDetail = false;
      f.release();
    });
    await page.locator(".ai-unified-header").getByText("Agent 综合测试会话").waitFor();
    assert.equal(await task.isEnabled(), true);
    assert.equal(await page.evaluate(() => !!window.testFixture.unexpectedCreate), false);
    // Verify redundant top banners are hidden in default Agent view (content-first layout!)
    assert.equal(await page.locator(".ai-pi-workspace-bar").count(), 0);
    assert.equal(await page.locator(".ai-pi-distillation").isVisible(), false);
    assert.equal(await page.locator(".ai-pi-shop-current").isVisible(), false);

    // Reconnect and inspect the selected session.
    const beforeGets = await page.evaluate(() => window.testFixture.workspaceGets);
    await page.locator(".ai-unified-header .ai-pi-conn-pill").click();
    await page.waitForFunction((n) => window.testFixture.workspaceGets > n, beforeGets);
    await page.getByRole("button", {name:"对话详情", exact:true}).click();
    await page.getByText("执行权限与状态").waitFor();
    await page.keyboard.press("Escape");

    // Agent drag image -> uploads via sessions/pi-1/files & renders thumbnail in composer
    await page.evaluate(() => {
      const c = document.createElement("canvas"); c.width = 90; c.height = 60;
      const bin = atob(c.toDataURL("image/png").split(",")[1]);
      const arr = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
      const dt = new DataTransfer();
      dt.items.add(new File([arr], "agent-图.png", { type: "image/png" }));
      document.querySelector(".ai-pi .ai-workbench-conversation").dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    });
    await page.waitForFunction(() => window.testFixture.piFiles.length === 1);
    await page.locator(".ai-pi .ai-composer-image-item").getByText("agent-图.png").waitFor();

    // Agent Thinking control -> dispatches thinking_set
    await page.locator(".ai-pi").getByRole("button", { name: /模型：.*Medium/ }).click();
    await page.getByRole("dialog", { name: "模型" }).getByRole("radio", { name: /^High/ }).click();
    await page.waitForFunction(() => window.testFixture.piControls.some((c) => c.command === "thinking_set" && c.payload.level === "high"));

    // Agent Permission control -> switch to 计划后确认 dispatches mode_set(plan)
    await page.locator(".ai-pi").getByRole("button", { name: /权限：/ }).click();
    await page.getByRole("dialog", { name: "权限" }).getByRole("radio", { name: /先计划后执行/ }).click();
    await page.waitForFunction(() => window.testFixture.piControls.some((c) => c.command === "mode_set" && c.payload.mode === "plan"));

    await page.locator(".ai-pi [data-slash-trigger]").click();
    await page.getByRole("option", {name:/推广诊断技能/}).click();
    await page.locator(".ai-pi .ai-composer-chip-btn").filter({ hasText:"推广诊断技能" }).waitFor();
    await task.fill("继续分析这张图片");
    await page.getByRole("button", { name: "发送任务" }).click();
    await page.waitForFunction(() => window.testFixture.piMessages.length === 1);
    assert.equal(await page.evaluate(() => !!window.testFixture.unexpectedCreate), false);

    // In a fresh composer, canceling a history switch keeps the file. Confirming discards it.
    await page.evaluate(() => {
      for (const key of Object.keys(localStorage)) {
        if (key.startsWith("ai-pi-v1:qa@example.invalid:") || key === "ai-conversation-mode:qa@example.invalid") localStorage.removeItem(key);
      }
    });
    await page.evaluate(() => { location.hash = "blank"; });
    await page.reload();
    await page.getByRole("button", {name:"智能体",exact:true}).click();
    await task.waitFor();
    await page.locator('.ai-pi input[type="file"]:not([accept])').setInputFiles({
      name:"sales.csv", mimeType:"text/csv", buffer:Buffer.from("sku,units\nA,1"),
    });
    const chip = page.locator(".ai-pi .ai-composer-chip-btn").filter({hasText:"sales.csv"});
    await chip.waitFor();
    const history = page.locator(".ai-claude-sidebar").getByText("Agent 综合测试会话");
    await page.evaluate(() => { window.confirm = () => false; });
    await history.click();
    assert.equal(await chip.isVisible(), true);
    await page.evaluate(() => { window.confirm = () => true; });
    await history.click();
    await page.locator(".ai-unified-header").getByText("Agent 综合测试会话").waitFor();
    assert.equal(await chip.count(), 0);
    assert.equal(await page.evaluate(() => window.testFixture.piFiles.length), 0);
    assert.deepEqual(errors, []);
  } finally {
    await browser?.close();
    await rm(dir, { recursive: true, force: true });
  }
});
