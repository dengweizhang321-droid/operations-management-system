# AI 助理全功能实测排查与候选修复记录（2026-12-04）

- **开发分支 / Worktree**：`codex/ai-chat-fixes-20261204`（`D:\codex-worktrees\ai-chat-fixes-20261204`，基于最新 `origin/main` `ba705ead`）
- **交互式离线预览 HTML**：[AI助理修复与排查预览.html](./AI助理修复与排查预览.html)（单文件内嵌样式、脚本与合成演示数据，不连接生产库或付费模型，支持 Windows `file:///D:/...` 直接打开）
- **当前状态**：**候选开发已完成（尚未合并 `main`、尚未准备生产制品、尚未发布上线或修改生产数据库模型配置）**，等待用户审阅并明确授权后按规范执行后续步骤。

---

## 一、线上实测与四大问题根因结论

在本地运行页面 `http://127.0.0.1:3000` 对「对话」「智能体」「/技能」「思考强度」「扩展工具 6 子页」「跨页 AI 抽屉」及「模型配置」进行了只读交互与真实问答全流程实测（`GPT` 模型问答与智能体 7 平台销售汇总分析均真实跑通）。核心根因定位如下：

### 1. 为什么报 `对话上下文超过模型配置预算，执行已暂停。请先核实原操作，不要重发原任务。`？
- **配置层直接原因**：当前启用的 `GPT`（`gpt-6.2-sol`）模型配置为 **`上下文窗口 = 128,000`**，但同时配置了过大的 **`最大输出 Token = 65,536`**。按 `backend/ai_assistant/provider.py` 预算公式：
  $$\text{可用输入预算} = 128{,}000 - 65{,}536 - 6{,}400(\text{5\% 安全余量}) = \mathbf{56{,}064}\text{ Tokens}$$
  按保守 UTF-8 估算（约 2 字节/Token），整个系统提示词 + 中央工具 Schema 目录 + 多轮吉客云 30 天直饮机销售查询明细仅剩约 112 KB 空间，执行第 2~3 轮工具查询后即触发本地预算拦截 `ai_context_budget_exceeded`。
- **代码层交互缺陷**：
  1. `ai_context_budget_exceeded` 是在向供应商发出请求**之前**的本地 400 预算拦截，根本不存在未核实的外部操作，但前端统一拼接了误导性的 `请先核实原操作，不要重发原任务。`，且无一键「新建对话 / 去模型配置」出口；
  2. 后端 `pi_workspace.usage_record` 未输出 `contextWindowTokens` 与估算输入上下文比例，前端 `extractPiContextPercent` 读取不到字段，导致智能体运行中、完成后乃至因预算超限暂停时，右下角始终显示 **`上下文 0%`**。

### 2. 为什么 `/技能` 等 AI 浮层打开后无法关闭？
实测 100% 复现了 `ComposerSuggestionMenu`（`/技能 与快捷指令` 弹层）的四条关闭死路与跨会话锁死缺陷：
1. 弹层右上角 `Esc 关闭` 原为静态 `<small>` 标签，点击无任何响应；
2. 缺少外部区域点击监听（Click-Outside），点击页面空白处不会关闭；
3. `Escape` 键监听仅绑定在 `<textarea>` 上，一旦输入框失焦或被禁用（如会话进入 `frozen` / `busy` 态），按键盘 `Escape` 完全失效；
4. 底部 `/技能` 按钮无 Toggle 切换关闭逻辑；且点开 `/技能` 后切换到历史冻结会话，输入框被 `disabled` 而 `"/技能"` 文本残留，导致弹层永久卡死在屏幕中央无法关闭；
5. 此外，普通对话右侧 `ⓘ 对话详情` 抽屉原先使用 `position: absolute` 覆盖在主栏右侧，打开时会遮挡底部输入框右侧的模型、Thinking 与发送按钮。

### 3. 为什么思考强度只有 `Auto`，能否设置其他思考强度？
- **完全可以开启多档思考强度（`Minimal / Low / Medium / High / Extra High / Max`）**。
- **当前仅显示 `Auto` 的原因**：在 AI 管理后台中，`GPT`（`gpt-6.2-sol`）模型的 **`推理参数格式（reasoningFormat）`** 当前选为默认的 `保持原有方式 / 供应商默认 ("default")`。服务端 `thinking_levels_for_model` 遵循“不按模型名称猜测能力”原则，仅当管理员在模型配置中显式将「推理参数格式」设为 **`Reasoning effort`**（OpenAI / GPT 推理模型标准参数）或 **`Thinking 开关`** 时，才会向前端开放自定义档位。
- **代码层同步修复的漏传缺陷**：原先智能体模式在新建空白对话（`!detail`）发送首轮任务时未将已选的 `draftThinking` 传入 `POST /api/ai/pi/sessions/<id>/messages`，且从高档位切回 `Auto` 时未携带重置标记，本次已前后端同步打通。

### 4. 智能体顶部冗余内容与全功能实测额外发现的问题
- **第二张截图红框内的顶部冗余**：未限定店铺时的常驻提示 `当前环境未限定店铺，查询仍受账号数据权限约束`、新建与切换会话残留的 `新环境已创建。请填写本轮任务。` 灰条、空态下突兀的 `▶ 执行步骤 (1)`（`#1 session_created`），以及切换执行权限或点 `ⓘ` 时在聊天区顶部展开的 7 个工程调试折叠栏（`上下文恢复清单`、`执行模式与计划`、`协作代理`、`会话历史与思考`、`Skills 状态与诊断`、`环境与依赖`、`公开联网研究`）。
- **全功能实测额外发现的 2 个问题**：
  1. **智能体顶栏状态胶囊一直显示 `尚未启动`**：普通 `prompt` 任务未执行独立 `workspace:init` 时，`workspace.status` 保持初始 `uninitialized`，导致即使智能体正在运行或已完成输出，顶栏胶囊仍显示 `尚未启动`；
  2. **默认对话模型仍指向失效的 `OpenCode Go`**：实测普通对话默认选中 `OpenCode Go` 时，2 秒内触发远端断流进入 `供应商执行结果未知`，手动切换为刚配置好额度的 `GPT` 后流式对话与智能体分析均稳定成功。建议在后台将 `GPT` 点击「设为默认」。

---

## 二、本次代码修改清单

| 文件路径 | 修改说明 |
| --- | --- |
| `app/ai-composer-mentions.tsx` | 右上角升级为可点击 `Esc 关闭 ×` 按钮；新增全局 `pointerdown` 外部点击关闭与全局捕获阶段 `Escape` 键关闭 |
| `app/ai-composer-controls.tsx` | `ThinkingControl` 在模型未开启推理参数格式时展示清晰开启说明，并为管理员提供 `去模型配置 ›` 快捷入口 |
| `app/ai-chat-workbench.tsx` | `/技能` 按钮支持再次点击切换关闭；输入框禁用/阻塞或切换会话时自动收起斜杠菜单并清理孤立 `"/技能"`；`对话详情` 支持 `Escape` 关闭 |
| `app/ai-pi-agent-view.tsx` | 移除顶部未限定店铺提示、新建环境冗余 `notice` 与空态 `session_created` 步骤；修复斜杠菜单全部关闭路径与跨会话残留；优化 `ai_context_budget_exceeded` 提示文案并附 `新建对话 / 去模型配置` 按钮；修复顶栏状态胶囊显示 `已连接 / 排队中 / 执行中` 及上下文百分比同步；打通新建与空闲会话 `thinkingLevel` 传递；`ⓘ 对话详情` 统一为右侧简洁侧栏 |
| `app/ai-pi-workspace.tsx` | `extractPiContextPercent` 支持读取 `usage.latestContext` 与最新派发 Token 占比；新增 `hideDiagnostics` 在统一对话壳下隐藏顶部 7 个工程调试折叠栏（保留计划批准条与待答问卷） |
| `app/ai-model-generation-fields.tsx` & `app/ai-assistant-view.tsx` | 模型配置表单实时计算并展示「估算可用输入预算 Token」，预算偏紧时提示并提供一键设为 `256,000` 窗口 / `16,384` 最大输出快捷按钮 |
| `app/ai-chat-workbench.css` & `app/ai-pi-agent.css` | 宽屏下右侧 `对话详情` 改为 flex 并排不遮挡底部输入区右侧按钮；补充斜杠菜单关闭按钮、冻结操作栏与计划就绪条样式 |
| `backend/ai_assistant/pi_gateway.py` & `pi_workspace.py` | 模型派发账本保存 `context` 窗口估算元数据，`usage_record` 输出 `latestContext` 供前端实时展示智能体上下文占用百分比 |
| `backend/ai_assistant/pi_service.py` | `prompt()` 支持可选 `thinkingLevel` 参数校验与落库，确保新建智能体对话首轮思考强度即刻生效 |
