# Codex 试点施工契约（2026-12-06）

状态：契约 v1.1，未开工。2026-12-06 用户已拍板 7.1、7.3、7.5（要逐字）、7.7，本版据此修订流式路径（D5、4.2a）。依据 [CODEX-PILOT.md](CODEX-PILOT.md) v1.1（含第六节反审、第七节探针）。源码基线 `origin/main` `34f3551e`，分支 `codex/ai-codex-pilot-20261206`。
行号均按该基线。本契约只定接缝和规则，不含实现代码。

## 〇、总体决策

| 编号 | 决策 | 理由 |
| --- | --- | --- |
| D1 | 运行方式用 `codex exec --json`，续接用 `codex exec resume <thread_id>`；不用 `app-server` | 探针只验证了 exec；app-server 的 JSON-RPC 面更大，试点不需要插话和中途注入 |
| D2 | Codex 会话复用同一镜像、同一 `container_args`。容器主进程由 `entrypoint.mjs` 按 `runner_init.engine` 分到 `codex-host.mjs`，经 `docker start --attach --interactive` 的 stdio 与 runner 长连；每轮由 host 起一个 `codex exec` 子进程 | `container_args`、inspect 契约、停机、回收和卷逻辑一字不改；不用每轮 `docker exec`，因为杀掉 exec 客户端并不会杀死容器里的进程，停止就做不可靠 |
| D3 | 容器内转发程序与 runner 之间**另定一套行格式**（`codex-bridge-v1`），不复用 Pi 的 `extension_ui_request/pi-gateway-v1` | Pi 协议是 RPC 包装在 UI 输入框里的，依赖 Pi 的 `ctx.ui.input`；Codex 侧没有 Pi 进程，硬套只会多一层伪装。runner→Django 方向**完全复用**现有 `pendingGatewayRequests` → `bridge()` → `pi_gateway.execute()` → `gateway_response` 链路 |
| D4 | 新增两种网关 kind：`codex_model`、`codex_mcp`；不改 `model`/`tool` 的现有语义 | 隔离 Pi 现有规则，Codex 的放行表单独审 |
| D5 | 网页逐字显示的增量**由 Django 在读供应商 SSE 时旁路产生**：每遇到 `response.output_text.delta` 就交给 Pi 现有的 `PublicText`，写成 `provider_text_delta`/`provider_text_end` 事件，前端沿用 `piLiveText` 轮询显示。发给 Codex 的那一份仍在回合结束后整段经 runner 回放 | 与 Pi 走同一条显示链路（Django 落库 → `/events` 轮询 → `piLiveText`），runner、容器协议、前端机制都不新增。Codex 0.172 的 `exec --json` 没有文本增量事件（见 4.2a），只有 `app-server` 有。为增量改用 app-server 会推翻 D1。Codex 本身晚拿到整段响应不影响页面显示 |
| D6 | 引擎类型写在会话首个 `PiOperation.payload_json.engine`；会话创建时先写到 `PiSession.request_digest` 绑定的 create 请求里并由首轮 prompt 固化 | 方案定"不加迁移"。见第四层 4.5 |

## 一、镜像层

### 1.1 改动文件
- `containers/pi-agent/runtime-lock.json`：新增 `codex` 节。
- `containers/pi-agent/build_image.py`：下载、校验、解包 Codex 平台包，放进 `.pi-build/codex/`；`REQUIRED_LABELS` 增加 `teruisi.pi.codex`；结果 JSON 增加 `codexVersion`、`codexIntegrity`、`codexBinarySha256`。
- `containers/pi-agent/Dockerfile`：COPY 二进制和新脚本，新增 LABEL。
- 新增 `containers/pi-agent/codex-host.mjs`、`codex-forwarder.mjs`、`codex-config.toml`（见第二层）。

### 1.2 runtime-lock.json 新增节（形状）
```json
"codex": {
  "version": "0.172.0",
  "package": "@openai/codex",
  "platformVersion": "0.172.0-linux-x64",
  "registryMetadata": "https://registry.npmjs.org/@openai/codex/0.172.0-linux-x64",
  "url": "https://registry.npmjs.org/@openai/codex/-/codex-0.172.0-linux-x64.tgz",
  "mirror": "https://registry.npmmirror.com/@openai/codex/-/codex-0.172.0-linux-x64.tgz",
  "integrity": "sha512-<实测填写>",
  "binaries": {
    "codex":                 {"path": "vendor/x86_64-unknown-linux-musl/codex/codex",                 "sha256": "<实测>"},
    "codex-code-mode-host":  {"path": "vendor/x86_64-unknown-linux-musl/codex/codex-code-mode-host",  "sha256": "<实测>"},
    "rg":                    {"path": "vendor/x86_64-unknown-linux-musl/path/rg",                     "sha256": "<实测>"}
  }
}
```
- 版本**固定 0.172.0**（探针已测版本），不跟方案表里"建议 0.174.0"。升级另走镜像升级。
- tarball 内实际路径以施工时 `tar -tzf` 为准，写入 `binaries.*.path`；`url`/`mirror` 的真实文件名同样以 `registryMetadata` 的 `dist.tarball` 为准。
- 不单独维护 `platformPackage` 字段：npm registry 上没有独立的 `@openai/codex-linux-x64` 包，只有 `@openai/codex` 按平台打的版本号（即 `platformVersion`），`package` 已经是准确的包名，`platformPackage` 与之重复，不再写。

### 1.3 build_image.py 规则
- 与 node/npm 相同：优先 `--asset-directory` 下 `codex-0.172.0-linux-x64-mirror.tgz`，否则从 `mirror` 下载，上限 200 MiB；`checked(raw, integrity)` 校验 sha512。
- 解包沿用现有 `unsafe_runtime_archive` 检查（拒绝符号链接、硬链接、绝对路径、`..`）。只抽取 `binaries` 里列出的三项，逐个比 sha256，不一致报 `codex_binary_changed`。
- 产物放 `.pi-build/codex/{codex,codex-code-mode-host,rg}`。
- 不碰仓库根 `package.json`；`containers/pi-agent/package.json` 也不加依赖（二进制直接放，不经 npm）。

### 1.4 Dockerfile 增量
```
COPY --chmod=0755 .pi-build/codex/codex .pi-build/codex/codex-code-mode-host .pi-build/codex/rg /opt/codex/bin/
COPY containers/pi-agent/codex-host.mjs containers/pi-agent/codex-forwarder.mjs containers/pi-agent/codex-config.toml /opt/pi/
RUN /opt/codex/bin/codex --version | grep -qx 'codex-cli 0.172.0' && node --check /opt/pi/codex-host.mjs && node --check /opt/pi/codex-forwarder.mjs
LABEL teruisi.pi.codex="0.172.0"
```
- `chmod -R a-w /opt/pi` 那一行之前插入；`/opt/codex` 同样 `a-w`。
- `ENTRYPOINT` 不变。容器的引擎由启动时首行 `runner_init.engine` 决定（见 2.1），不分两个镜像。

### 1.5 错误
`runtime_integrity_mismatch`、`codex_binary_changed`、`unsafe_runtime_archive`、`pi_image_contract_unverified`（label 缺失）。全部在构建期失败，不产出镜像。

### 1.6 测试
- `containers/pi-agent/test_build_image.py`（新增，纯单元）：伪造 tgz 验证 integrity 不符、二进制 sha 不符、含符号链接均被拒；`REQUIRED_LABELS` 含 `teruisi.pi.codex`。
- 真实 WSL 一次性构建：见第六节步骤 1。

## 二、容器内层

### 2.1 新增与改动文件
- 改 `containers/pi-agent/entrypoint.mjs`：`runner_init` 允许多一个可选键 `engine`。键集合只能是 `{sessionId,skillIds,skillVersion,type}` 或再加 `engine`；`engine` 只能是 `"pi"` 或 `"codex"`。为 `"codex"` 时不做技能校验、不起 Pi，改为 `await import('/opt/pi/codex-host.mjs')` 并把 `init` 交给它。为 `"pi"` 或缺省时行为与现在逐字节一致。
- 新增 `containers/pi-agent/codex-host.mjs`：容器主进程（Codex 会话的"启动脚本"）。管理 stdio 行协议、每轮起停 codex 子进程、改写配置、转发事件。
- 新增 `containers/pi-agent/codex-forwarder.mjs`：被 host 导入的 HTTP 转发模块，监听 `127.0.0.1:<端口>`。
- 新增 `containers/pi-agent/codex-config.toml`：只读模板，每轮由 host 复制到 `CODEX_HOME/config.toml`。

### 2.2 目录与环境
host 启动时创建（0700）：`/workspace/{home,codex-home,tmp,sessions,inputs,outputs,work}`。

codex 子进程环境变量只给这几项，其余全部不传：
```
PATH=/opt/codex/bin:/workspace/venv/bin:/usr/local/bin:/usr/bin:/bin
HOME=/workspace/home
CODEX_HOME=/workspace/codex-home
TMPDIR=/workspace/tmp
LANG=C.UTF-8
TERUISI_LOCAL_TOKEN=<每轮 32 字节随机 hex，host 生成，只在内存>
```
cwd 为 `/workspace/work`。

**CODEX_HOME 每轮清理（第三次反审修正，2026-12-06，真实 codex-cli 0.172.0 本机实测）：** `CODEX_HOME` 位于本会话的卷里，对模型可写（`exec_command` 能写 `/workspace` 下任何位置）。如果模型在一轮里往 `CODEX_HOME` 写了自己的 `AGENTS.md`、`skills/`、`plugins/` 之类文件，Codex 可能在**同一会话的后续轮次**里把这些当成真实配置或项目指令读取——这是跨轮次的自我注入，`config.toml` 每轮重写只防住了配置文件本身，防不住这类旁路。host 在每轮重写 `config.toml` 之前，先按白名单清空 `CODEX_HOME` 下其余所有内容：只保留 `sessions`、`config.toml`（即将被覆盖，列在白名单里只是因为清理函数先于重写执行）、`installation_id`（标识 Codex 安装本身，不属于某个线程，不应被某一轮悄悄轮换）。白名单最初按一份真实 `~/.codex` 目录结构的猜测写成（误以为 `session_index.jsonl` 等文件与续接有关），后经用户本机用真实 `codex-cli 0.172.0` 实测证伪：`session_index.jsonl` **根本不存在**；真正续接依赖的是 `sessions/YYYY/MM/DD/rollout-<时间戳>-<threadId>.jsonl`（见 3.7、3.9 的 `_thread_file_present`）；thread_id 也会出现在 `state_5.sqlite-wal`、`thread_history_1.sqlite-wal`，但续接不依赖这两者（实测确认：只保留 `config.toml`+`sessions/` 即可续接成功，返回同一 thread_id；去掉 `sessions/` 则续接失败，报 `thread/resume failed: no rollout found for thread id <id>`，退出码 1）。按实测，0.172 实际会在 `CODEX_HOME` 下生成 `goals_1`、`logs_2`、`memories_1`、`queue_1`、`state_5`、`thread_history_1` 对应的 sqlite 及其 `-wal`/`-shm` 旁车文件，以及 `installation_id`、`.sandbox/`、`.sandbox_migration`、`.tmp/`、`skills/.system/`（内置技能，每次启动都会重建）；这些均不是续接证据，白名单之外一律清空，`skills/` 尤其必须清空，防止模型把自定义技能写进去并在后续轮次里被当成系统技能读取。

### 2.3 config.toml（模板，host 每轮开始前覆盖写入，0600）
```toml
model = "operation-model"
model_provider = "teruisi"
approval_policy = "never"
sandbox_mode = "danger-full-access"
web_search = "disabled"
project_doc_max_bytes = 0          # 不读 /workspace 里的 AGENTS.md（Pi 也是 --no-context-files）
check_for_update_on_startup = false
hide_agent_reasoning = true

[model_providers.teruisi]
name = "teruisi"
base_url = "http://127.0.0.1:<端口>/v1"
env_key = "TERUISI_LOCAL_TOKEN"
wire_api = "responses"
request_max_retries = 0            # 重试会换请求标识，违反"结果未知不重放"
stream_max_retries = 0
stream_idle_timeout_ms = 3600000   # 见 D5：Codex 侧在回合结束后整段收到；页面逐字由 Django 旁路

[features]
multi_agent = false                # 用户已定（7.1）：关闭 namespace 类型的 multi_agent_v1
image_generation = false           # 托管工具
apps = false
plugins = false
remote_plugin = false
browser_use = false
browser_use_external = false
in_app_browser = false
computer_use = false
hooks = false
tool_suggest = false
skill_search = false
network_proxy = false
api_key_model_discovery = false    # 避免 GET /v1/models

[mcp_servers.teruisi]
url = "http://127.0.0.1:<端口>/mcp"
bearer_token_env_var = "TERUISI_LOCAL_TOKEN"
tool_timeout_sec = 45       # Pi 单次工具调用上限 30s（AI_TOOL_EXECUTION_POLICY_LIMITS.timeoutMs.maximum）+ 余量，第二次反审修正
startup_timeout_ms = 10000  # 同上，均用 --strict-config 核实存在
```
- 端口：host 用 `listen(0)` 取随机回环端口，再填进模板。
- 关键项每轮还要用 `-c key=value` 在命令行重复一遍，因为命令行优先级最高：`web_search`、`model_provider`、`model_providers.teruisi.base_url`、`model_providers.teruisi.request_max_retries`、`model_providers.teruisi.stream_max_retries`、`features.multi_agent`、`features.image_generation`、`project_doc_max_bytes`、`mcp_servers.teruisi.tool_timeout_sec`、`mcp_servers.teruisi.startup_timeout_ms`。原因：卷对模型执行的命令可写，模型可能改 `config.toml`，见 7.6。
- 每轮的模型元数据由 runner 在 `turn_start.model` 里下发，也走 `-c`：`model_context_window`，以及 `model_reasoning_effort`（thinkingLevel 属于 minimal/low/medium/high/xhigh 时才下发）。
- 固定开发者提示用 `-c developer_instructions="..."` 下发，只写容器相关的规则：Pi `--append-system-prompt` 的等价文本，加一句"业务数据只能用 teruisi MCP 工具读取"。**业务口径文本不放在容器里**，由 Django 追加（用户已定，见 4.2 第 4 步和 7.7）。
- `multi_agent` 除了 `-c features.multi_agent=false`，还要再加 `--disable multi_agent`（`codex exec --help` 已确认有这个选项）。
- **第六节步骤 2 实测修正（2026-12-06，真实 WSL 容器 + 本机 codex-cli 0.172.0，`--strict-config` 核验）：**
  1. `request_max_retries`、`stream_max_retries` 在 0.172.0 **没有顶层字段**，只存在于 `[model_providers.<name>]` 内；`-c request_max_retries=0`（顶层）会被判定为 `unknown configuration field` 或静默记为"忽略"。本节已改为 `model_providers.teruisi.request_max_retries`/`model_providers.teruisi.stream_max_retries`。
  2. `model_max_output_tokens` 这个字段名在 0.172.0 **完全不存在**（试过 `max_output_tokens`、`model_max_tokens`、`model_output_tokens_max`、`output_max_tokens`、`model.max_output_tokens` 等拼法均被拒绝或报类型错误）。`codex exec --json` 下该值无法通过 `-c` 控制；Django `model_relay` 已经在 Responses 请求体里原样传真实的 `max_output_tokens`（4.2 第 4 步），所以 `turn_start.model.maxTokens` 不再下发到 `-c`，不是能力缺口。
  3. 其余键名（`model_context_window`、`model_reasoning_effort`、`web_search`、`model_provider`、`model_providers.teruisi.*`、`features.*`、`project_doc_max_bytes`、`check_for_update_on_startup`、`hide_agent_reasoning`、`approval_policy`、`sandbox_mode`、`wire_api`、`env_key`、`stream_idle_timeout_ms`、`developer_instructions`）均用 `--strict-config` 核实存在、不报错。
  4. `[features].multi_agent` 在 0.172.0 已标记 deprecated（提示改用 `[agents].enabled`/`features.multi_agent_v2`），但仍然生效：实测工具列表里没有 `multi_agent_v1`（`--disable multi_agent` 配合 `-c features.multi_agent=false` 仍能关闭），deprecated 不等于失效，本次不改方案，留给完整接入阶段评估是否换新字段。
  5. **MCP 工具暴露，已解决（原因是转发程序的 initialize 握手不完整，不是 Codex 本身不支持）。** 最初用真实 `codex exec --json` + 自建 Responses/MCP 假端点反复验证时，`tools` 数组里始终只有 `exec_command`、`write_stdin`、`list_mcp_resources`、`list_mcp_resource_templates`、`read_mcp_resource`、`request_user_input`、`view_image`、`get_goal`、`create_goal`、`update_goal`，从未出现 MCP 业务工具，且 Codex 从未对 `[mcp_servers.teruisi]` 调用 `tools/list`。用户本机排查确认：转发程序 `initialize` 的结果**缺 `protocolVersion`**（MCP 规范要求必须有）且没有 `mcp-session-id` 响应头，Codex 因此把这个 MCP 服务器丢弃，从不进入下一步。补上 `protocolVersion`（回显请求值，缺省 `"2025-06-18"`）、`capabilities:{tools:{listChanged:false}}`、`mcp-session-id` 响应头后，Codex 正常走完 `initialize → notifications/initialized → GET /mcp（开 SSE，405 也能继续）→ tools/list → …→ DELETE` 整套握手。详见 `codex-forwarder.mjs` 的 `initialize` 处理和 4.2/4.3/3.6 的修正。

### 2.4 codex 命令行
- 首轮：`codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox --cd /workspace/work -c ... -`
- 续接：`codex exec resume <thread_id> --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox -c ... -`
- 末尾的 `-` 表示从 stdin 读提示。host 把提示文本写入 stdin 后立即关闭，即"stdin 接空"。这里不能把提示放进 argv：Linux 单个参数上限 128 KiB（MAX_ARG_STRLEN），而 runner 允许的提示最长 256 KiB。`resume` 子命令接受哪些选项、能否读 `-`，在步骤 2 核实。
- stdout 每行一个 JSON 事件，host 逐行转成 `codex_event`。stderr 读出后丢弃，总量超过 1 MiB 就杀进程，与 Pi 的 `drain_stderr` 一致。

### 2.5 stdio 行协议 `codex-bridge-v1`
每条记录一行 UTF-8 JSON，以 LF 结尾，单行不超过 `MAX_BRIDGE_RECORD`（12 MiB，第二次反审修正，2026-12-06）。超过就不发，记为协议错误。

**与 `/v1/responses` body 上限的关系：** `codex-forwarder.mjs` 校验的 `responses` body 本身上限仍是 8 MiB（2.6）；这里的 12 MiB 是 `codex-bridge-v1` 单条记录（`http_request`/`http_response` 等整条 JSON 记录，含字段名、分片包装）的上限，与 `backend/pi_runner/protocol.py` 的 `MAX_REQUEST`（runner↔Django）保持一致，比裸 body 大是为了给 JSON 包装留余量。Pi 自己的 `MAX_RECORD`（`backend/pi_runner/protocol.py:13`，4 MiB）是运行时 runner↔Pi 容器那条完全不同的协议的上限，不在这里改，也不与 Codex 共用这个常量——`codex-host.mjs` 另外定义 `MAX_BRIDGE_RECORD`，第三步 runner 读取 Codex 容器 stdio 时也要用这个值，不能照抄 Pi 的 `MAX_RECORD`。

runner → 容器（写 stdin）：

| t | 字段 | 说明 |
| --- | --- | --- |
| `runner_init` | `type,sessionId,skillIds:[],skillVersion,engine:"codex"` | 首行，沿用 entrypoint 解析 |
| `turn_start` | `turnId`（=operationId）、`threadId`（null 或字符串）、`prompt`、`model:{contextWindow,maxTokens,reasoningEffort?}` | 同一时刻只允许一个 turn |
| `http_response` | `reqId`、`status`、`contentType`、`events`（SSE）或 `json`（MCP/错误）、`part`、`last` | 大响应分片：每片 `events` 序列化后 ≤1 MiB，`part` 从 0 递增，`last:true` 收尾 |
| `abort` | `turnId` | |

容器 → runner（写 stdout）：

| t | 字段 | 说明 |
| --- | --- | --- |
| `host_ready` | `version:"codex-bridge-v1"`、`codex:"0.172.0"` | 取代 Pi 的 `get_state` 就绪证明 |
| `turn_accepted` | `turnId` | 收到 turn_start、已起 codex 子进程 |
| `http_request` | `turnId`、`reqId`（uuid4）、`route:"responses"\|"mcp"`、`body`（已解析 JSON） | |
| `codex_event` | `turnId`、`event`（Codex `--json` 原样一行） | |
| `local_reject` | `turnId`、`method`、`path` | 转发程序本地拒绝的请求，只作证据 |
| `turn_exit` | `turnId`、`code`、`signal`、`aborted` | 子进程退出，这一轮的唯一终态证据 |
| `host_error` | `code` | 协议或子进程层故障，runner 收到后 `fail()` |

### 2.6 转发程序规则（codex-forwarder.mjs）
- 只监听 `127.0.0.1`。每个请求都要带 `Authorization: Bearer <本轮令牌>`，不符返回 401，不上送。令牌比较用 `crypto.timingSafeEqual`，长度不等时直接判不匹配（第二次反审修正，2026-12-06）。
- `POST /v1/responses`：body ≤ 8 MiB，必须是 JSON 对象。解析后作为 `http_request(route=responses)` 上送。等待期间每 15 秒向 Codex 写一行 SSE 注释 `: keepalive\n\n`。先写响应头 `200 text/event-stream`，收齐全部分片后按顺序写出 `event: <type>\ndata: <原 JSON>\n\n`，然后结束响应。若 runner 返回 `status≠200`，并且还没写过响应头，就按该状态码和 `json` 原样回 Codex；如果响应头已经写出，就写一个 `response.failed` 事件后关闭。
- `POST /mcp`：body ≤ 1 MiB，JSON-RPC 2.0。`initialize` 由转发程序本地应答：回显请求 `params.protocolVersion`（缺省 `"2025-06-18"`），`serverInfo{name:"teruisi",version:"1"}`，`capabilities{tools:{listChanged:false}}`，响应头带 `mcp-session-id`（每轮每次 `initialize` 一个随机值）——这三项缺一个都会被真实 Codex 判定为服务器不可用并永远不再调 `tools/list`（第二次反审修正实测结论，见 7.17）。`notifications/initialized`、`ping` 回 202。**任何其它没有 `id` 字段的通知**（如 `notifications/cancelled`）同样回 202，不当成未知方法回 `-32601`——通知本来就不期待 JSON-RPC 错误回复。`tools/list` 和 `tools/call` 上送 `http_request(route=mcp, body={method,params})`，再按原 JSON-RPC `id` 包回 `application/json`。其它带 `id` 的未知 method 才回 JSON-RPC 错误 `-32601`，不上送。
- `GET /mcp` 回 405，`DELETE /mcp` 回 204。其他路径一律 404，并发出 `local_reject`。
- 收到 `abort`：先对所有挂起的 HTTP 请求关闭连接，再向 codex 发 SIGINT，10 秒后仍未退出就 SIGKILL。这一步只能杀到 codex 自己的进程组；`exec_command` 若经 PTY 执行，或模型用 `setsid`/`nohup` 起了后台进程，可能已经脱离该进程组——需要遍历 `/proc`，对 uid 65532 下除本进程（即 host 自身，也是容器 PID 1）外的所有 PID 补发 SIGKILL（容器只跑这一个用户，这样做是安全的）。最后发出 `turn_exit{aborted:true}`。**遍历 `/proc` 必须挂在子进程 `close` 事件里、对每个 `aborted` 为真的终态都执行，不能只放在等到 10 秒超时才触发 SIGKILL 的那个分支里**——实测（真实 WSL 容器，`exec_command` 跑 `setsid sleep 300 &`）发现：codex 自己收到 SIGINT 后几乎立刻退出（不管它的 `setsid` 子进程是否还在跑），`close` 事件几乎立刻触发 `endTurn`，10 秒超时分支根本不会被执行到，遍历 `/proc` 如果只写在那个分支里就形同虚设，`sleep 300` 会在 abort 之后继续存活。改成 `close` 事件触发时只要 `aborted` 为真就执行一次遍历后，复测确认 `docker top` 在 abort 前能看到 `sleep 300`、abort 后只剩 `entrypoint.mjs`（第二次反审修正，2026-12-06）。10 秒到期分支（`handleAbort` 的 `setInterval` 回调，等到 `now()>=deadline` 才触发 SIGKILL 的那条路径）同样补一次遍历：`close` 事件的遍历已经覆盖绝大多数场景，但到期分支的 SIGKILL 发出时 `close` 事件未必已经到达，而能撑到 10 秒都不响应 SIGINT 的 codex 正是最可能连带留下脱离进程组孙进程的情形，这里补一次遍历是收紧这个时间窗口，不是替代 `close` 里的遍历（第三步收尾修正，2026-12-06）。**正常结束（非 abort）的轮次不做这个遍历**：`close` 事件只在 `aborted` 为真时才遍历 `/proc`，模型在一个正常完成的回合里用 `setsid`/`nohup` 起的后台进程因此可以跨轮存活到后续轮次或容器生命周期结束，这是已知且刻意的范围限定，不在这次的处理范围内。
- **僵尸进程改为真正回收（第二次反审修正，2026-12-06，推翻第三步收尾时记的"已知限制"结论）：** 用户反审指出：遍历 `/proc` 发 SIGKILL 能让孤儿终止，但终止之后没有谁 `waitpid()` 它——host（`codex-host.mjs`）是容器 PID 1，Node 没有暴露 `waitpid(2)` 的绑定，libuv 的 SIGCHLD/wait 机制只回收 Node 自己 `spawn()` 出来的子进程。镜像里已经有 `python3`（`server.py:651` 的 `process_inventory` 本来就在用它），所以改为：host 不再直接 `spawn` codex 二进制，改为 `spawn` 一个新脚本 `containers/pi-agent/codex-reaper.py`（每轮一个新进程，不是常驻）。这个脚本：①用 `ctypes` 调 `prctl(PR_SET_CHILD_SUBREAPER=36, 1)`，让自己成为子进程收割者；②`os.fork()` 后在子进程里 `os.execvp` 真正的 codex 二进制，继承本进程的 stdin/stdout/stderr（不另加一层管道）；③主进程循环 `os.waitpid(-1, 0)`，既回收真正的 codex，也回收任何脱离进程组、重新挂到本进程下的孤儿（`setsid sleep 300 &` 或 PTY 里的 `exec_command` 子进程）；④收到 SIGINT/SIGTERM 时转发给 codex 的 pid。顺序上的关键修正：`codex-host.mjs` 原有的 `/proc` 遍历只在 `close` 事件里触发，而 `close` 现在要等 reaper 自己退出才会触发——如果 reaper 看到 codex 退出就立刻退出，等 Node 的遍历杀到脱离进程组的孤儿时 reaper 已经不在了，孤儿只会重新挂到 `codex-host.mjs` 自己头上，问题原样重现。所以改为 reaper 自己在收到 abort 信号后，在退出前对自己能看到的全部活着的子孙（通过 `/proc` 列出，排除自身）直接发 SIGKILL 并 `waitpid` 等到真正被回收（`KILL_DRAIN_TIMEOUT_S=5s` 作为上限，只覆盖内核调度延迟，不是业务等待）；正常结束（未收到过信号）的轮次只做一次非阻塞的 `reap_available()`，不额外等待，不拖慢没有孤儿的常见路径。`codex-host.mjs` 自身的 `sweepStrayProcesses`（`close` 事件触发、10 秒到期分支触发）保留作为冗余的第二层防线，但不再是正确性所依赖的主路径——唯一仍依赖它的场景是 Node 对整个进程组发 SIGKILL 把 reaper 本身也杀掉那一刻（10 秒到期分支，codex 完全不理 SIGINT 时才会走到），这时 reaper 来不及跑自己的清理，退化回旧的"杀了但没回收"状态；真实探针显示 codex 对 SIGINT 几乎立刻响应，这条退化路径基本不会被触发，作为已知的、范围很小的残余限制写在这里，不再单独处理。阈值检测保留，但从"超阈值即 `host_error` 以 70 退出"改为非致命：新记录类型 `zombie_alert{code,count?}`，会话不受影响继续可用；`/proc` 读取失败同样发 `zombie_alert{code:'codex_proc_sweep_unreadable'}`，不当"零僵尸"静默放过。真实 WSL 实测见第六节步骤 2/3：一次性镜像里连续 5 次 `exec_command` 执行 `setsid sleep 300 &` 后 abort，`/proc` 里最终 Z 状态进程数为 0（而不是旧方案的 1/2/3/4/5 累计）。
- 请求进来、校验令牌通过的那一刻就要把当时的 turn 对象记下来；body 读完之后要核对它仍是同一个 turn，不是就回 409 并丢弃，不能在 `await` 之后才去读当前的 turn（那时 turn 可能已经结束变 `null`，或者已经换成了下一轮）。所有 `await` 路径都要包一层异常兜底，不能让 body 读取期间的意外成为未捕获的 rejection。
- runner 的 stdin 关闭（空闲停机、dispose）时：先 SIGKILL codex，再退出 host，退出码为 0。

### 2.7 错误
- host 自身异常：发出 `host_error`，然后以 70 退出，无论是协议层（`codex_bridge_protocol_error`、`codex_bridge_turn_already_active`、`codex_bridge_turn_start_invalid`）还是子进程层（`codex_spawn_failed`、`codex_stdout_protocol_error`）的故障，一律走这一条路径，不单独保留"软性、可原地恢复"的 `host_error` 分支。退出前先杀当前 turn 的子进程、关掉转发程序的监听，和 stdin 关闭时的清理一致。runner 读到 EOF 后按现有逻辑记 `pi_process_exited`，会话进入 unknown。
- codex 异常退出（code≠0 且不是 abort）：照常发出 `turn_exit`，runner 判为 failed。`turn_exit` 必须在子进程的 `close` 事件里发，不能在 `exit` 事件里发——`exit` 只保证进程本身已经终止，stdout/stderr 管道可能还有缓冲数据没有交给 `data` 监听器，提前发 `turn_exit` 会让最后几条 `codex_event`（包括真正的回答）排到终态之后，runner 侧读到的顺序就乱了（第二次反审修正，2026-12-06）。
- 转发程序收到的某个回复已经找不到对应请求（Codex 已断开）：直接丢弃，不重放。
- `turn_start` 本身的字段也要校验：`turnId` 必须是非空字符串；`threadId` 为 `null` 或匹配 UUID 形状（`codex-cli` 0.172.0 实测用的是 UUIDv7 外形，但校验只认 8-4-4-4-12 十六进制这个通用形状，不绑定版本位）；`prompt` 超过 256 KiB（与 runner 允许的提示上限一致）直接拒绝；校验失败按 `codex_bridge_turn_start_invalid` 处理，同样走上面的 host_error 退出路径，不单独放过。

### 2.8 测试
- `containers/pi-agent/test_codex_host.mjs`（node:test，纯本地，用一个假 codex 脚本替身）：键集合校验（真的 spawn 一次 `node entrypoint.mjs`，喂不同 `runner_init` 行，核验 Pi/Codex/非法 engine/多余键/缺键/错 type/非法 sessionId 各自的接受或拒绝）；turn 串行；提示从 stdin 读入；`-c` 参数里含全部关键项（含 `mcp_servers.teruisi.*` 两个超时键）；`config.toml` 每轮重写，篡改后下一轮恢复；model-planted 的 `AGENTS.md`/`skills`/`plugins` 在下一轮前被清空，`sessions` 保留；stderr 超限杀进程；abort 先 SIGINT 后 SIGKILL；10 秒到期分支也执行一次 `/proc` 遍历；`sweepStrayProcesses` 的 PID 选择逻辑（跳过自身 pid、win32 不执行、部分 kill 失败不中断、`/proc` 读取失败返回空）；`countZombieProcesses` 的 `Z` 状态解析（含 `comm` 字段内含括号的边界情形）、pid 在 readdir 和读取之间消失时不误判、win32 恒为 0、`/proc` 读取失败返回 `null` 而不是 0；超过 `ZOMBIE_COUNT_THRESHOLD` 时发出 `host_error{code:'codex_zombie_threshold_exceeded'}` 且顺序上先于它的是本轮的 `turn_exit`；`/proc` 读取失败时发出 `host_error{code:'codex_proc_sweep_unreadable'}`，不是静默放过；真实 Linux 容器下僵尸不被回收的现象（可选，`CODEX_HOST_ZOMBIE_PROBE=1` 时才跑，默认跳过）；stdin 关闭后子进程被杀；`turn_start` 对非法 `threadId`/超长 `prompt`/缺失或错类型 `turnId` 一律拒绝并以 70 退出；子进程在同一 tick 内写出最后一批 `codex_event` 并退出时，这些事件仍先于 `turn_exit` 被记录（锁定 `close` 而非 `exit`）。
- `containers/pi-agent/test_codex_forwarder.mjs`：令牌错误返回 401（含长度不同的令牌，核验 `timingSafeEqual` 用法不会抛异常）；未知路径返回 404 并发出 `local_reject`；MCP 的 `initialize` 本地应答（含 `protocolVersion` 回显/缺省、`mcp-session-id` 每轮不同）；任意不带 `id` 的通知回 202；分片按序拼回；keepalive 注释；`status≠200` 原样回传；body 读取期间本轮结束或开了新一轮时各自回 409、不崩溃、不把请求挂到新一轮上。
- 真实容器测试：见第六节步骤 2。

## 三、runner 层（backend/pi_runner）

### 3.1 改动与新增
- 新增 `backend/pi_runner/codex.py`：`class CodexSession(Session)`，覆盖 `start`、`_apply_record`、`bind`/`_bind_settings`、`begin_prompt`、`gateway_call`（改名 `bridge_request`）、`complete`、`snapshot` 中引擎相关的部分；另含纯函数 `map_event(codex_event) -> list[dict]`。
- 改 `server.py`：
  - `Broker.create`（1051 行起）：从 `job['payload']['engine']` 读引擎，缺省按 `'pi'` 处理。值为 `'codex'` 时实例化 `CodexSession`；镜像 label 里没有 `teruisi.pi.codex` 时拒绝，错误码 `workspace_codex_image_required`，并把它加进 `rejected` 已知集合。
  - 已存在的会话收到 `create` 时，引擎与已存记录不一致的，拒绝，错误码 `engine_mismatch`，同样加进已知集合。
  - `_save_session` / `rebuild_unknown_references`：引擎**不加 sqlite 列**，存进 `workspace_values`，键名 `engine`。`rebuild_unknown_references`（673 行）重建会话时先读 `engine`，再选用对应的类。
  - `execute` 的 `prompt` 分支（1182 行起）：`CodexSession` 跳过 `session.bind` 里的 `/runner-bind` RPC，改为只做本地能力绑定（3.3）。
  - `abort` 分支（1225 行起）：`CodexSession` 不调用 `clear_queue` 和 `rpc('abort')`，改为 `write({'t':'abort'})` 并记一条 `abort_response{success:true}`。终态仍以 `turn_exit` 为准。
  - `container_args`、`inspect`：**不改**。
- `protocol.py`：`COMMANDS` 不变；不新增命令。
- `runtime_upgrade.py`：`prepare()`（68 行）在复制新目录之前读取旧 state 的 `ledger.sqlite3`。凡 `workspace_values.engine=="codex"` 且 `sessions.status` 不在 `{disposed, frozen}` 的工作区，一律拒绝，错误码 `codex_session_blocks_upgrade`（不附带数量，理由见 `blocked_codex_sessions` 自身注释）。`tools/django-ai.ps1` 的 `PreparePiUpgrade` 在调用 `prepare()` 之前先探测 `Broker.health()` 的 `codexOpenSessionCount` 字段拼出带数字的中文提示："存在 N 个未关闭的 Codex 会话，请先在 Agent 页关闭或删除环境后再升级"；探测不到时 `prepare()` 自身的拒绝退化为不带数字的同一句提示，并以非零退出。用户已定，见 7.3。**第二次反审核实（2026-12-06）：** Django 一侧（`pi_workspace.control`，`ai_assistant/pi_workspace.py:725`）对 `session.status=="unknown"` 的会话只放行 `pause`，`reset`/`dispose` 等效路径都会被 `pi_operation_active` 拒绝；前端（`app/ai-pi-workspace.tsx`）的"重置环境"按钮自己的确认文案也写着"unknown 围栏不会解除"。也就是说，一个已经落入 Django `unknown` 状态的会话，目前在页面上**没有**任何现成入口能真正关闭或删除它——这不是 Codex 新引入的限制，Pi 会话落入 `unknown` 时同样如此。所以上面这句中文提示里"关闭或删除环境"目前只对 `stopped`（已暂停，非 unknown）状态的 Codex 会话真正可行；一个 Codex 会话若落入 `unknown`，会连同整次升级一起被卡住，且用户在页面上无法自行解除。这是本次发现、未在契约里处理的缺口，不在本次工作范围内修复，列在此处供后续追踪。
- `workspace.py`：`dispatch` 收到的 `workspace` 命令，凡 `CodexSession` 只放行 `state` 和 `dispose` 相关动作，其余返回 `engine_unsupported`（加进已知集合）。`handle_ui`、`observe_event`、`register_session` 都不对 Codex 调用。

### 3.2 启动（CodexSession.start）
1. `popen(['start','--attach','--interactive',container])` 与读、写、stderr 三个线程，与 Pi 相同。
2. 写入 `runner_init{engine:'codex',sessionId:'conversation',skillIds:[],skillVersion:'1.0.0'}`。
3. 等待 `host_ready`，35 秒超时则记 `codex_startup_failed`。
4. `register_session` 不调用（它依赖 Pi 的 `get_state`）。`baseline_processes` 照常取。
5. 技能清单校验跳过；`skills=[]`。Django 侧对 Codex 会话固定发送 `skillIds:[]`，见 4.6。

### 3.3 能力绑定
- `bind(gateway, model, admission)`：只校验 `gateway` 的形状（与 Pi 相同的 `{'url','capability'}` 检查，356 行），然后存 `self.gateway`、`self.model={contextWindow,maxTokens,reasoning,thinkingLevel?}`，并 `admission.install`。不发任何容器命令。
- 能力令牌只留在 runner 内存，不下发容器。Codex 本身不知道令牌；容器只拿到本轮随机的 `TERUISI_LOCAL_TOKEN`。

### 3.4 发送提示（begin_prompt）
- 写入 `turn_start{turnId:operationId, threadId:value_get('codexThreadId'), prompt:message, model:{...}}`，然后等 `turn_accepted`，最长 10 秒。超时则 `fail('prompt_outcome_unknown')`。
- 收到 `turn_accepted` 时：phase 改为 `accepted`，写一条事件 `{'type':'response','id':op+':prompt','success':true,'data':{'disposition':'started'}}`，并沿用 `prompt_response_seq`。
- 文件导入导出（`transfer`）在 prompt 前后照常执行，与 Pi 一致。

### 3.5 容器请求 → Django（bridge_request）
收到 `http_request` 时开一个线程处理：
1. 前置检查与 `gateway_call`（423 行）相同：存在 active job、绑定了 gateway、未 revoked、phase 在允许范围内；`turnId` 必须等于当前 operationId。
2. 生成 `requestId=uuid4`（36 位，满足 `[a-f0-9-]{36}`），组装 wire：
   ```
   {**IDENTITY 字段, kind:'codex_model'|'codex_mcp', requestId, capability, admission:check(self),
    body:<route=responses 时的原始请求体> | mcp:{method,params}}
   ```
3. 写 `gateway` 表（dispatching）；放进 `gateway_pending[requestId]`。Django worker 通过 `state` 轮询拿到 `pendingGatewayRequests`，执行后用 `gateway_response` 交回。这条链路一行不改。
4. 收到响应 `{status, events?|json?}` 后按 1 MiB 切片，以 `http_response` 写回容器，`gateway` 表改为 complete。
5. 任何异常都按 `gateway_call` 的 except 分支处理：`error='gateway_unknown'`、`revoked=True`、事件 `gateway_unknown`；同时给容器写 `http_response{status:502,json:{error:'gateway_unknown'},last:true}`。**不换 requestId 重发。**
6. 新函数 `snapshot` 输出的 `pendingGatewayRequests` 必须把 `body` 原样带上（只剥离 `capability` 以外的私密键这一点不变）。注意 `safe_receipt` 会清空 `pendingGatewayRequests`，这正是现有设计，保持不动。

### 3.6 事件映射（map_event，纯函数）
输入是 Codex `--json` 的一行，输出 0 到多条 runner 事件，再经 `ledger.event` 落库。runner 事件形状沿用 Pi 已被 `ingest()` 识别的类型，新增的类型 Django 侧单独处理（4.7）。

| Codex 事件 | runner 事件 |
| --- | --- |
| `thread.started{thread_id}` | `value_set('codexThreadId', thread_id)`（仅当原值为空或相等；不相等时 `fail('codex_thread_changed')`）；事件 `{type:'codex_thread', threadId}` |
| `turn.started` | `{type:'agent_start'}`，phase→running |
| `item.started{item:{type:'command_execution',id,command}}` | `{type:'tool_execution_start', toolName:'exec_command', toolCallId:id, command:截断 4000 字}` |
| `item.completed{item:{type:'command_execution',id,command,aggregated_output,exit_code,status}}` | `{type:'tool_execution_end', toolName:'exec_command', toolCallId:id, command:截断 4000, output:尾部截断 8000, exitCode, status}` |
| `item.started{item:{type:'mcp_tool_call',server,tool,arguments}}` | `{type:'tool_execution_start', toolName:'system_tool', name:tool, server, arguments}` |
| `item.completed{item:{type:'mcp_tool_call',server,tool,arguments,result,error,status}}` | `{type:'tool_execution_end', toolName:'system_tool', name:tool, server, arguments, result, error, status}` |
| `item.completed{item:{type:'file_change',changes:[{path,kind}]}}` | `{type:'tool_execution_end', toolName:'file_change', changes:前 50 条}` |
| `item.completed{item:{type:'agent_message',text}}` | `{type:'assistant_message', text}` |
| `item.*{item:{type:'reasoning'}}` | 丢弃（不落库，与 Pi 的 thinking 一致） |
| `item.completed{item:{type:'error',message}}` | `{type:'error', code:'codex_item_error'}`（message 不落库） |
| `turn.completed{usage}` | `{type:'codex_usage', usage}`（只作展示；账以 Django 为准，见 4.3） |
| `turn.failed` / `error` | `{type:'error', code:'codex_turn_failed'}`，`self.error='codex_turn_failed'` |
| 其他未知类型 | `{type:'codex_unmapped', codexType:<type 截断 64>}` |

**`mcp_tool_call` 实测确认（2026-12-06，真实 WSL 容器 + 修复后的 MCP 握手，见第六节步骤 2）：** 用户本机实测并由本次 WSL 探针复现：`--json` 事件外层 type 仍是 `item.started`/`item.completed`（与 `command_execution`、`agent_message` 同一套包装），嵌套的 `item.type` 是 `mcp_tool_call`，带 `server`、`tool`、`arguments`、`result{content,structured_content}`、`error`、`status`。调用链路：模型发 `function_call{namespace:"mcp__teruisi",name:"<原始工具名>",arguments}` → Codex 本地先发 MCP 的 `tools/call`（`params.name` 是原始工具名，不带 `mcp__teruisi__` 前缀）→ 收到结果后才产生这一对 `item.started`/`item.completed` 事件，同一轮内再发一次 `/v1/responses` 带 `function_call_output`。

`turn_exit` 到达时：
- `aborted:true` → `error='aborted'`；
- `code==0` 且见过 `turn.completed` → 正常；
- 否则 `error='codex_exit_'+code`（截断后须匹配 `[a-z_0-9]`）。
随后写 `{type:'agent_settled'}`，phase→settling，启动 `complete()`。`complete()` 本体复用：导出文件、计算 `terminal_receipt`。`gateway_unknown` 仍判 unknown。

### 3.7 thread_id 存放
- `workspace_values` 表，键 `codexThreadId`，值为字符串。只由 `thread.started` 写，首次写入后不可更改。
- 下一轮 `turn_start.threadId` 读它。读到 null 视为首轮。
- `CODEX_HOME` 在卷里；卷被删或换代（epoch/generation 变化 → 新 workspace_key → 新卷）时自然是新线程，与 Pi 的换代语义一致。
- **续接真正依赖的文件（第三次反审修正，2026-12-06，真实 `codex-cli` 0.172.0 本机实测）：** `exec resume <thread_id>` 只依赖 `CODEX_HOME/sessions/YYYY/MM/DD/rollout-<时间戳>-<thread_id>.jsonl` 这一个文件，不依赖 `session_index.jsonl`（该版本根本不生成这个文件）、不依赖 `state_5.sqlite`/`thread_history_1.sqlite` 及其 `-wal`（thread_id 会出现在两者的 `-wal` 里，但实测确认续接不读它们）。`verify_stopped_history`（`backend/pi_runner/codex.py` 的 `_thread_file_present`/`THREAD_FILE_PRESENT`）据此在 `sessions/` 下递归按文件名 `rollout-*-<thread_id>.jsonl` 匹配一个普通文件（拒绝软链），不是查索引。

### 3.8 结果未知
| 情形 | 处理 |
| --- | --- |
| `turn_start` 已写但 10 秒内没有 `turn_accepted` | `fail('prompt_outcome_unknown')`，会话 unknown，不重发 |
| 桥请求异常 / 超时 / Django 返回 unknown | 3.5 第 5 条；本轮 revoked，Codex 会收到 502，自行结束；终态 unknown |
| 容器 stdout EOF（host 崩溃） | 现有 `read()` → `pi_process_exited` → unknown |
| 记录超 4 MiB 或 JSON 坏 | `rpc_protocol_unknown` → unknown |
| `thread.started` 返回与已存不同的 thread_id | `codex_thread_changed` → unknown |
| abort 后 30 秒无 `turn_exit` | `fail('abort_unknown')` |
Django 侧对应关系不变：runner 回 `status:'unknown'` → worker `freeze()` → 会话 unknown，用户只能新建环境，不重放。

### 3.9 测试（backend/pi_runner/test_codex.py，新增，纯单元，不需要 Docker）
- `map_event` 覆盖表中每一行，以及截断边界。
- 用假 proc（管道对）驱动 `CodexSession`：串起 turn_start→accepted→http_request→pending→gateway_response→http_response 分片的完整闭环；桥请求异常时得到 unknown 且不重发；thread_id 首写成功，变更时 fail；abort 写出 `abort` 记录，`turn_exit` 后得到 aborted 终态；`engine_mismatch`；镜像缺 label 时返回 `workspace_codex_image_required`。
- 回归：现有 `test_protocol.py`、`test_workspace.py`、`test_retained_lifecycle.py` 全过，确认 Pi 路径不受影响。

## 四、Django 层（backend/ai_assistant）

### 4.1 改动与新增
- 新增 `pi_codex.py`：`engine_for(session)`、`require_codex_model(model)`、`model_relay(payload, op, principal)`、`mcp(payload, op, principal)`、`tool_policy(tools)`。
- 新增 `codex_stream.py`：`RawResponsesStream`，接口与 `provider_stream.ProviderStream` 相同（`feed/finish/done`），供 `transport.bounded_sse` 使用。它保留原始事件，只做大小限制、终态识别和用量提取。
- 改 `pi_gateway.py`：
  - `capability()`（51 行）：允许的字段集合加 `body`、`mcp`。
  - `execute()`（357 行）：kind 集合加 `codex_model`、`codex_mcp`，分发表加对应处理函数。"同一操作已有模型派发"的并发检查（380 行）对 `codex_model` 同样生效。`codex_model` 的缓存响应与 `model` 一样加密保存（`privateModelResponse`）。`pi_native.authorize` 的 kind：`codex_model` 传 `"model"`，`codex_mcp` 传 `"tool"`。
  - 把 `_tool` 末段（296-311 行，"中央只读工具"分支）抽成 `_central_readonly(name, args, op, principal, request_id)`。`_tool` 改为调用它，Pi 的行为不变。
- 改 `pi_service.py`：`create_session` 接收 `engine`；`prompt` 加入引擎校验；`session_record` 增加 `engine`；`listing`、`detail` 填 `engine`。
- 改 `pi_worker.py`：`perform` 的 `create_payload` 加 `engine`；`ingest` 识别新事件字段（4.7）。
- 改 `pi_workspace.py`：`control()`（663 行）对 Codex 会话只放行 `stop`/`dispose`，其余返回 `pi_engine_unsupported`（409）。
- 改 `model_cost_summary.py`（141 行）：`kind="model"` 改为 `kind__in=["model","codex_model"]`。
- 改 `pi_gateway.py:150`：把 `transcript()` 末尾那段固定业务口径文本提取成模块常量 `PI_REPORTING_RULES`。`transcript()` 和 `pi_codex.model_relay` 都引用这个常量，只保留一份，不另抄。`pi_public_text.PublicText` 原样复用，不修改。

### 4.2 Codex 专用 Responses 入口（kind=`codex_model`）
不新开 HTTP 路由。runner 已经把容器请求放进 `pendingGatewayRequests`，由 worker 的 `bridge()` 在进程内调用 `pi_gateway.execute()`（`pi_worker.py:365`），与 Pi 模型请求同一条路。能力令牌校验即"鉴权"，由 `capability()` 完成。

请求（runner 组装）：
```
{operationId, ownerId, conversationId, epoch, generation, seq,
 kind:"codex_model", requestId, capability, admission, body:{...Codex 原始 Responses 请求体...}}
```
`model_relay` 步骤：
1. `service.principal_for_work(op)`；`model = configuration.resolve_model(op.model_id)`，版本必须等于 `op.model_version`。
2. `require_codex_model(model)`：要求 `model.protocol=="openai_compatible"` 且 `options(model)["openaiApiMode"]=="responses"`，否则抛 `AiError("Codex 只支持 Responses 模型条目","pi_codex_model_unsupported",400)`。
3. `tool_policy(body.get("tools",[]))`（规则见下）。
4. body 只改三处：`model` 改成 `model.model_name`（Codex 发来的是占位名 `operation-model`）；强制 `stream:true`；`instructions` 末尾追加 `"\n" + pi_gateway.PI_REPORTING_RULES`（用户已定，见 7.7）。这段文本固定，放在末尾，不影响 `prompt_cache_key` 的前缀命中。`instructions` 缺失或不是字符串时直接拒绝，错误码 `pi_codex_body_rejected`。其余字段原样透传，包括 `input`、`instructions`、`tools`、`tool_choice`、`parallel_tool_calls`、`reasoning`、`include`、`store:false`、`prompt_cache_key`。拒绝 `previous_response_id`（`store:false` 下不应出现）和 `background:true`，错误码 `pi_codex_body_rejected`。body 经 `passive(body, 8 MiB)` 限制大小。
5. 在 `transport.request_cancellation(...)`、`transport.request_budget(min(remaining_seconds(op), taskTimeoutMs/1000))` 中调用 `transport.bounded_sse(endpoint(model.base_url)+"/responses", body, {"Authorization":"Bearer "+decrypt(model.api_key_encrypted)}, timeout=..., collector=RawResponsesStream(op, payload["requestId"]))`。取消检查沿用 `pi_cancellation.model_checks(op, ...)`，与 `_model` 一致。
6. 返回 `result={"status":200,"contentType":"text/event-stream","events":[{"event":type,"data":<原 JSON 对象>},...]}`，`usage` 为 `response.completed.response.usage` 原样，加上 `costExactCents`、`priceVersion`（复用 `cost_exact_cents(model, usage_numbers(usage))`，`usage_numbers` 已经能取 `input_tokens_details.cached_tokens`），`provider_request_id` 取 `response.id`。

`RawResponsesStream` 规则：
- 每个 SSE 块必须能解析为 JSON 对象，且带字符串 `type`，否则抛 `InvalidProviderResponse("sse_event_json")`。
- 累计原始字节上限 8 MiB（`MAX_PROVIDER_BYTES`），超限抛 `sse_event_size`。理由：runner 命令请求上限 12 MiB（`pi_transport.py:68`），加上 base64 前后的余量。
- `response.completed` / `response.incomplete` 时 `done=True`。`response.failed`、`error`、`response.cancelled` 也**原样收录**并 `done=True`，交给 Codex 自己处理，不在 Django 侧判 unknown。理由：供应商已经给出明确终态，属于已知结果。
- 流结束却没有终态事件：抛 `InvalidProviderResponse("sse_terminal_order")`，dispatch 记 unknown，`freeze`。
- 逐字旁路规则见 4.2a。

`tool_policy` 放行规则（第六节步骤 2 实测修正，2026-12-06：Codex 0.172.0 把 MCP 工具包成**一个 namespace**，不是逐个 `mcp__teruisi__<tool>` 形式的 function，见 4.3）：
- `tools` 必须是列表，长度 ≤ 128；每项必须是对象，且 `type` 只能是 `"function"` 或 `"namespace"`。其他类型（`web_search`、`custom`、`local_shell`、`image_generation`、`tool_search` 等）一律拒绝，错误码 `pi_codex_tool_rejected`（403）。dispatch 状态记 completed + error_code，不调用供应商，是已知拒绝。
- `type=="function"` 的名称必须属于内置白名单 `CODEX_BUILTIN = {"exec_command","write_stdin","request_user_input","view_image","get_goal","create_goal","update_goal"}`；白名单外的 function 一律拒绝。
- `type=="namespace"` 只放行**恰好一个**，且 `name` 必须精确等于 `"mcp__teruisi"`；它的 `tools` 字段里每一项都必须是 `type=="function"`，且 `name` 必须属于本轮 `mcp` 目录（4.3 的 `tools/list` 结果，按原始工具名精确匹配，不加任何前缀）。校验失败（非法内层结构、工具名不在目录里）一律拒绝整个请求，不做"剔除部分"的降级处理。
- 其它 namespace 一律拒绝，包括 `multi_agent_v1`（0.172.0 里是 namespace 类型，所以配置层仍要关掉 `features.multi_agent`，见 7.1，这条规则是双重保险，不是唯一防线）。
- 只校验 schema 是对象（`passive(schema,32000)`），不重写描述和 schema。

### 4.2a 逐字显示（用户已定：要逐字出现）

**现有 Pi 链路（已读代码）：**
`pi_gateway._model` 在 SSE 探针通过时创建 `PublicText(op, requestId)`，作为 `on_text` 回调交给 `provider.turn`。`ProviderStream.responses()` 每遇到一个 `response.output_text.delta` 就调用一次 `append`。`PublicText` 每累计 4096 字或每隔 0.25 秒 `flush` 一次。每次 flush 先 `principal_for_work`（用户已停止则抛 `pi_canceled_during_dispatch`），再在 `mutation` 里写一条 PiEvent `provider_text_delta{messageId,offset,text}`；回合结束时写 `provider_text_end{messageId,finalDigest}`（`pi_public_text.py`）。
这些事件由 Django 进程直接写库，不经 runner。前端每次轮询 `sessions/<id>/events?after=<cursor>`（`ai-pi-agent-view.tsx:238`），再由 `lib/ai/pi-live-text.ts` 按 `messageId` 和 `offset` 拼出预览（573 行）。最终答案 `assistant_message` 由 `record_runner_answer` 按 `finalDigest` 绑定 `messageId`，绑定后预览被正式答案替换。

**两种增量来源的比较：**

| 来源 | 结论 |
| --- | --- |
| A. Django 读供应商 SSE 时旁路 `response.output_text.delta` | **选用。** 增量最早出现，供应商一吐字页面就能看到。显示链路与 Pi 完全一致：落库、轮询和前端拼接都现成，runner 与容器协议零改动。停止和越权检查也沿用 `PublicText.flush` 里的 `principal_for_work` |
| A'. 同时把增量经 runner 逐条转发给容器内的 Codex | 不做。页面显示不需要它。要做就得新增 runner 命令，把单次 `gateway_response` 拆成分段推送，还要处理"已推送一半、结果未知"的复杂情形。收益只是 Codex 自身早几秒拿到文本，对 exec 模式没有意义 |
| B. Codex `--json` 自身事件 | 不可用。`codex exec --help` 只写了"Print events to stdout as JSONL"。本机二进制里的 exec 事件只有 `thread.*`、`turn.*`、`item.started/updated/completed`，文本只在 `item.completed` 的 `agent_message` 里整段给出。`app-server generate-json-schema` 导出的协议里有 `item/agentMessage/delta`、`item/commandExecution/outputDelta`，但那是 app-server 的 JSON-RPC 通知，exec 模式不输出。改用 app-server 会推翻 D1，属于完整接入阶段的工作 |

**接缝：**
- `codex_stream.RawResponsesStream(op, request_id)`：
  - 构造时不创建 `PublicText`；
  - 遇到 `response.output_item.added` 且 `item.type=="message"` 时，以 `messageId = request_id + ":" + str(output_index)` 新建一个 `PublicText(op, messageId)`，放进 `self.public[output_index]`；
  - 遇到 `response.output_text.delta` 时，`self.public[output_index].append(delta)`。对应的 `output_index` 没有 message 项时抛 `InvalidProviderResponse("responses_delta_without_item")`，进入 unknown；
  - 遇到 `response.output_item.done` 且 `item.type=="message"` 时，把该项所有 `output_text` 片段拼成 `final`，调用 `public.flush(finished=True, final=final)`，写出 `provider_text_end`；
  - 原始事件照常全部收录，交回 Codex；
  - `response.refusal.delta` 同样旁路；reasoning 类增量不旁路，与 Pi 一致。
- 文本总量超过 `MAX_REPLY_CHARACTERS`（524288）时抛 `response_too_large`，与 `ProviderStream.text` 一致。
- 最终答案绑定：Codex 的 `item.completed{agent_message}` 经 runner 落库为 `assistant_message`（4.7），`record_runner_answer` 按 `digest(text)` 匹配 `provider_text_end.finalDigest` 并绑定 `messageId`。如果 Codex 的 agent_message 文本与该 message 项的 `output_text` 拼接逐字相同（步骤 2 须核实），预览就会被正式答案替换，与 Pi 相同。
- 匹配不上时（Codex 对文本做了加工），`assistant_message` 没有 `messageId`。为避免预览和正式答案同时显示，`piLiveText` 增加参数 `{ clearOnUnboundAnswer?: boolean }`：Codex 会话传 `true`，遇到不带 `messageId` 的 `assistant_message` 就清空预览。Pi 会话不传，行为不变。
- 一个回合里可能有 commentary 和 final_answer 两个 message 项，各有一个 messageId。前端的 `piLiveText` 只显示最新的 messageId，与 Pi 相同。

**中途断开与结果未知：**

| 情形 | 处理 |
| --- | --- |
| 供应商连接中断、读超时、流在终态事件前结束 | 已经写出的 `provider_text_delta` 保留，不补 `provider_text_end`。dispatch 记 unknown，`freeze(op)`，会话进入 unknown。runner 收到 gateway 错误后走 3.5 第 5 条：本轮 revoked，Codex 收到 502。**不换 requestId 重发**；同一 requestId 再来时 `execute()` 返回 `pi_dispatch_unknown`（409） |
| 用户中途停止 | `PublicText.flush` 的 `principal_for_work` 抛 `pi_canceled_during_dispatch`，或者 `transport.request_cancellation` 断开连接。处理与 Pi 现行逻辑完全相同：dispatch 记 unknown 并冻结，已派发的请求禁止重发 |
| 写 `provider_text_delta` 时数据库失败 | 按 unknown 处理（同上），因为请求已经发出 |
| 页面上的残留预览 | 冻结后会话状态不再是 running，第 573 行的 `liveText` 只在 running 时计算，残留预览自然消失；已落库的增量只作过程证据 |

### 4.3 MCP 入口（kind=`codex_mcp`）
请求：`{...IDENTITY, kind:"codex_mcp", requestId, capability, admission, mcp:{method, params}}`

**命名说明（第六节步骤 2 实测修正，2026-12-06）：** 这里的 `tools/list`/`tools/call` 是标准 MCP JSON-RPC，`name` 永远是本模块 `catalog()` 给出的原始工具名，不带任何前缀；这一层本身不需要改。需要改的是 Codex 那一侧怎么把这些工具交给模型——Codex 0.172.0 把它们包成**一个 namespace** `{"type":"namespace","name":"mcp__teruisi","tools":[{"type":"function","name":"<原始工具名>",...}]}` 发给模型，不是逐个 `mcp__teruisi__<tool>` 形式的 function；模型调用时的 `function_call` 带 `namespace:"mcp__teruisi"` 和原始 `name`，Codex 收到后才本地发出标准的 `tools/call{name:"<原始工具名>"}`。放行规则在 4.2 的 `tool_policy`。

`mcp()` 处理：
- `method=="tools/list"`：`_, readonly = catalog(principal)`，**不传 operation**，因此不包含 `pi_native` 代理树工具和 `pi_business` 工具。再用 `pi_selection.filter_catalog(readonly, pi_selection.for_operation(op))` 过滤，排除 `CODEX_MCP_EXCLUDED = {"get_pi_dataset_export"}`（文件类工具，见 7.4）。返回 `{"tools":[{"name","description"[:8000],"inputSchema"}]}`。
- `method=="tools/call"`：`params={name, arguments}`；`name` 必须在上面同一算法得到的目录里，否则返回 MCP 错误结果 `{"content":[{"type":"text","text":"工具不在授权目录"}],"isError":true}`。这是已知拒绝，不 freeze。在目录内就调用 `_central_readonly(name, arguments, op, principal, payload["requestId"])`，返回 `{"content":[{"type":"text","text":canonical(result)}],"isError": result.get("ok") is False}`。
- 其他 method 返回 `AiError("MCP 方法不支持","pi_codex_mcp_method",400)`。
- 每次调用开头都执行 `service.principal_for_work(op)`，并用 `pi_native.authorize(op, admission, kind="tool", name=name, lock=True)` 做权限判定，按**发起人**身份、店铺选择和角色重新判断。工具执行沿用 `transport.execute_tool(... surface="pi_agent", single_shop=selection is not None)`。
- 返回体形状：`{"status":200,"contentType":"application/json","json":<JSON-RPC result 对象>}`。JSON-RPC 的 `id` 由容器内转发程序包装。

### 4.4 结果未知与已知拒绝
| 情形 | dispatch 状态 | 会话 |
| --- | --- | --- |
| 能力过期或代际不符 | 不建 dispatch，抛 403 | 由 bridge 抛出，worker 按现有逻辑 freeze |
| 工具类型被拒、body 字段被拒、模型条目不是 Responses | completed + error_code | 当轮转为 failed（Codex 收到 400 后退出） |
| 供应商 HTTP 错误、传输错误、流没有终态 | unknown | `freeze()` → unknown，禁止重放 |
| MCP 工具业务报错 | completed，`isError:true` | 继续 |
| 同一 requestId 再次到来 | 返回缓存；digest 不同则 409 | 沿用现有规则 |
| 流式进行中断开或停止（已写出部分 `provider_text_delta`） | unknown | `freeze()` → unknown，禁止重放（见 4.2a） |

### 4.5 引擎类型的写入与读取
- `create_session` 的 `fields` 加 `engine`，取值 `{"pi","codex"}`，缺省为 `"pi"`。`engine` 参与 `binding` digest，同一 clientRequestId 换引擎会返回 409。
- 会话创建时还没有 operation，引擎写进 `session_created` 事件的 `data_json`，即 `event(row,"session_created",{"engine":engine})`。这个事件行在首轮之前已经存在，不需要迁移。
- `prompt()` 创建首个 PiOperation 时，把 `engine` 写进 `payload_json`。payload 已有 `thinkingLevel` 的先例。后续 operation 也写同样的值，worker 读起来不用回查。
- `engine_for(session)`：优先取 `PiOperation.objects.filter(session=session, seq=1).values_list("payload_json")` 的 `engine`；没有就取 `PiEvent(session, event_type="session_created")` 的 `engine`；都没有就是 `"pi"`。`operation_seq` 跨 generation 只增不减，所以首个操作就是 `seq=1`。
- `listing` 一次批量取当页会话的 `seq=1` 操作和 `session_created` 事件，避免逐行查询。
- `prompt()` 对 Codex 会话的额外校验，失败都返回 400 或 409：
  - 模型必须通过 `require_codex_model`；
  - `businessExecution.allowedActions` 必须为空；
  - `skillIds`、`skillRefs` 必须为空，或者不传；
  - `pi_native.state_for(session).mode` 必须是 `"execute"`。
  - payload 里出现与会话不同的 `engine` 时返回 `pi_engine_mismatch`。
- 换代（`rotate_root_environment`）时引擎不变，因为它只从 `seq=1` 读取。

### 4.6 worker（pi_worker.perform）
- `engine = json.loads(op.payload_json).get("engine","pi")`；
- `create_payload["engine"]=engine`。Codex 会话的 `skillIds` 固定为 `[]`，`version` 固定为 `"1.0.0"`。
- `skills_loaded` 记录和事件照常写，内容为空列表。
- `prompt` 派发 payload 不变。

### 4.7 事件落库（pi_worker.ingest，253 行一带）
- `tool_execution_start/end` 在保留 `name` 的基础上扩展：
  - `toolName` 为 `exec_command` 时，追加 `command`（≤4000）、`exitCode`（int 或 null）、`output`（≤8000，尾部截断）、`status`；
  - 为 `file_change` 时，追加 `changes`（≤50 条，每条 `{path ≤512, kind}`）；
  - 为 `system_tool` 时，追加 `tool`（≤160）、`server`（≤160）、`arguments`（≤8 KiB，JSON 原样）、`result`（≤8 KiB，JSON 原样，`content`/`structured_content`）、`error`（≤2000，只记文本）、`status`。
  - 所有新字段都要先过 `passive(..., 64 KiB)`。
  - Pi 的事件里没有这些键，行为不变。
- `codex_usage` 记为 `service.event(session,"usage",{"inputTokens","cachedInputTokens","outputTokens","reasoningTokens"}, current)`，只作展示。
- `assistant_message` 走现有 `record_runner_answer`，按 `finalDigest` 与 4.2a 写出的 `provider_text_end` 绑定 `messageId`；匹配不上时只记 `text`，`pi_public_text.py:52` 允许这种情况。前端 `finalAnswerSeq` 只看 `assistant_message`，**不需要单独分支**。
- `codex_thread`、`codex_unmapped` 丢弃，不落 PiEvent。

### 4.8 测试（backend/ai_assistant/test_pi_codex.py，新增）
- `tool_policy`：拒绝 web_search、custom、local_shell、image_generation、tool_search，也拒绝不在白名单的 function；放行 7 个内置工具和恰好一个 `name=="mcp__teruisi"` 的 namespace（内层 function 名称属于本轮目录）；拒绝 `multi_agent_v1` 及其它任何 namespace；namespace 内层出现目录外工具名或非 function 类型时整体拒绝；拒绝时不调用供应商（mock transport 断言没有调用）。
- `model_relay`：
  - 非 Responses 条目被拒；
  - body 只改了 `model` 和 `stream`，其余字段逐字节相等；
  - `previous_response_id` 被拒；
  - 用量与费用写进 usage_json，含缓存 token；
  - 流没有终态时 dispatch 记 unknown 并触发 freeze；
  - `response.failed` 原样返回，不 freeze；
  - 超过 8 MiB 时为 unknown。
  - `instructions` 末尾等于 `"\n"+PI_REPORTING_RULES`；Pi 的 `transcript()` 引用同一个常量（断言是同一个对象，防止有人另抄一份）。
- 逐字旁路（用假 SSE 分块喂入 `RawResponsesStream`）：
  - 按 4096 字和 0.25 秒节流写出 `provider_text_delta`，offset 连续；
  - 两个 message 项得到两个 messageId；
  - `output_item.done` 写出 `provider_text_end`，其 finalDigest 等于 `digest(拼接文本)`；
  - 用户中途停止时抛出 `pi_canceled_during_dispatch`，dispatch 记 unknown；
  - 流中途断开时已写出的增量保留、不写 end，并且 freeze；
  - 没有对应 message 项的 delta 记 unknown；
  - reasoning 增量不落库；
  - 随后的 `assistant_message` 能绑定 messageId。
- `mcp`：
  - `tools/list` 不含 pi_native、pi_business 和 `get_pi_dataset_export`，并遵守店铺选择过滤；
  - `tools/call` 对目录外工具返回 isError，不 freeze；
  - 按发起人身份调用（断言 `execute_tool` 收到的 principal 是发起人，不是管理员）；
  - 权限撤销后返回 403。
- 引擎：
  - create 带 codex 后，首轮 payload 带 engine；
  - `engine_for` 的三级回退；
  - 同一 clientRequestId 换引擎返回 409；
  - Codex 会话传入 skill、businessExecution 或 Chat 模型时被拒；
  - `control()` 拒绝 plan/steer/compact；
  - `listing` 不逐行查询（用 assertNumQueries）。
- worker：`create_payload` 带 engine；`ingest` 对 exec_command 事件落库命令、输出和退出码，并做截断。
- 成本汇总：`codex_model` 计入合计。
- 回归：现有 `test_pi_gateway*`、`test_pi_worker*`、`test_pi_service*` 全部通过。

## 五、前端层

### 5.1 改动文件
- `app/ai-pi-agent-view.tsx`：类型、新建入口、按钮隐藏、过程渲染。
- `backend/ai_assistant/pi_views.py:55`：模型列表的每一项增加 `codexEligible: bool`，由 `require_codex_model` 判定，不抛异常。前端不自己解析 `generationOptions`。
- 不改 `app/ai-pi-workspace.tsx` 的内部逻辑，只在父组件按引擎决定是否渲染相关面板或按钮。

### 5.2 接缝
- 类型：`PiSession` 增加 `engine?: "pi" | "codex"`，缺省视为 `"pi"`；`PiModel` 增加 `codexEligible?: boolean`。
- 新建：`createSession(engine)`（330 行）在请求体里带 `engine`。所有 `onClick={() => createSession()}` 的入口（701、757、769、803、810、825、963 行）保持默认 Pi。只在主"新建任务"按钮（769 行）旁加一个引擎选择，用 `SearchableSelect` 或现有 `ComposerOptions`，选项为"Pi（默认）"和"Codex（试点）"。选择结果不落 localStorage，每次默认 Pi。会话一旦建立，不再提供切换。
- 未建会话时直接发消息（暂存附件、自动建环境）：沿用当前选择的引擎。
- Codex 会话中：
  - 隐藏权限模式"先计划后执行"（668 行），固定为执行；
  - 隐藏技能选择、业务执行选项、插话/排队选择（922-924 行）、子代理、会话树、压缩和依赖安装入口；
  - 思考等级只显示 `minimal/low/medium/high/xhigh` 与模型支持档位的交集；
  - 模型下拉只列出 `codexEligible` 的模型，列表为空时提示"没有 Responses 模型条目，请先在 AI 管理里配置"。
- 会话列表和标题显示引擎标记"Codex"。
- 过程区（833 行）：`piEventDetail` 对 `tool_start/tool_end` 按 `data.name` 分支。
  - `exec_command`：显示 `$ <command>`、退出码徽标（0 为成功色，非 0 为警告色）、输出摘要。输出放进 `<details><pre>`，默认折叠，最多显示末尾 40 行。
  - `file_change`：逐条显示 `kind path`。
  - `system_tool`：显示"系统数据：<tool>"。
  - `usage` 事件：显示"输入 N（缓存 M）· 输出 K"。
  - 标签表增加 `usage: "用量"`。
- 逐字显示：第 573 行改为 `piLiveText(events, latest.id, { clearOnUnboundAnswer: session.engine === "codex" })`，其余渲染不变。改 `lib/ai/pi-live-text.ts`，只新增这个可选参数。
- 文本一律按纯文本渲染，不用 `dangerouslySetInnerHTML`，不当作 Markdown 解析。

### 5.3 测试
- `lib/ai/pi-live-text` 的单元测试：不传参数时结果与现在逐条相同（回归）；传入 `clearOnUnboundAnswer` 后，不带 messageId 的 answer 会清空预览。
- 若仓库已有该视图的组件测试，就补测：Codex 会话隐藏指定按钮；`exec_command` 事件渲染命令和退出码；Codex 模型下拉只列 eligible 模型。若没有现成测试框架，则只做 `tsc` 和构建检查。
- 按 AGENTS.md 第 8 条，界面方案以可打开的 HTML 静态稿交付，不启动在线预览。

## 六、施工顺序

每一步单独提交，都能独立构建和测试；前一步合入后，后一步才开始。

| 步 | 内容 | 本地检查 | 真实 WSL Docker |
| --- | --- | --- | --- |
| 1 | 镜像层：runtime-lock、build_image、Dockerfile、label；容器脚本先放可以通过 `node --check` 的空壳 | `test_build_image.py` | **需要**：一次性构建 `pi-codex-probe:step1`，`docker run --rm` 时完全使用 `container_args` 的参数，执行 `codex --version` 并确认 label。用完删除镜像 |
| 2 | 容器内层：entrypoint 分支、codex-host、forwarder、config | `test_codex_host.mjs`、`test_codex_forwarder.mjs` | **需要**：一次性镜像 + 一次性卷。用 node 写一个小脚本驱动容器 stdio，充当假 runner，内置假 Responses 端点。核实：①请求体 `tools` 恰好等于 4.2 放行表（没有 web_search、multi_agent_v1）；②2.3 中各个 `-c` 键名有效；③`resume` 能读 stdin 的 `-`；④MCP 工具在请求里的命名格式；④b 假端点按 SSE 回放一段文本后，Codex `agent_message.text` 与 `output_text` 拼接逐字相同（决定 4.2a 能否绑定）；④c `--disable multi_agent` 后请求里没有 namespace 工具；⑤abort 后没有残留进程（看 `ps`）；⑥篡改 config.toml 后下一轮被覆盖。用完删除容器、卷和镜像 |
| 3 | runner 层：CodexSession、map_event、server.py 分派、history/idle 处理（见 7.2） | `test_codex.py` + 现有 pi_runner 测试 | 可选：用步骤 2 的镜像，由真实 runner 驱动一次假端点闭环 |
| 4 | Django 层：pi_codex、codex_stream（含逐字旁路）、`PI_REPORTING_RULES` 提取、gateway kind、引擎读写、worker、成本汇总；runner 的升级拒绝 | `test_pi_codex.py`、`test_upgrade_entry.py` + 现有 pi 测试 | 不需要。逐字旁路可以用假 SSE 做完整的单元测试。真实供应商的流式顺序（`output_item.added` 是否在 delta 之前）只能在步骤 7 看到 |
| 5 | 前端层，含 `piLiveText` 参数 | tsc、构建、pi-live-text 单测 | 不需要 |
| 6 | 合并后按 `PreparePiUpgrade`/`UpgradePi` 准备新镜像，并取得上线授权 | 按发布规范执行 | 发布器负责 |
| 7 | 对比试跑：直饮机近 30 天分析、吉客云近 30 天项目分析，Pi 与 Codex 各跑一次。第一轮同时验证 Codex 页面的逐字显示 | 用户操作 | — |

步骤 1 到 5 不会发出任何真实供应商请求。第一次真实调用发生在步骤 7，产生费用，需要用户在页面上发起。

## 七、风险与待确认（读代码后发现，方案未写或写得不够）

| 编号 | 问题 | 依据 | 处理 | 要用户决定 |
| --- | --- | --- | --- | --- |
| 7.1 | `multi_agent_v1` 是 namespace 类型工具，与"只放行 function 工具"冲突 | 探针第七节工具表 | **用户已定：关闭。** 每轮都用 `--disable multi_agent` 和 `-c features.multi_agent=false`，`config.toml` 里也关掉；Django 入口兜底拒绝 namespace。步骤 2 核实 | 已定 |
| 7.2 | 空闲停机和恢复依赖 Pi 的 `get_state`：`record_stop_history` 和 `verify_stopped_history` 调用 `register_session`。监控线程会对空闲的 Codex 会话调用它们，失败后进入 `workspace_guard_unknown`，会话变成 unknown | `server.py:609`、`workspace.py:234-244` | CodexSession 覆盖这两个函数：停机证据为 `{threadId, seq}`，恢复时 host 返回 `host_ready` 并确认 `CODEX_HOME/sessions` 下存在该线程文件。`apply_pending` 对 Codex 为空操作 | 否 |
| 7.3 | Pi 升级流程（`upgrade_linux.py:127`、`runtime_upgrade.py`）按 Pi 会话重建 Session，并迁移会话文件 | 代码 | **用户已定：** 存在未关闭的 Codex 会话时，`runtime_upgrade.prepare` 拒绝升级并报 `codex_session_blocks_upgrade`，`PreparePiUpgrade` 给出中文提示（见 3.1）。不为 Codex 写升级迁移 | 已定 |
| 7.4 | 文件类工具（`get_pi_dataset_export` 等）在 Pi 里由扩展把文件取进容器（`kind:'file'`）；MCP 结果只有文本，取不到文件 | `gateway-extension.mjs:130-140` | 试点的 MCP 目录排除这类工具，大数据量导出不可用，只能分页读 | 否（如需导出再加） |
| 7.5 | 页面要逐字显示 | 用户要求 | **用户已定：要逐字。** Django 读供应商 SSE 时旁路写 `provider_text_delta`（4.2a），与 Pi 共用显示链路。发给 Codex 的那一份仍在回合结束后整段到达，不影响页面 | 已定 |
| 7.6 | 卷对模型执行的命令可写，模型能改 `CODEX_HOME/config.toml` 和线程文件 | 方案第二节第 3 点 | 关键配置每轮用 `-c` 覆盖，`config.toml` 每轮重写；就算模型改了，网络、令牌和工具放行仍由容器隔离和 Django 判定。线程文件被改只影响本会话 | 否（方案已接受） |
| 7.7 | 业务口径文本（人民币分、Asia/Shanghai、TOP 不等于大盘、中文报告）放在容器里，模型能改掉 | `pi_gateway.py:150` | **用户已定：** 由 Django 追加到 `instructions` 末尾。文本出处是 `pi_gateway.py:150` 的内联字符串，提取成 `PI_REPORTING_RULES` 后两处共用。Chat 用的是另一段文本（`chat.py:43`、`lib/ai/tool-loop.ts:4`），两者措辞不同，所以复用 Pi 的那段 | 已定；如要改用 Chat 那段需另说 |
| 7.8 | 中转对 Codex 实际请求体的兼容性没有验证：管理页探针用的是我们自己的请求体，没有 `prompt_cache_key`、`parallel_tool_calls`、`include`、`reasoning.summary` | 第七节 | 步骤 7 第一轮就是验证。若中转拒绝，Codex 收到 400，本轮 failed（已知结果），需要换官方 API 或剥离字段 | 否（出问题时再定） |
| 7.9 | Codex 可能自己做上下文压缩，或请求 `/v1/responses/compact`、`/v1/models` | Codex 行为 | 转发程序拒绝白名单外的路径，并记 `local_reject`；步骤 2 抓包确认。如果压缩走普通 `/responses`，按正常模型请求计费 | 否 |
| 7.10 | 每个模型回合都写一条 PiDispatch(kind=codex_model)，并加密保存完整的 SSE 原文（最大 8 MiB）。一轮工具闭环可能有几十个回合，数据库增长比 Pi 快 | `pi_gateway.py:405` | 试点接受。完整接入时再考虑只保存摘要 | 否 |
| 7.11 | `request_user_input` 在 exec 非交互模式下无人应答 | 工具表 | 允许它出现在 tools 里，以满足 Codex 的启动；执行时由 Codex 自己返回不可用。页面不提供问卷 | 否 |
| 7.12 | `pi_native.authorize` 要求根树状态稳定、mode 合法。Codex 会话也会建 PiAgent 和 PiNativeState 行（`state_for`） | `pi_native.py:32-85` | 沿用：Codex 会话固定为 execute 模式，前端不提供切换，Django 拒绝 mode_set | 否 |
| 7.14 | Codex 的 `agent_message` 文本若与供应商 `output_text` 不逐字相同，预览与正式答案就无法绑定 | 4.2a | `clearOnUnboundAnswer` 兜底清空预览；步骤 2 核实 | 否 |
| 7.15 | 逐字旁路每 0.25 秒写一次 PiEvent，Codex 一轮可能有几十个模型回合，事件表增长比 Pi 快 | `pi_public_text.py` | 节流参数与 Pi 相同，试点接受 | 否 |
| 7.16 | 真实中转的 SSE 中 `output_item.added` 可能不在 delta 之前，或者缺少 `output_index` | 供应商差异 | 4.2a 遇到这种情况按 unknown 处理并冻结（安全但会中断）。步骤 7 的第一轮即可发现；如有必要，改为"缺 item 时按 output_index 隐式建 messageId" | 出现时再定 |
| 7.13 | 方案表建议固定 0.174.0，探针用的是 0.172.0 | 方案第三节 | 契约固定 0.172.0 | 否（如要 0.174.0 需重跑探针） |
| 7.17 | **已解决。** 最初发现：无论 `features.tool_search` 开关如何，`codex exec --json`（`wire_api="responses"`）发给中转的 `tools` 数组里从未出现任何 MCP 业务工具，配置的 `[mcp_servers.teruisi]` 在 `initialize` 之外从未被请求过 `tools/list`，只有 MCP resources 原语出现在工具表里 | 2.3 实测修正第 5 条、真实 WSL 探针与本机复现（codex-cli 0.172.0） | 根因是 `codex-forwarder.mjs` 的 `initialize` 结果缺 `protocolVersion`（MCP 规范要求必须有）且没有 `mcp-session-id` 响应头，Codex 把这个服务器直接丢弃，从不进入下一步。补上这两项后，Codex 正常完成 `initialize → notifications/initialized → GET /mcp → tools/list → …→ DELETE` 握手，并在模型决定调用时发出 MCP 的 `tools/call`。同时查清 MCP 工具的真实暴露形状：**不是** `mcp__teruisi__<tool>` 这种逐个 function，而是**一个 namespace** `{"type":"namespace","name":"mcp__teruisi","tools":[{"type":"function","name":"<原始工具名>",...}]}`；模型调用时 `function_call` 带 `namespace:"mcp__teruisi"` 和原始 `name`；对应事件是 `item.started`/`item.completed{item:{type:'mcp_tool_call',server,tool,arguments,result,error,status}}`。4.2 的 `tool_policy`、3.6 的事件映射、4.3 的描述已按实测改正，不再假设逐个 function 命名 | 已解决，不需要用户决定 |

## 八、工作量估计

| 层 | 规模 |
| --- | --- |
| 镜像 | 小：约 150 行改动，加一次真实构建 |
| 容器内 | 中：host 加 forwarder 约 450 行 JS，测试约 300 行 |
| runner | 中偏大：CodexSession 和映射约 450 行，server/workspace 分派约 100 行，测试约 400 行 |
| Django | 中偏大：pi_codex、codex_stream 约 400 行，逐字旁路约 80 行，`PI_REPORTING_RULES` 提取和升级拒绝约 40 行，gateway、service、worker 改动约 150 行，测试约 650 行 |
| 前端 | 小到中：约 220 行（含 `piLiveText` 参数） |
| 合计 | 代码约 2050 行，测试约 1400 行（逐字显示和三项决定共增加约 150 行代码、200 行测试）。按 Sonnet 写、Opus 审的分工，大约 7 到 8 个施工派工，仍是 2 次 WSL 实测（步骤 2 增加两项核实，不增加次数）。因为选了 Django 旁路，runner 和容器协议都不增加工作量 |
