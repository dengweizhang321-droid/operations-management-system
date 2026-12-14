import assert from "node:assert/strict";
import test from "node:test";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { build } from "esbuild";
import { browserPath } from "./ai-browser-path.mjs";
import { chromium } from "playwright-core";

function createUpgradeFixtureServer() {
  // The in-memory demo has no sessions after a page reload.
  localStorage.removeItem("ai-pi-v1:qa@example.invalid:session");
  localStorage.removeItem("ai-pi-v1:qa@example.invalid:pending");
  localStorage.removeItem("ai-conversation-mode:qa@example.invalid");
  const models = [
    { id: "m-vision", name: "OpenCode Go", protocol: "anthropic", modelType: "vision", modelName: "claude-sonnet", isDefault: true, supportedThinkingLevels: ["off", "low", "medium", "high"] },
    { id: "m-text", name: "特能志 · 文本分析", protocol: "openai_compatible", modelType: "text", modelName: "text-only", isDefault: false, supportedThinkingLevels: ["off"] },
  ];
  const now = new Date().toISOString();
  const sampleArtifact = {
    id: "art-sales-1",
    kind: "table",
    title: "11月重点品类净销售额与毛利对比（合成演示）",
    sourceTool: "get_sales_category_analysis",
    columns: ["品类", "净销售额(元)", "销量(件)", "大毛利率(%)"],
    rows: [
      ["切肉机", 482600, 1290, 38.4],
      ["切片机", 361400, 980, 35.1],
      ["商用绞肉机", 294800, 760, 32.8],
      ["直饮净水器", 218500, 410, 41.2],
      ["开水器", 174200, 330, 36.9],
    ],
    rowCount: 5,
    truncated: false,
    fileName: "11月重点品类净销售额对比.csv",
    mimeType: "text/csv; charset=utf-8",
    contentDigest: "a".repeat(64),
    downloadUrl: "#demo-csv",
    createdAt: now,
  };
  const longReport = [
    "我先同步核对系统数据水位与 11 月品类经营汇总。",
    "",
    "### 核心结论（合成演示数据）",
    "",
    "1. **切肉机与切片机贡献 55.1% 净销售额**，大毛利率稳定在 `35.1% ~ 38.4%`。",
    "2. **直饮净水器毛利结构最优（41.2%）**，建议在 12 月备货与推广预算中适度倾斜。",
    "",
    "| 品类 | 净销售额(元) | 销量(件) | 大毛利率(%) |",
    "| --- | ---: | ---: | ---: |",
    "| 切肉机 | 482,600 | 1,290 | 38.4% |",
    "| 切片机 | 361,400 | 980 | 35.1% |",
    "| 直饮净水器 | 218,500 | 410 | 41.2% |",
    "",
    "```sql",
    "-- 合成复盘口径示例（不连接生产库）",
    "SELECT category, SUM(net_sales) AS net_sales, AVG(gross_margin) AS margin FROM demo_sales GROUP BY category;",
    "```",
    "",
    "- **数据来源与口径**：销售分析聚合口径（人民币元，已排除刷刷仓，截止日 2026-12-02）。",
  ].join("\n");

  const f = (window.upgradeFixture = {
    renames: [],
    searches: [],
    memories: [],
    chatPosts: [],
    piCreated: [],
    piFiles: [],
    piMessages: [],
    conversations: [
      { id: "c-demo-1", title: "11月品类毛利复盘", modelId: "m-vision", createdBy: "qa@example.invalid", createdAt: now, updatedAt: now, workspaceModule: "ai" },
      { id: "c-demo-2", title: "广东入仓补货预警核对", modelId: "m-vision", createdBy: "qa@example.invalid", createdAt: now, updatedAt: now, workspaceModule: "ai" },
    ],
    messagesByConv: {
      "c-demo-1": [
        { id: "u-1", conversationId: "c-demo-1", role: "user", content: "请复盘 11 月核心品类销售额和大毛利率表现", messageKind: "message", createdAt: now, artifacts: [], contentBytes: 48, contentTruncated: false, execution: {} },
        {
          id: "a-1",
          conversationId: "c-demo-1",
          role: "assistant",
          content: longReport,
          messageKind: "message",
          createdAt: now,
          artifacts: [sampleArtifact],
          contentBytes: longReport.length,
          contentTruncated: false,
          execution: {
            durationMs: 2480,
            inputTokens: 18420,
            outputTokens: 640,
            reasoningTokens: 310,
            cachedInputTokens: 14200,
            providerCalls: 2,
            usageReportedCalls: 2,
            toolCalls: 2,
            stopReason: "end_turn",
            context: { estimatedInputTokens: 19600, contextWindowTokens: 128000, droppedMessages: 0 },
            guidance: { version: 6, digest: "d", rules: [{ id: "r1", name: "销售大毛口径" }, { id: "r2", name: "库存健康排除刷刷仓" }] },
            skills: { version: 3, digest: "s", skills: [{ id: "s1", name: "月度品类经营复盘" }] },
            toolSteps: [
              { name: "get_data_freshness", title: "数据水位核查", status: "succeeded", ok: true, durationMs: 68, rowCount: 6 },
              { name: "get_sales_category_analysis", title: "销售品类经营分析", status: "succeeded", ok: true, durationMs: 142, summary: "2026-11-01~2026-11-30 · 平台:京东,天猫", rowCount: 5 },
            ],
          },
        },
      ],
      "c-demo-2": [],
    },
    piSessions: [],
    operations: {},
    piFilesBySession: {},
    piEventsBySession: {},
  });

  const json = (data, status = 200) => new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "x-ai-revision": "1" },
  });

  let seq = 10;
  // Parse virtual API paths without inheriting file:/// drive letter.
  function parseApiUrl(input) {
    const raw = typeof input === "string" ? input : input.url;
    if (raw.startsWith("/")) return new URL(raw, "https://demo.teruisi.invalid");
    return new URL(raw);
  }

  window.fetch = async (input, init = {}) => {
    const url = parseApiUrl(input);
    const p = url.pathname;
    const method = (init.method || "GET").toUpperCase();
    const body = init.body ? JSON.parse(String(init.body)) : null;

    if (p === "/api/ai/conversations" && method === "GET") {
      const q = (url.searchParams.get("q") || "").trim();
      if (q) f.searches.push(q);
      const items = q
        ? f.conversations.filter((c) => c.title.includes(q) || (f.messagesByConv[c.id] || []).some((m) => m.content.includes(q)))
        : f.conversations;
      return json({ items, models, skills: [{ id: "sales", name: "销售复盘" }], pagination: { page: 1, pageSize: 30, total: items.length, returned: items.length, truncated: false, hasMore: false } });
    }
    if (p === "/api/ai/conversations" && method === "PATCH") {
      const target = f.conversations.find((c) => c.id === body.conversationId) || f.conversations[0];
      if (body.action === "rename" && target) {
        target.title = body.title;
        f.renames.push(body);
      } else if (body.modelId && target) {
        target.modelId = body.modelId;
      }
      return json({ item: target });
    }
    if (p === "/api/ai/memories" && method === "POST") {
      f.memories.push(body);
      return json({ item: { id: `mem-${++seq}`, key: body.key, kind: body.kind, content: body.content, version: 1 }, created: true, duplicate: false }, 201);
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
        f.conversations.unshift({ id: cid, title: body.title || "新对话", modelId: body.modelId || "m-vision", createdBy: "qa@example.invalid", createdAt: now, updatedAt: now, workspaceModule: "ai" });
        f.messagesByConv[cid] = [];
      }
      const aid = `a-${++seq}`;
      const reply = "我先核对最新数据水位与库存分布。\n\n已完成模拟回复（合成演示环境，未调用真实模型）。";
      const toolSteps = [
        { name: "get_data_freshness", title: "数据水位核查", status: "succeeded", ok: true, durationMs: 52, rowCount: 6 },
        { name: "get_inventory_health", title: "库存健康分布", status: "succeeded", ok: true, durationMs: 118, summary: "平台:京东 · 排除刷刷仓", rowCount: 12 },
      ];
      f.messagesByConv[cid].push({ id: `u-${++seq}`, conversationId: cid, role: "user", content: body.message || "图片分析", messageKind: "message", createdAt: now, artifacts: [], contentBytes: 24, contentTruncated: false, execution: {} });
      f.messagesByConv[cid].push({ id: aid, conversationId: cid, role: "assistant", content: reply, messageKind: "message", createdAt: now, artifacts: [], contentBytes: reply.length, contentTruncated: false, execution: { durationMs: 920, inputTokens: 8200, outputTokens: 120, cachedInputTokens: 6400, providerCalls: 2, usageReportedCalls: 2, toolCalls: 2, stopReason: "end_turn", toolSteps } });
      const result = { conversationId: cid, assistantMessageId: aid, reply, modelId: body.modelId || "m-vision", outcome: "answered", artifacts: [], execution: { durationMs: 920, inputTokens: 8200, outputTokens: 120, cachedInputTokens: 6400, providerCalls: 2, usageReportedCalls: 2, toolCalls: 2, stopReason: "end_turn", toolSteps } };
      const sse = [
        `id: 1\nevent: status\ndata: ${JSON.stringify({ stage: "正在深度思考…", phase: "thinking" })}\n\n`,
        `id: 2\nevent: delta\ndata: ${JSON.stringify({ content: "我先核对最新数据水位与库存分布。" })}\n\n`,
        `id: 3\nevent: tool\ndata: ${JSON.stringify({ id: "t1", name: "get_data_freshness", title: "数据水位核查", status: "running", ok: false })}\n\n`,
        `id: 4\nevent: tool\ndata: ${JSON.stringify({ id: "t1", name: "get_data_freshness", title: "数据水位核查", status: "succeeded", ok: true, durationMs: 52, rowCount: 6 })}\n\n`,
        `id: 5\nevent: delta\ndata: ${JSON.stringify({ content: "\n\n已完成模拟回复（合成演示环境，未调用真实模型）。" })}\n\n`,
        `id: 6\nevent: done\ndata: ${JSON.stringify(result)}\n\n`,
      ].join("");
      return new Response(new TextEncoder().encode(sse), { status: 200, headers: { "content-type": "text/event-stream; charset=utf-8", "x-ai-revision": "1" } });
    }

    if (p === "/api/ai/pi/skills") {
      return json({
        items: [
          { id: "sales-promotion-inventory", name: "销售推广库存联合分析", description: "跨销售、推广与库存联动复盘", status: "available", version: "1.3.0", packageVersion: "1.3.0", sha256: "a".repeat(64) },
          { id: "excel-report", name: "Excel 报告生成", description: "生成结构化经营分析表格", status: "available", version: "1.3.0", packageVersion: "1.3.0", sha256: "b".repeat(64) },
        ],
        models: models.map((m) => ({ id: m.id, name: m.name, modelName: m.modelName, isDefault: m.isDefault, supportedThinkingLevels: m.supportedThinkingLevels })),
        scope: null,
      });
    }
    if (p === "/api/ai/pi/sessions" && method === "GET") return json({ items: f.piSessions, hasMore: false });
    if (p === "/api/ai/pi/sessions" && method === "POST") {
      const sid = `pi-auto-${++seq}`;
      const session = { id: sid, title: body.title || "新对话", status: "idle", latestOperationStatus: "idle", epoch: 1, generation: 1, scope: null, updatedAt: now };
      f.piSessions.unshift(session);
      f.piFilesBySession[sid] = [];
      f.piEventsBySession[sid] = [];
      f.piCreated.push(body);
      return json({ session }, 201);
    }
    const piSessionMatch = /^\/api\/ai\/pi\/sessions\/([^/]+)$/.exec(p);
    if (piSessionMatch && method === "GET") {
      const sid = piSessionMatch[1];
      const session = f.piSessions.find((s) => s.id === sid) || f.piSessions[0];
      return json({ session, operations: f.operations[sid] || [], files: f.piFilesBySession[sid] || [] });
    }
    if (piSessionMatch && method === "PATCH") {
      const sid = piSessionMatch[1];
      const session = f.piSessions.find((s) => s.id === sid);
      if (session) session.title = body.title;
      return json({ session });
    }
    const piFilesMatch = /^\/api\/ai\/pi\/sessions\/([^/]+)\/files$/.exec(p);
    if (piFilesMatch && method === "POST") {
      const sid = piFilesMatch[1];
      const file = { id: `pf-${++seq}`, clientRequestId: body.clientRequestId, fileName: body.fileName, mimeType: body.mimeType, sizeBytes: Math.round(body.base64.length * 0.75), sha256: "c".repeat(64), direction: "input" };
      (f.piFilesBySession[sid] ||= []).push(file);
      f.piFiles.push(body);
      if (f.loseNextUpload) {
        f.loseNextUpload = false;
        throw Error("模拟上传已接收，响应丢失");
      }
      return json({ file }, 201);
    }
    const piMsgMatch = /^\/api\/ai\/pi\/sessions\/([^/]+)\/messages$/.exec(p);
    if (piMsgMatch && method === "POST") {
      const sid = piMsgMatch[1];
      f.piMessages.push({ sid, ...body });
      const operation = { id: "op-" + (++seq), kind: "prompt", status: "succeeded", clientRequestId: body.clientRequestId };
      (f.operations[sid] ||= []).unshift(operation);
      const first = f.piEventsBySession[sid]?.length || 0;
      (f.piEventsBySession[sid] ||= []).push(
        { eventSeq: first + 1, operationId: operation.id, type: "user_message", data: { text: body.message }, createdAt: now },
        { eventSeq: first + 2, operationId: operation.id, type: "assistant_message", data: { text: "已自动创建 Agent 环境并接收附带文件（合成演示）。" }, createdAt: now },
      );
      const session = f.piSessions.find((s) => s.id === sid);
      if (session) session.latestOperationStatus = "succeeded";
      return json({ session, operation }, 202);
    }
    if (/^\/api\/ai\/pi\/sessions\/[^/]+\/events$/.test(p)) {
      const sid = p.split("/")[5];
      const events = f.piEventsBySession[sid] || [];
      return json({ items: events, after: events.at(-1)?.eventSeq ?? 0, hasMore: false, session: f.piSessions.find((s) => s.id === sid) });
    }
    if (/^\/api\/ai\/pi\/sessions\/[^/]+\/workspace$/.test(p)) {
      return json({ native: { mode: "execute", transitionStatus: "stable", thinking: { supported: ["off", "low", "medium", "high"], requested: "medium", effective: "medium" } }, controls: [], workspace: { status: "ready", initialized: true, state: { terminals: [] } } });
    }
    if (/^\/api\/ai\/pi\/sessions\/[^/]+\/business-actions$/.test(p)) return json({ items: [] });
    return json({ ok: true });
  };
}

test("Wave 1 + Wave 2 AI workspace upgrades work end-to-end under file:///", { timeout: 60000 }, async () => {
  const dir = await mkdtemp(path.join(process.cwd(), ".codex-tmp-ai-upgrade-"));
  let browser;
  try {
    const entry = `
      import React from "react";
      import { createRoot } from "react-dom/client";
      import Workspace from "./app/ai-conversation-workspace";
      const pageContext = { module: "sales", moduleLabel: "销售分析", view: "category", filters: { platforms: ["京东", "天猫"] }, period: { startDate: "2026-11-01", endDate: "2026-11-30" } };
      createRoot(document.getElementById("root")).render(
        <Workspace
          currentUser={{ email: "qa@example.invalid", displayName: "测试管理员", role: "admin", roleLabel: "管理员", scopeRestricted: false }}
          workspaceModule="ai"
          initialPageContext={pageContext}
          onModuleViewChange={() => undefined}
        />
      );
    `;
    const bundle = await build({
      stdin: { contents: entry, resolveDir: process.cwd(), loader: "tsx" },
      bundle: true,
      minify: true,
      write: false,
      platform: "browser",
      format: "iife",
      define: { "process.env.NODE_ENV": '"production"' },
    });
    const css = (await Promise.all([
      "app/styles/tokens.css",
      "app/ui/charts/charts.css",
      "app/ai-chat-workbench.css",
      "app/ai-pi-agent.css",
    ].map((p) => readFile(p, "utf8")))).join("\n");
    const banner = process.env.AI_UPGRADE_PREVIEW_HTML
      ? `<div style="padding:6px 16px;font:12px system-ui,'Microsoft YaHei',sans-serif;color:#274a37;background:#ebf4ee;border-bottom:1px solid #d3e2d8;display:flex;justify-content:space-between;align-items:center"><span><strong>AI 对话与智能体 · 会话、附件、技能和提示词</strong> · 合成演示数据 · 不连接正式数据库或付费模型</span><span>离线演示 · 刷新后重置模拟数据</span></div>`
      : "";
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AI 助理交互验证</title><style>html,body{height:100%;margin:0;background:#f5f8f6;font:14px system-ui,"Microsoft YaHei",sans-serif}body{display:flex;flex-direction:column}#root{flex:1;min-height:0;display:flex}${css}</style></head><body>${banner}<div id="root"></div><script>(${createUpgradeFixtureServer.toString()})();${bundle.outputFiles[0].text}</script></body></html>`;

    const targetHtml = process.env.AI_UPGRADE_PREVIEW_HTML || path.join(dir, "index.html");
    await mkdir(path.dirname(targetHtml), { recursive: true });
    await writeFile(targetHtml, html, "utf8");

    browser = await chromium.launch({ executablePath: browserPath, headless: true });
    const page = await browser.newPage({ viewport: { width: 1440, height: 920 } });
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));

    await page.goto(pathToFileURL(targetHtml).href);
    await page.locator(".ai-unified-header").getByText("11月品类毛利复盘", { exact: true }).waitFor();

    // 1. 工具时间线与缓存命中详情展示
    await page.locator(".ai-tool-timeline").getByText(/已查阅 2 项数据/).click();
    await page.locator(".ai-tool-steps-list").getByText("2026-11-01~2026-11-30 · 平台:京东,天猫").waitFor();
    await page.locator("[data-exec-toggle]").click();
    await page.locator(".ai-exec-pop").getByText(/14,200/).waitFor();

    await page.keyboard.press("Escape");

    // 2. 右侧 Artifacts / Canvas 图表画布与报告画布
    await page.getByRole("button", { name: "图表/画布" }).click();
    await page.locator(".ai-artifact-canvas").getByRole("tab", { name: "趋势/对比图" }).waitFor();
    await page.locator(".ai-artifact-canvas").getByRole("tab", { name: "占比分布" }).click();
    await page.locator(".ai-artifact-canvas .ai-canvas-legend").getByText("切肉机").waitFor();
    await page.getByRole("button", { name: "关闭画布" }).click();

    await page.getByRole("button", { name: "右侧展开" }).click();
    await page.locator(".ai-artifact-canvas").getByRole("button", { name: "导出 HTML" }).waitFor();
    await page.getByRole("button", { name: "关闭画布" }).click();

    // 3. 侧栏会话内联重命名
    await page.getByRole("button", { name: "重命名对话 11月品类毛利复盘" }).click({ force: true });
    const renameInput = page.getByLabel("重命名对话 11月品类毛利复盘");
    await renameInput.fill("11月电扇与厨电毛利复盘");
    await renameInput.press("Enter");
    await page.waitForFunction(() => window.upgradeFixture.renames.length === 1);
    await page.locator(".ai-unified-header").getByText("11月电扇与厨电毛利复盘", { exact: true }).waitFor();

    // 4. 斜杠命令 /review 与 @ 业务引用
    const chatBox = page.getByLabel("输入 AI 问题");
    await page.getByRole("button", { name: /提示词：通用助理/ }).click();
    await page.getByRole("radio", { name: /经营复盘/ }).click();
    await page.getByRole("button", { name: "应用", exact: true }).click();
    await page.getByRole("button", { name: /提示词：经营复盘/ }).waitFor();

    await chatBox.fill("请对比 @库存");
    await page.locator(".ai-composer-mentions").getByText("@库存健康").waitFor();
    await chatBox.press("Enter");
    assert.match(await chatBox.inputValue(), /【库存健康与补货范围】/);

    // 5. 纯文本模型识图防呆条 + 一键切换视觉模型
    await page.locator(".ai-composer-model-thinking-trigger:visible").click();
    await page.getByRole("radio", { name: /特能志 · 文本分析/ }).click();
    await page.evaluate(() => {
      const c = document.createElement("canvas"); c.width = 40; c.height = 40;
      const bin = atob(c.toDataURL("image/png").split(",")[1]);
      const arr = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
      const dt = new DataTransfer();
      dt.items.add(new File([arr], "商品图.png", { type: "image/png" }));
      document.querySelector(".ai-workbench-conversation").dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    });
    await page.locator(".ai-vision-guard-bar").waitFor();
    await page.getByRole("button", { name: /切换至「OpenCode Go · 视觉」/ }).click();
    await page.locator(".ai-vision-guard-bar").waitFor({ state: "detached" });

    // 6. 对话内「记入记忆」快捷写入
    await page.getByRole("button", { name: "记住这条" }).first().click();
    await page.getByRole("dialog", { name: "保存为个人记忆" }).getByRole("button", { name: "确认保存" }).click();
    await page.waitForFunction(() => window.upgradeFixture.memories.length === 1);

    // 7. 切至 Agent 空态：无需先建环境，直接拖拽图片 + 发消息自动串联建环境/上传/发送，且菜单支持 Esc
    await page.getByRole("button", { name: "智能体", exact: true }).click();
    const task = page.getByLabel("智能体任务", { exact: true });
    await task.fill("请分析附件里的销量");
    await page.locator(".ai-pi").getByRole("button", { name: "/技能" }).click();
    await page.getByRole("listbox", { name: "技能与快捷指令" }).waitFor();
    await page.keyboard.press("Escape");
    assert.equal(await page.getByRole("listbox", { name: "技能与快捷指令" }).count(), 0);
    assert.equal(await task.inputValue(), "请分析附件里的销量");
    await page.locator(".ai-pi [data-slash-trigger]").click();
    await page.getByRole("option", {name:/Excel 报告生成/}).click();
    assert.equal(await task.inputValue(), "/skill:excel-report 请分析附件里的销量");

    await page.evaluate(() => {
      const c = document.createElement("canvas"); c.width = 40; c.height = 40;
      const bin = atob(c.toDataURL("image/png").split(",")[1]);
      const arr = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
      const dt = new DataTransfer();
      dt.items.add(new File([arr], "零门槛附件.png", { type: "image/png" }));
      document.querySelector(".ai-pi .ai-workbench-conversation").dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
    });
    await page.locator(".ai-pi .ai-composer-image-item").getByText("零门槛附件.png").waitFor();
    await page.getByLabel("智能体任务", { exact: true }).fill("自动建环境并分析附件");
    await page.getByRole("button", { name: "发送任务", exact: true }).click();
    await page.waitForFunction(() => window.upgradeFixture.piCreated.length === 1 && window.upgradeFixture.piFiles.length === 1 && window.upgradeFixture.piMessages.length === 1);

    const sent = await page.evaluate(() => {
      const f = window.upgradeFixture;
      const message = f.piMessages[0];
      return { files: message.fileIds, uploaded: f.piFilesBySession[message.sid].map(file => file.id) };
    });
    assert.equal(sent.uploaded.length, 1);
    assert.deepEqual(sent.files, sent.uploaded);

    // A lost upload response must be reconciled by id, without resending either request.
    await page.reload();
    await page.getByRole("button", { name: "智能体", exact: true }).click();
    await page.waitForFunction(() => window.upgradeFixture.piCreated.length === 0);
    await page.evaluate(() => { window.upgradeFixture.loseNextUpload = true; });
    await page.locator('.ai-pi input[type="file"]:not([accept])').setInputFiles({
      name: "retry.csv", mimeType: "text/csv", buffer: Buffer.from("sku,units\nA,2"),
    });
    await page.locator(".ai-pi .ai-composer-chip-btn").filter({hasText:"待上传"}).waitFor();
    await task.fill("核对数量");
    const send = page.getByRole("button", { name: "发送任务", exact: true });
    await send.click();
    await page.waitForFunction(() => window.upgradeFixture.piFiles.length === 1);
    await page.locator(".ai-pi .ai-composer-chip-btn").filter({hasText:"待上传"}).waitFor({state:"detached"});
    assert.equal(await page.evaluate(() => window.upgradeFixture.piMessages.length), 0);
    await send.click();
    await page.waitForFunction(() => window.upgradeFixture.piMessages.length === 1);
    assert.equal(await page.evaluate(() => window.upgradeFixture.piFiles.length), 1);
    assert.deepEqual(await page.evaluate(() => {
      const f = window.upgradeFixture, m = f.piMessages[0];
      return m.fileIds.length === 1 && m.fileIds[0] === f.piFilesBySession[m.sid][0].id;
    }), true);
    assert.deepEqual(errors, []);
  } finally {
    await browser?.close();
    await rm(dir, { recursive: true, force: true });
  }
});
