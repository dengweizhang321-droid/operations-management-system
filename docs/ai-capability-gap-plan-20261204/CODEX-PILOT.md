# Codex 作为 Agent 第二引擎：试点方案（2026-12-04）

状态：方案 v1.1，未开工；已经独立反审，按第六节修订。用户 2026-12-04 指示"做 Codex，先不做 Claude Code"，并明确不开 root。
源码基线 `origin/main` `5d5ec492`。本机已装 `codex-cli 0.172.0`，npm 最新为 0.174.0。

## 一、目标与范围

**目标**：在 Agent 里多一个可选引擎"Codex"。用同一批真实任务和 Pi 对比结果质量、耗时和花费，再决定是否完整接入。

**试点做**：
- 新建 Agent 会话时可选"Pi / Codex"，同一会话的引擎固定不变。
- Codex 能对话、多轮续接、读写工作区文件、执行命令、通过我们的数据接口（MCP）取业务数据。
- 页面上能看到过程：回复文字、执行的命令、文件改动和工具调用。
- 用量（token）记进现有派发账本。

**试点不做**（完整接入时再做）：
- 计划模式、问卷、子代理、会话树、插话和排队、业务写动作。
- 刷新后接回正在运行的一轮。试点只保证刷新后能看到已完成的轮次。
- 技能。
- 用户依赖安装。

## 二、关键约束和对应做法

### 1. 容器不联网，Codex 却要直接发 HTTP 请求

Pi 的模型调用经 `gateway-extension.mjs` 走标准输入输出，由 runner 和 Django 转发，容器可以完全不联网。Codex 没有这种扩展点，它直接向 `base_url` 发 HTTP 请求。

容器契约不允许任何宿主机挂载，只允许一个数据卷和 tmpfs（`backend/pi_runner/server.py:862-869`）。所以宿主机的套接字放不进容器。runner 和容器之间只有 `docker exec -i` 的标准输入输出（`server.py:175`、`workspace.py:289`）。`--network=none` 下，容器内的回环地址 127.0.0.1 仍然可用。

**做法**：runner 用 `docker exec -i` 在容器内起一个小转发程序。它监听容器内的 `127.0.0.1:<端口>`，把收到的每个 HTTP 请求编号后写到标准输出，交给 runner；runner 把响应写回标准输入，转发程序再还给 Codex。模型请求和 MCP 请求共用这一条通道。

runner 负责把请求包装成 Pi 网关现有的能力请求格式。这个格式要带 ownerId、epoch、requestId 等字段（`backend/ai_assistant/pi_gateway.py:51-66`）。runner 还要给每次模型请求生成一条派发记录的 requestId。

Codex 配置：
```
model_provider = "teruisi"
[model_providers.teruisi]
base_url = "http://127.0.0.1:<端口>/v1"
env_key = "TERUISI_LOCAL_TOKEN"   # 只对容器内转发程序有效的随机串，不是供应商 Key
wire_api = "responses"
```

供应商 Key 始终留在 Django，容器里拿不到。

**关掉供应商代为联网的工具**：Responses 原生模型可以用 `web_search` 这类托管工具，由供应商代为上网，这会绕过 `--network=none`。Codex 配置里要关掉这类工具，Django 入口也要拒绝 `function` 以外的工具类型。

### 2. Codex 只认 Responses 接口

当前版本的 Codex 只用 OpenAI Responses 接口（`wire_api = "responses"`）。我们的模型条目大多是 Chat Completions，或者 Anthropic 协议。

现有代码离"直通"还差不少：
- Django 现在不返回原始的流式事件。`provider_stream.py:84-97` 只解析文本增量和结束事件，再归一成 Pi 的消息格式（`provider_responses.py:112-143`）。Codex 需要原样的 `response.*` 流式事件，包括输出项、函数调用参数增量和推理内容。
- Pi 网关的模型请求只接受中央目录里的业务工具定义（`pi_gateway.py:97` 起）。Codex 自带的 shell、apply_patch 和 MCP 工具定义，需要另外定一套放行规则。

**做法**：在 Django 新增一个 Codex 专用的 Responses 入口。
- 第一步，只支持模型条目本身是 Responses 模式（`openaiApiMode=responses`，`provider.py:131`）的情况。把请求原样转给供应商，流式响应原样转回，只做三件事：鉴权、拒绝托管工具、记录用量。
- 第二步（视试点结果）：写转换层，让 Codex 能用 Chat Completions 或 Anthropic 条目。

**建议试点先只接一个 Responses 原生的模型条目**，转换层放到第二步。

### 3. 权限：不开 root，不开审批弹窗

- 容器沿用 Pi 的隔离：非 root（65532）、只读根文件系统、无网络、资源上限不变。
- Codex 自带的沙箱需要用户命名空间，在我们的容器里起不来。试点直接用 `--dangerously-bypass-approvals-and-sandbox`。官方说明这个选项"仅用于外部已隔离的环境"，我们的容器正是这道外部隔离。
- `CODEX_HOME`（会话文件）放在持久卷里，但卷对容器内的命令可写，模型可能改动自己的会话记录。试点里接受这一点：它只影响本会话，权限和店铺范围仍由 Django 每次重新判定。
- 业务写动作在试点里不开放。MCP 只暴露只读工具。

### 4. 取业务数据

现有的 MCP 端点（`app/mcp/route.ts`）不能直接用。它在 Worker 上，容器访问不到；它用一个全局令牌，身份固定为管理员（`route.ts:171-195`），会绕过发起人自己的权限和店铺范围。

**做法**：Codex 的 MCP 服务器配置为 `http://127.0.0.1:<端口>/mcp`，同样走第 1 点的转发通道。runner 把 MCP 的 `tools/list` 和 `tools/call` 包装成 Pi 网关现有的工具请求。Django 用**本轮发起人的身份**，复用 Pi 已有的工具目录和选择判定（`pi_gateway.py:232-245`），只开放 Pi 已经能用的那批只读工具。

### 5. 过程显示与续接

**运行方式**：优先评估 `codex app-server`（标准输入输出上的 JSON-RPC）。它比 `codex exec --json` 更方便做多轮续接和中途停止。不合适就退回 `exec --json` 加 `exec resume <会话 id>`。

**事件**：runner 把 Codex 的事件转换成现有的 `PiEvent` 写进事件表。前端要改两处：
- 现在的工具开始和结束事件只保存工具名（`pi_worker.py:253`），命令文本和文件差异会丢。要扩展事件数据，并在过程区（`ai-pi-agent-view.tsx:503`）渲染出命令和改动摘要。
- 最终回答的入库校验和 Pi 的文本结束事件绑在一起（`pi_public_text.py:41-60`），要确认 Codex 的回答能通过，必要时给 Codex 加一条单独的分支。

**存引擎类型，不加迁移**：会话表没有能放引擎类型的空闲字段。`selection_json` 和 `scope_json` 由触发器保证不可改（迁移 0084），还参与能力哈希（`pi_native.py:126`）。所以引擎类型写进会话首个操作的 `PiOperation.payload_json`（已有 thinkingLevel 先例），Codex 的会话 id 存在 runner 的工作区记录里。代价是按会话查引擎类型时要多查一次首个操作。

## 三、工作量与分步

| 步 | 内容 | 涉及 | 迁移 |
| --- | --- | --- | --- |
| 1 | 镜像：在 Pi 镜像里加装锁定版本的 Codex（建议固定 0.174.0），按现有 `runtime-lock.json` 的方式校验摘要 | `containers/pi-agent/` | 无 |
| 2 | runner：新增 Codex 启动器（先评估 `app-server`）、容器内转发程序和标准输入输出多路复用、请求包装、事件转换 | `backend/pi_runner/`、`containers/pi-agent/` | 无 |
| 3 | Django：Codex 专用 Responses 入口（流式原样透传、拒绝托管工具、记用量）、Codex 工具定义放行规则、MCP 包装（按发起人身份）、引擎类型存首个操作 | `backend/ai_assistant/pi_*.py`、`provider_stream.py` | 无 |
| 4 | 前端：新建会话时选引擎；Codex 会话隐藏不支持的按钮（计划、子代理、插话、会话树）；过程区显示命令和文件改动 | `app/ai-pi-agent-view.tsx` 等 | 无 |
| 5 | 对比：用户挑 2～3 个平时的真实任务，在 Pi 和 Codex 上各跑一次，记录结果质量、耗时、token | 用户操作 | — |
| 6（视结果） | 转换层：让 Codex 能用 DeepSeek 等 Chat Completions / Anthropic 条目 | `backend/ai_assistant/` | 无 |

规模估计：第 1～4 步大约相当于第一、二批加起来的 2 倍。反审后上调，因为转发通道、流式透传和前端事件展示都比初稿估计的多。第 6 步另算，和第 1～4 步规模相近。

发布方面：涉及新镜像和 runner，要走现有的 Pi 升级流程（`PreparePiUpgrade` / `UpgradePi`），比普通 Django/Worker 发布多一步。

## 四、风险

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| Codex 自带沙箱与容器冲突 | 命令无法执行 | 改用 `danger-full-access`，由容器负责隔离 |
| Codex 版本升级改了事件格式或配置项 | 事件转换失效 | 镜像固定版本；升级走 Pi 镜像升级流程 |
| 容器内存 1GB、进程数 128 对 Codex 不够 | Codex 跑不起来或被杀 | 第 1 步先实测；不够就只给 Codex 会话放宽上限，需要同时改容器校验（`server.py:866`） |
| 只读根文件系统、`/tmp` 不可执行 | Codex 写缓存或临时文件失败 | `CODEX_HOME`、临时目录都指向工作区卷 |
| Codex 系统提示词长 | 每轮 token 比 Pi 高 | 对比时一并记录花费 |
| 能力令牌有效期短于长任务 | 长任务中途鉴权失败 | 核对现有令牌有效期，必要时按轮续签 |
| 托管工具绕过隔离联网 | 数据外泄 | 配置关闭，并在 Django 入口拒绝 |
| 只接 Responses 原生条目，用不了 DeepSeek 等 | 试点可选的模型少 | 第 6 步补转换层；先看 Codex 在原生模型上是否值得 |
| 两套引擎长期维护 | 维护成本翻倍 | 试点结果不明显好于 Pi 就停 |

## 五、用户确认（2026-12-04）

1. 模型：现有 OpenAI 模型条目来自中转 API；有官方 API 更好。开工第 1 步先核实该中转是否支持 `/v1/responses` 及其流式事件；不支持就需用户提供官方 API，或先做第 6 步转换层。
2. 顺序：第一批 → 第二批 → Codex 试点，依次做，不并行，避免服务器过载。
3. 对比任务：直饮机近 30 天分析；近 30 天吉客云项目数据分析。

## 五-附、原待确认事项

1. 试点第一步用哪个模型：现有模型条目里有没有 OpenAI，或者兼容 Responses 接口的条目？如果没有，要先加一个，或者直接做第 6 步的转换层。
2. 试点排在第一、二批之后，还是和第二批并行？两者改动的文件基本不重叠。
3. 对比用的 2～3 个真实任务，由你来挑。

## 六、反审记录（2026-12-04，独立 Opus 上下文）

| 级别 | 意见 | 处理 |
| --- | --- | --- |
| 严重 | 容器不允许宿主挂载（`server.py:862-869`），套接字放不进去 | 已核实；改为容器内转发程序，经 `docker exec -i` 的标准输入输出回 runner |
| 严重 | Responses 直通缺口大：Django 不回原始流式事件，Pi 网关只放行业务工具，需要 runner 包装能力请求 | 写进第二节第 2 点，规模上调 |
| 严重 | 托管工具（如 web_search）会让供应商代为联网，绕过隔离 | 配置关闭，Django 入口拒绝 |
| 一般 | 前端要改：工具事件只存名字，回答入库校验和 Pi 绑定 | 写进第 5 点和第 4 步 |
| 一般 | 会话表没有可用的空闲字段 | 改为存进首个操作的 payload，免迁移 |
| 一般 | 身份判断正确，可复用 Pi 的工具判定 | 维持 |
| 建议 | 补风险：内存和进程上限、只读文件系统、提示词长、令牌有效期、会话文件可被改 | 已补进风险表和第 3 点 |
| 建议 | 评估 `codex app-server` | 写进第 5 点 |

## 七、本机探针结果（2026-12-06）

用户在 AI 管理页实测：现有 GPT 中转接口按 Responses 协议**普通连接、非流式工具闭环、SSE 工具闭环均通过**（模型 `gpt-6.2-sol`）。试点第一步不需要格式转换层。

本机用 `codex-cli 0.172.0` 对接本地假 Responses 端点（不发真实请求）实测：

| 项 | 结果 | 对方案的影响 |
| --- | --- | --- |
| 自定义 provider | `model_provider` + `[model_providers.x] base_url/env_key/wire_api="responses"` 可用；请求打到 `<base_url>/responses`，带 `Authorization: Bearer <env_key 的值>`，`Accept: text/event-stream` | 第二节第 1 点的配置写法成立 |
| 请求体 | `stream:true`、`store:false`、`tool_choice:"auto"`、`parallel_tool_calls:true`、`include:["reasoning.encrypted_content"]`、`reasoning:{summary:"auto"}`、`prompt_cache_key=线程 id` | Django 入口需原样透传这些字段；`store:false` 下不会用 previous_response_id |
| 工具 | `exec_command`、`write_stdin`、`request_user_input`、`view_image`、`multi_agent_v1`（namespace）、`get/create/update_goal`、托管 `web_search` | Pi 网关"只放行业务工具"的规则要为这组 Codex 内置工具另定放行表 |
| 关闭托管联网 | 顶层 `web_search = "disabled"` 后请求里不再带 `web_search`（写在 provider 表下会被忽略并报警告） | 第二节第 1 点"关掉托管工具"可行；Django 入口仍需兜底拒绝非 function 类型 |
| 工具闭环 | 模型返回 `function_call(exec_command)` → Codex 本地执行 → 下一请求带 `function_call_output` → 模型回答，全程正常 | 无需改 Codex |
| `--json` 事件 | `thread.started{thread_id}`、`turn.started`、`item.started/completed`（`command_execution` 含 command/aggregated_output/exit_code，`agent_message` 含 text，`error`）、`turn.completed{usage: input/cached_input/cache_write_input/output/reasoning_output tokens}` | 第二节第 5 点的事件转换可以按这组类型写；用量字段可直接入账 |
| 续接 | `codex exec resume <thread_id> "<下一句>"` 带全部历史，`prompt_cache_key` 不变 | 会话 id 用 `thread_id`；缓存可跨轮命中 |
| 非交互 | 必须把 stdin 接到空（否则等待 stdin 直到超时）；`--skip-git-repo-check`、`--dangerously-bypass-approvals-and-sandbox` 可用 | 启动器写法确定 |
| 规模 | 每轮固定开销约 2.1 万字符开发者提示 + 2.0 万字符工具定义（约 1 万 token）；单线程 CODEX_HOME 约 3.2MB | 风险表"提示词长"成立，对比任务时记费用；卷空间不是问题 |
| 模型元数据 | 未知模型名会报"Model metadata not found"并用默认值 | 配置里补 `model_context_window` 等，或接受默认 |

容器内实测（2026-12-06，一次性探针镜像，已删除）：以现有 Pi 镜像为底，加入 `@openai/codex@0.172.0-linux-x64` 的静态 musl 二进制（`codex`、`codex-code-mode-host`、`rg`，解包共 429MB），**完全按 `backend/pi_runner/server.py` 的 `container_args` 参数**运行（`--network=none --read-only --user=65532:65532 --cap-drop=ALL no-new-privileges --memory=1g --pids-limit=128`，tmpfs `/tmp` noexec，卷挂 `/workspace`），容器内起本地假 Responses 端点：

- Codex 正常启动、完成工具闭环，`exit 0`；命令以 `/usr/bin/bash -lc` 执行，身份 `uid=65532`，能写 `/workspace`。
- `HOME`、`CODEX_HOME`、`TMPDIR` 全部指向卷内目录即可，只读根文件系统和 noexec `/tmp` 不影响。单线程 CODEX_HOME 约 1.9MB。
- 峰值内存约 46MB（假模型，不含真实推理期间的上下文），1GB 上限充足。
- 容器内回环地址可用，证实第二节第 1 点"容器内转发程序监听 127.0.0.1"的做法可行。

结论：镜像层面没有阻断。镜像会增大约 430MB（现 Pi 镜像 842MB）。

## 八、对标官方客户端（2026-12-07 用户确认）

试点上线后对比试跑通过（直饮机、吉客云各一次，Codex 均完成）。用户定方向：Pi 能力仍在调整，暂不改；Codex 对标官方客户端。依据 codex-cli 0.172.0 源码和官方文档核实，分两批施工，每批单独上线。

### 第一批：显示与配置

| 项 | 改法 |
| --- | --- |
| 回答排版 | Codex 回答改用 Pi 现有的 `AiMarkdown`（`skipHtml`，图片不加载），替换纯文本 `<pre>` |
| 提示与失败区分 | 按 0.172.0 规则：只有 `turn.failed` 算失败；`item.type=="error"`（配置/废弃/改路由提示）和顶层 `error` 记为提示，前端显示"提示"而非"执行异常"。删掉已废弃的 `[features].multi_agent` 等配置 |
| 思考摘要 | 打开 `model_reasoning_summary`，取消 `hide_agent_reasoning`；`item.completed{reasoning,text}` 落为摘要事件并在执行步骤显示。只显示摘要，不显示原始推理；exec 模式没有逐字流 |
| 模型参数 | 每轮生成模型目录 JSON，经顶层 `model_catalog_json` 声明 `operation-model` 的上下文窗口、支持的思考档位、摘要能力，消除"未知模型，按默认"提示 |
| 思考档位生效 | Django 下发 `thinkingLevel`、runner 只读 `reasoningEffort`，字段对齐 |
| 价格 | 不改代码，用户在 AI 管理 → 模型 → 单价填写 |

开工前用真实容器实测：模型目录在 0.172.0 的确切格式、中转是否返回推理摘要。

### 第二批：子代理、技能、排队续问

| 项 | 用户决定 |
| --- | --- |
| 子代理 | 开启官方子代理，并发上限 4（`agents.max_concurrent_threads_per_session`）。Django "同一操作只允许一个模型派发"的栅栏放宽到不超过上限；执行步骤显示 `collab_tool_call`。费用最多约 5 倍；容器 1 CPU/1GB 内存，实测不够时调到 2GB 并告知用户 |
| 技能 | 使用 Codex 自带系统技能（create-statusline、imagegen、openai-docs、review-agent、skill-creator、skill-installer），不放 Pi 技能包。容器目前不联网，imagegen 和 skill-installer 暂时用不了。每轮仍清空 `skills/` 下非系统内容，模型写的技能不跨轮保留 |
| 插话 | A：排队续问。运行中可发消息，本轮结束后自动接着处理。真正的运行中插话要改用 app-server 的 `turn/steer`，以后单独立项 |

### 后续需求（未立项）

用户后续需要联网和 AI 生图。这会改变容器 `--network=none` 的隔离前提，以及"业务数据不出系统"的边界，需要单独做方案：联网范围、出站白名单、生图接口与费用。

### 数据库连接预算（G5，复审记录，2026-12-07）

子代理并发（上一节"子代理"项）让一个 Codex 操作峰值同时占用约 12 条数据库连接：`pi_worker.perform()` 主线程 1 条、该操作的心跳续签线程 1 条，加上 `CodexBridgeConcurrency` 池内最多 5 个并发模型派发各自的工作线程（每个用完即 `connections.close_all()`，池本身复用线程，不是每次派发新开线程），再加上这 5 个并发请求各自在 `transport.py` 开的 `_SocketCancellationWatch` 取消检查线程各自的连接。按复审意见不改设计；仅记录预算，供容量规划和未来排查连接数异常时参照。池工作线程用完即关的行为已核实（`CodexBridgeConcurrency._run` 的 `finally` 调用 `connections.close_all()`），不是本项新增修复。
