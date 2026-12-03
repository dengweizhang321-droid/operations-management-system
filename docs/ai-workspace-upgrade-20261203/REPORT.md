# AI 对话工作台升级（Wave 1 + Wave 2 · 零数据库迁移批次）交付报告

- **开发分支 / Worktree**：`codex/ai-workspace-upgrade-w1-w2-20261203`（`D:\.codex\worktrees\ai-workspace-upgrade-20261203`，基于 `origin/main` `0280dc47`）
- **交互式离线预览 HTML**：[AI对话工作台升级交互预览.html](./AI对话工作台升级交互预览.html)（已通过 Playwright 在 Windows `file:///D:/...` 本地文件地址下验证零报错，内嵌合成演示数据，不连接正式数据库或付费模型）
- **数据库结构迁移**：**无**（`manage.py makemigrations --check --dry-run` 返回 `No changes detected`，不改变 PostgreSQL 表结构或迁移代际）
- **发布状态**：候选源码已完成并通过隔离检查；**尚未合并 `main`、尚未准备生产制品、尚未发布上线**。

---

## 一、交付范围与核心改动

### Wave 1：P0 现存缺陷快修与基础会话治理
1. **钉钉/定时任务会话列表隔离与首屏混排补全**
   - `backend/ai_assistant/chat.py`：`listing()` 默认过滤 `dingtalk_session__isnull=True`，彻底阻止后台 `志高助手 · 定时任务` 混入网页个人对话列表（保留 `includeDingtalk=1` 可选审计查询）。
   - `app/ai-conversation-shell.tsx`：Chat 模式下自动只读预拉取最近 30 条 Pi Agent 会话摘要，解决首次进入仅见 Chat 列表、切一次 Agent 才突变为混排列表的问题，且不提前挂载隐藏的 Agent DOM 控件。
2. **全局记忆召回修复与对话内快捷沉淀**
   - `backend/ai_assistant/memory.py` & `chat.py`：废弃错误的整句反向 `icontains` 匹配，改为正向键名命中 + 中文二元分词相关性打分；并在网页对话上下文（`include_preferences=True`）下常驻注入用户主动维护的 `preference` 偏好（上限 5 条 / 1200 字，总计仍受 8 条 / 4000 字与低信任 `<personal_memory>` 约束）。
   - `app/ai-chat-workbench.tsx` & `app/ai-assistant-view.tsx`：消息区新增「记入记忆」确认弹窗，经 `POST /api/ai/memories` 四道安全闸写入。
3. **会话重命名与服务端全文搜索**
   - `backend/ai_assistant/chat.py` / `views.py` / `pi_service.py` / `pi_views.py` / `app/api/ai/pi/sessions/[id]/route.ts`：新增 Chat `PATCH /api/ai/conversations` (`action="rename"`)、Pi `PATCH /api/ai/pi/sessions/[id]`，以及两套 `listing` 的服务端 `q` 搜索（Chat 覆盖标题及历史消息正文）。
   - `app/ai-conversation-shell.tsx`：侧边栏会话行新增内联「重命名（✎）」按钮与 320ms 防抖服务端搜索联动。
4. **思考强度档位修复与纯文本模型识图防呆**
   - `backend/ai_assistant/pi_workspace.py`：`effective_model()` 新增 `anthropic_budget` 档位到 `thinkingBudgetTokens` 的安全映射（严守 `budget < max_tokens`）。
   - `app/ai-composer-controls.tsx`：修复仅返回 `["off"]` 时误将 `关` 置灰不可选的问题。
   - `app/ai-chat-workbench.tsx` & `backend/ai_assistant/chat.py`：选定纯文本模型且附带图片时展示琥珀色防呆提醒条并支持一键 **[切换至视觉模型]**；若上游纯文本端点返回 400/422 拒绝图片，返回明确中文切换指引。
5. **Pi Agent 零门槛启动、互斥 Popover 与导航闭环**
   - `app/ai-pi-agent-view.tsx`：解除未选环境时的输入框与拖拽附件禁用，支持暂存文件并在发送首条任务时自动串联 `创建环境 → 上传附件 → 提交任务`；将 `技能与上下文`、`本轮动作` 升级为受控互斥 `ComposerPopover`（支持 `Esc` 关闭、互不重叠遮挡）；修复空态点击“会话与运行”静默无响应。
   - `app/ai-module-view.tsx` & `app/page.tsx`：子页面顶部标签栏最左侧固定 **「← 返回 AI 对话」** 按钮；全屏 AI 模块隐藏顶栏易产生口径误导的全局 `统计周期` 选择器。

### Wave 2：交错式推理流、Artifacts 画布、快捷引用与并行缓存加速
1. **交错式流式时间线与无泄漏思考状态**
   - `backend/ai_assistant/provider_stream.py`、`provider.py`、`chat.py`、`app/ai-assistant-view.tsx`、`app/ai-chat-workbench.tsx`：新增 `on_thinking` 安全阶段状态回调（绝不外泄任何私有思考正文）；工具轮次不再发送 `reset` 清空此前已流式输出的过渡文字；新增富工具调用时间线卡片（展示脱敏筛选参数摘要、耗时 ms、返回行数与截断标记，并受控于 `execution_json` 16384 字节 CHECK 预算内）。
2. **富媒体 Markdown 与右侧分栏 Artifacts / Canvas 画布**
   - `app/ai-markdown.tsx`：新增代码块语言头与一键复制按钮、Markdown 表格一键复制（TSV 可直贴 Excel）。
   - `app/ai-artifact-canvas.tsx`：新增右侧可折叠画布，针对表格产物自动识别维度/数值列并复用系统零依赖森林绿动态图表（`AnimatedBarTrendChart` / `InteractiveDonutChart`）支持「趋势/对比图 · 占比分布 · 明细表」切换；针对长篇回复支持独立分栏阅读与一键导出 `.md` / `.html`。
3. **`/` 快捷命令、`@` 业务上下文引用与上下文容量计量**
   - `app/ai-composer-mentions.tsx`：输入 `/` 唤起角色预设/快捷指令/Pi 技能菜单，输入 `@` 唤起业务模块与精确店名锚点菜单（label 命中优先排序，完整支持键盘上下/Enter/Esc）；Chat 输入栏展示最近估算上下文占用百分比。
4. **同轮只读工具并发执行与 Prompt Caching**
   - `backend/ai_assistant/chat.py`：非推广预检路径下，单轮多个只读工具通过有界线程池（上限 4 并发）+ `contextvars.copy_context()` 传播超时/取消预算并行执行，主线程按原序校验审计与组装帧。
   - `backend/ai_assistant/provider.py` & `model_capabilities.py`：Anthropic 协议长系统提示与工具列表末尾注入 `cache_control: {"type": "ephemeral"}`；`usage_numbers()` 与前端「执行详情」新增统计并展示 `缓存命中 Token`。

---

## 二、验证与检查证据

- **Django 系统与迁移检查**：`manage.py check` 0 问题；`manage.py makemigrations --check --dry-run` 输出 `No changes detected`。
- **Django AI 单元测试**：共运行 103 项测试全部通过（102 通过、1 项环境跳过；含新增 `test_workspace_upgrade_w1_w2.py` 6 项核心回归：自然语言记忆召回与偏好注入、钉钉会话默认隔离/全文检索/重命名、Pi 会话重命名/搜索、`anthropic_budget` 思考档位与 Prompt Caching、`on_thinking` 不泄露推理原文、多线程只读工具并发与交错步骤保留）。
- **Worker SSE 流式单测**：`tests/ai-chat-stream.test.ts` 7/7 通过。
- **生产边界与构建验证**：`npm run check:backend-boundary` 820 模块 0 违规；`vinext build` 构建通过；改动 `app/` 与 `lib/` 文件 0 TypeScript 错误。
- **Playwright 真实浏览器 E2E（含 `file:///` 协议验证）**：
  - `tests/ai-workspace-upgrade-w1-w2-browser.test.mjs`：通过（同步导出并验证离线交互式 HTML 零 `pageerror`）
  - `tests/ai-chat-controls-and-image-drop-browser.test.mjs`：通过（零回归）
  - `tests/ai-conversation-mode-browser.test.mjs`：通过（零回归）
