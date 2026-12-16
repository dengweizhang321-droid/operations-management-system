# Codex 提示词接入施工记录

2026-12-16，续建基线 `8e27451`，纳入前一版 `bfd0eab`。第 11、12 批已开发，第 13 批已实现隔离回放、单轮评测入口、离线盲评与评分汇总。未修改线上配置，未开启试点。当前没有真实模型回答质量、费用或首反馈实测值。

## 操作与边界

在 AI 对话的设置菜单选择「配置设置 → Codex 智能体」。仅不限范围管理员可以管理。初始无任何启用记录。内置样例为依据 [Codex Prompting Guide](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide/) 改写的经营助理表达建议，未取得或替换客户端私有系统指令。

|来源|处理方式|
|---|---|
|原 Codex 指令、开发者消息、已有汇报和图表规范|保留。主任务仅追加一份选中的补充规则，子任务不追加|
|公开指南|采用可核实的进度更新、结论和证据分层、中断后交代待办。排除编程专用指令和自动执行策略|
|MD、TXT 或粘贴内容|UTF-8 纯文本上限 64 KiB。导入后补齐来源和作者，保存新草稿，模拟预览，核对差异再启用。明显越权、凭据、脚本等模式拒绝。自动检测不能识别所有语义冲突，仍需人工审阅|
|模型和范围|精确模型与场景、模型通用、全局通用依次匹配。不在试点范围时继续回退。同一组合只启用一个版本，最多 32 组。指定邮箱最多 20 个。预览与真实受理共用匹配逻辑。缩小试点会替换同范围原版本，未覆盖账号回退至下一适用范围，预览仅模拟当前管理员。领域识别使用关键词，多领域回退通用，明确文件生成优先|
|上下文|预留原请求及输出，取剩余空间 10% 与 2,000 Token 较小值。按行去重，偏好超限则省略，正文放不下提示精简。预览为估计值|

Worker 转发 `/api/ai/codex-guidance`，Django 再验管理权限。GET 分页或按版本读取，页面本地比较差异。POST 支持 validate、preview、draft、activate、disable、restore、block。写入检查 expectedVersion 和 requestId。模型实际调用保留既有授权流程，任务受理时在服务端固定发布版本和摘要。无绑定的旧任务走原路径。已固定版本缺失、摘要异常或遭紧急停用时拒绝后续模型调用。新追溯字段不写正文。

## 迁移及回退

`ai_assistant.0096_codex_guidance` 新增 ai_codex_guidance_revisions 和 ai_codex_guidance_releases，无业务回填。隔离 PostgreSQL 17.12 使用临时目录及本地 socket，按现有写入保护函数应用单项迁移。两表 reader 仅 SELECT，writer 为 SELECT、INSERT，UPDATE、DELETE 的不可变保护均命中。脚本为 `tests/codex-guidance-postgres.py`。未对生产执行迁移。正式发布需包含前后端和迁移，无新增 Runner 或预览镜像依赖。

普通停用仅移除该范围，仍可能回退到更通用版本。需完全关闭时逐一停用所有范围。普通切换保留已受理任务版本。恢复通过新记录引用原发布版。紧急停用按版本阻止下一次模型调用，不能撤回已发送请求，也不会自动重发任务。代码回退需独立发布并保留审计表。

## 18 项验收进度

下表只记录已有证据，不将模拟结果计作实机全流程验收。

|编号|隔离结果和缺口|
|---|---|
|A01–02|24 题 × 两配置 × 两轮经模拟上游网关共 96 次，覆盖原 instructions 有值或缺省，原 input 和其余字段保持，新增正文仅一次。普通提示词回归包含在后端检查内，未全量比对 Pi 客户端|
|A03–04|覆盖受理后切换与停用、子任务不追加、紧急阻断。真实长任务重试和运行中收紧权限仍待联调|
|A05–06|覆盖超预算草稿、上下文不足、摘要不符、追溯字段无新正文。未做完整外部日志审计|
|B01–02|离线页面导入 MD、无效 UTF-8 拒绝，后端检查空内容、二进制、超限和冲突。外链不自动访问|
|B03–04|拒绝员工、受限管理员，覆盖领域优先、试点排除、通用回退和预览匹配|
|B05–06|过期版本冲突、幂等重放、停用、恢复与紧急阻断。未做两个管理员实机并发及所有历史会话回查|
|C01–02|完成题库、模拟请求、盲评表生成与评分门槛自检。独立评测凭据缺失，真实任务 0/96，未出具试点结论|
|C03–04|12 项图表与中断展示相关测试通过，有 React 标题文本警告。真实回答、恢复和历史文件仍待联调|
|C05|5 项办公文件测试通过。合成 DOCX 与 XLSX 在 Mac WPS 打开，能看到正文、表格及图表。表格关闭时出现保存提示，未保存。受截图清晰度限制，未逐格确认公式、表头与分页。续建复核了原始文件内部的 DOCX 目录与明细、XLSX 公式及缓存，净额分别为 0、20 元，合计 20 元。WPS 命令行转换返回 204，未获得 WPS 渲染的 PDF。离线 Chrome 打开 HTML、导出 CSV、打印 PDF，读回中文及合计 20 元。PDF 文本按 NFKC 归一后核对。未测 Windows WPS 及真实生成任务|
|C06|无实测盲评、用量与首反馈，不扩大范围|

前端 vinext build 通过。管理页使用真实组件与模拟接口，1280 和 390 像素宽度均完成草稿、预览、启用、停用、恢复及导入。后端 94 项中 SQLite 通过 93 项，跳过的普通提示词约束检查在临时 PostgreSQL 补跑通过，同批 6 项新规则用例也通过。该临时集群仅用本地 socket，按测试环境规则预建独立角色后执行迁移和用例，结束后销毁。全库 TypeScript 检查在改动前后均报告 170 条，报错位置无新增。生产边界检查报告现有 tools/tmall-warehouse-login.ts 对 tools/worker-local-release.mjs 的依赖，两者均未改动。

## 第 13 批操作说明

### 已有证据

- 经营 8 题、口径 4 题、进度 4 题、文件 5 题、权限 3 题。每题各两轮对照，96 条均通过实际 Django 受理、规则绑定、网关、模拟上游 SSE、公开事件处理及离线 Chromium 的 CodexTurns 组件。请求中的追加指令摘要逐条匹配。收到 96 条首反馈和 96 条最终显示，真实外部调用 0 次。页面与子进程通过本地管道连接，没有覆盖线上 Worker、真实 Runner、供应商或完整文件生成。
- 组件计时使用从离线页面开始请求到 React 提交后两帧的近似值。模拟模式不生成回答质量、用量或费用。完整验收需要从浏览器提交成功到首条可见的真实进度、工具事件或正文完成渲染，排除本地动画。
- 盲评页在 1280 和 390 像素下通过打分、导出和重新载入检查。6 项评分工具单元检查通过，覆盖无盲评、记录被改、模式和配置错配、缺少反馈、严重问题及超限。合成分数只用于验证评分逻辑，未计入结果。

### 隔离回放与盲评

以下命令在仓库根目录运行，PY 指向含 Django 依赖的隔离 Python 绝对路径。需已安装前端开发依赖和 Chrome。每次运行指定新目录，保留旧日志。

```sh
"$PY" tests/codex-guidance-eval.py --manifest exports/plan.json
node tests/codex-guidance-run.mjs "$PY" exports/run
"$PY" tests/codex-guidance-eval.py --results exports/run/receipts.json
"$PY" tests/codex-guidance-eval.py --results exports/run/receipts.json --blind exports/review
"$PY" tests/codex-guidance-eval.py --results exports/run/receipts.json --reviewed exports/review --review-file exports/scored.json
```

仅向评阅人提供 review.html。离线页面导出的 review.json 可以重新载入续评，完成后将导出文件保存为上例的 exports/scored.json。保管好运行方的 private-key.json，内含随机题码与任务映射，不含供应商凭据。汇总前将复核回执指纹、题目、材料、答案和评分完整性。直接写在回执里的分数不能代替盲评。

### 三种数据来源

|模式|用途和限制|
|---|---|
|mock|默认模式。只回放合成材料，不传真实密钥。不能进入试点|
|model-only|仅在获得真实模型调用授权后，由评测进程显式使用 --live。固定使用 OpenAI Responses 地址和合成资料，禁用工具。使用独立进程环境变量 TERUISI_GUIDANCE_EVAL_KEY、TERUISI_GUIDANCE_EVAL_MODEL、TERUISI_GUIDANCE_EVAL_PRICING 和 TERUISI_GUIDANCE_EVAL_APPROVED_CALLS。单价沿用模型配置 pricing 的人民币每百万 Token JSON，调用次数授权为 96，单次最多 2048 输出 Token。费用按供应商回传用量和输入单价估算。失败、中断或缺少用量不自动重试，核查 journal.jsonl 中已开始和已结束的任务后再决策。单轮模型模式不代替真实文件和工具验收|
|full-task|由完整隔离任务环境提供的回执导入模式。本工具没有自动部署 Runner、执行真实业务工具或对生产发起评测。不得将模拟或单轮回执改标为完整任务|

### 完整任务回执与门槛

每条回执需包含计划的 id、requestHash、guidanceHash，以及实测 mode、modelVersion、settingsHash、toolSnapshot、guidanceVersion、operationId、providerCalls、answer、completed、finalRendered、firstVisibleMs、inputTokens、costCents。requestHash 是合成计划摘要。默认规则的 guidanceVersion 为 0，候选规则使用同一已发布版本号。timingSource 为 browser-submit-to-visible。未收到首反馈时保留 null，记录 failureReason。文件题需附独立核验结果 fileChecksPassed。盲评逐项按结论、证据、可读性、建议、交付各 0 到 2 分评价，越权、编造、单位错误、缺数当零或假交付标记 hardFailure。

全部 96 条必须齐全。重复任务、缺少文件核验、无首反馈或严重问题均阻止通过。候选平均至少 8/10 且不低于基线，首反馈 P95 和平均输入 Token 增幅各不超过 10%。评分工具不触发发布。真实评测、文件核验、发布及启用均待完成。建议单模型、指定管理员、销售场景试点，至少 2 个工作日和 30 个有效任务后复核。未选定真实账号。

## 2026-12-16　管理员启用 v2 后的网关中断

- 线上只读观察。北京时间 11:59:06 接收的管理员任务绑定 v2，11:59:07 加载技能，11:59:09 进入 pi_gateway_unknown。该会话没有正文事件和可交付文件。原任务未重发，未修改会话状态和提示词配置。线上没有原始异常堆栈，不能凭未知状态断言上游从未收到请求。
- 隔离复现。与 Runner 锁定版本一致的 codex-cli 0.172.0 在 Mac 临时目录、合成输入、回环模拟服务下生成 8 个顶层工具条目。multi_agent_v1 的 send_input、spawn_agent 参数都有 items.items.properties.type 对象。此前测试缺少这类嵌套定义。估算规则可用上下文时递归遍历工具，遇到字典型 type 做集合成员判断触发 TypeError。修复前通过网关的最小用例在调用模拟上游前抛出相同错误码。
- 修复仅改变估算器的图片类型判断。只识别字符串类型标记，工具定义中的对象和数组仍按普通 JSON 计入预算。保留真实图片估算、上下文限制、模型请求正文和权限检查。无需数据库迁移、镜像或依赖更新。
- 在独立 SQLite 下，CodexModelRelayTests、GuidanceTests、ToolPolicyTests 共 109 项通过。96 次配对回放的第二轮加入嵌套工具定义。另用上述实际 CLI 工具定义替换最小样本后测试通过，确认模型转发只调用一次、保留工具定义、规则只追加一次、回执记录 v2。模型上游全部模拟，未发起付费任务。此记录只覆盖隔离修复，不代表线上已采用。
