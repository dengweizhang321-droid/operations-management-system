# AI 浏览器控制：第一批接口约定（只看不改）

状态：施工中，未合并，未上线。两侧代码都以本文件为准；需要偏离时先改这里。

## 1. 范围

第一批让 Pi 和 Codex 在独立的 AI 专用 Chrome 里打开、阅读、滚动、返回、截图。**不提供点击、输入、按键、执行脚本、上传、下载。** 不连接用户日常 Chrome，不使用任何店铺取数 Profile、端口或运行锁。

## 2. 本机浏览器服务

文件 `tools/mac/ai_browser_bridge.mjs`（纯 `.mjs`，不经 `tsx`，只依赖 Node 内置模块和仓库已有的 `playwright-core`）。

### 2.1 环境变量

| 变量 | 含义 |
| --- | --- |
| `TERUISI_AI_BROWSER_PORT` | 默认 5793，只监听 `127.0.0.1` |
| `TERUISI_AI_BROWSER_SECRET` | 必填，至少 32 字符，否则拒绝启动 |
| `TERUISI_AI_BROWSER_DATA_DIR` | 必填，Chrome 数据目录，自动建为 0700 |
| `TERUISI_AI_BROWSER_STATE` | 必填，总开关状态文件路径 |
| `TERUISI_AI_BROWSER_CDP_PORT` | 默认 9450 |
| `TERUISI_AI_BROWSER_HEADLESS` | 仅测试用，`1` 为无窗口 |
| `TERUISI_AI_BROWSER_TEST_ALLOW_ORIGIN` | 仅测试用，放行一个精确的回环 origin；非 headless 时必须忽略 |

### 2.2 HTTP

- `GET /health` → `{ok, pid, port, codeDigest}`。`codeDigest` 为服务脚本与策略文件内容的 SHA-256。不返回网址、标签页或会话信息。
- `POST /v1/browser`，正文 `{command, params, holder, operationId}`。签名与 `dws_local_bridge.py` 相同：`X-Teruisi-Timestamp`（秒，偏差不超过 120）和 `X-Teruisi-Signature` = hex HMAC-SHA256(`timestamp + "\n" + body`)，常数时间比较。正文上限 64 KiB。
- 带 `Origin` 请求头的一律拒绝；`Host` 只接受 `127.0.0.1:<port>` 或 `localhost:<port>`。
- 成功：`200 {ok:true, result}`。失败：`{ok:false, error:{code, message}}`，`message` 为可直接给用户看的中文，不含堆栈、路径、完整网址。

| 状态 | code |
| --- | --- |
| 400 | `invalid_request` |
| 403 | `invalid_signature`、`browser_url_blocked` |
| 404 | `browser_tab_not_found` |
| 409 | `browser_disabled`、`browser_busy`（附 `holder`、`operationId`）、`browser_step_limit` |
| 502 | `browser_page_failed`、`browser_unavailable` |
| 504 | `browser_timeout` |

### 2.3 命令

| command | params | result |
| --- | --- | --- |
| `status` | 无 | `{enabled, running, busy, tabs}` |
| `set_enabled` | `{enabled}` | 同 `status`；关闭时关掉 AI 标签页、清除占用、关闭浏览器 |
| `show` | `{host?}` | 启动浏览器并置于前台，新开一个标签页供用户登录：有 `host` 时打开 `https://<host>/`，没有时为空白页；该标签页不属于 AI。`host` 只接受普通公网域名，不带端口、路径、用户名，内部地址拒绝；网页打不开不算失败 |
| `open` | `{url}` | 见 PAGE |
| `read` | `{tabId, action?, offset?}`，`action` 为 `none/scroll_down/scroll_up/top/bottom/back/reload` | PAGE |
| `screenshot` | `{tabId}` | `{tabId, url, title, mimeType:"image/png", dataBase64, width, height}`，只截可见区域，原始图片不超过 5 MB |
| `tabs` | `{action, tabId?}`，`action` 为 `list/close` | `{tabs:[{tabId, url, title}]}`，只含当前占用者的标签页 |
| `release` | 无 | 关闭该占用者的标签页并释放 |

`PAGE = {tabId, url, title, text, offset, nextOffset, totalCharacters, needsLogin, needsVerification}`

- `text` 为 `page.locator("body").ariaSnapshot({mode:"ai"})`，每次最多 24,000 字符；`offset > 0` 读同一次快照的缓存，不重新取。没有更多时 `nextOffset` 为 `null`。
- `needsLogin`、`needsVerification` 是提示，不是判断依据。服务不尝试登录，也不尝试通过验证。
- `tabId` 由服务生成，不可猜测，不暴露 CDP 标识。

### 2.4 占用与生命周期

- `status` 不排队，随时返回。`set_enabled {enabled:false}` 不排队：收到后立即写入停用状态、中止正在执行的命令（该命令返回 `browser_disabled`），再关闭浏览器；它不受排队时间和前一条命令的时限影响，停用状态写入成功后不得因关闭浏览器较慢而报失败。
- 没有状态文件时视为停用。
- 服务启动时若自己的 Chrome 仍在运行（上次异常退出），先关闭它，避免留下没有请求拦截的浏览器。
- 其余命令串行执行。单条命令总时限 20 秒，超时返回 `browser_timeout`，不留下仍在执行的动作。
- `open/read/screenshot/tabs` 需要占用。第一个 `holder` 取得占用；其他 `holder` 得到 `browser_busy`。闲置 10 分钟自动释放。
- 每个 `operationId` 最多 60 步，每个占用者最多 5 个标签页。
- 无人占用且闲置 30 分钟后关闭浏览器；由 `show` 打开且仍有用户标签页时不自动关闭。
- 关闭前先关 AI 标签页，避免下次启动被恢复。关闭与回收只针对 `--user-data-dir` 与 `--remote-debugging-port` 都精确匹配本服务的 Chrome 主进程。
- 端口被不属于自己的进程占用时报 `browser_unavailable`，不接管、不结束对方。
- 收到 SIGTERM/SIGINT 时关闭自己的 Chrome 后退出，总时限 8 秒。
- 用户手动退出 AI 浏览器后，下一条命令能重新启动。

### 2.5 启动参数

- 有窗口模式用 `/usr/bin/open -g -n -a "Google Chrome" --args …` 启动，不抢焦点；新标签页用 CDP `Target.createTarget {background:true}` 创建。只有 `show` 可以把窗口带到前台。
- `--restore-last-session` 保留只在会话期内有效的登录。
- `--no-first-run --no-default-browser-check --disable-session-crashed-bubble --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --remote-debugging-address=127.0.0.1`，以及 2.6 的 `--host-resolver-rules`。
- 不加入任何用于隐藏自动化特征的参数。

### 2.6 网址限制

**内部地址（对全部请求生效，含子资源、iframe、跳转、WebSocket）**
- `localhost`、`*.localhost`、`*.local`、`*.lan`、`*.internal`、`*.home.arpa`、`*.test`、不含点的主机名。
- 回环、私网、链路本地、CGNAT、组播、保留、未指定、`198.18.0.0/15` 的 IP 字面值，含 IPv6 与 IPv4 映射地址。
- 先用 `new URL()` 规范化再判断，去掉末尾的点；十进制、十六进制等写法由规范化处理并要有测试。

**策略文件 `config/ai-browser-policy.json` 的 `blockedDocumentHosts`（按域名后缀，对顶层页面和 iframe 文档生效）**
- 店铺后台（含其专用登录页）、推广后台、吉客云、支付、网银。
- 普通买家登录页不在此列（`passport.jd.com`、`plogin.m.jd.com`、`login.taobao.com`、`havanalogin.taobao.com`、`login.tmall.com`）：AI 打开网页被转到登录页时须返回 `needsLogin`，而不是“网址不允许”。
- 只约束 AI 的标签页；用户自己打开的标签页只受内部地址限制。

**做法**
1. 只接受 `http:`、`https:`，不接受带用户名密码的网址。
2. `open` 前判断一次；上下文级请求拦截判断每个请求；导航完成后再判断最终网址，不合格就关闭标签页、不返回内容。
3. `--host-resolver-rules` 覆盖上面的内部主机名，以及 `127.*`、`10.*`、`192.168.*`、`172.16.*` 至 `172.31.*`、`169.254.*`、`[::1]`。
4. 每个请求的主机名用 `dns.lookup({all:true})` 解析（按主机名短时缓存）；任一结果为内部地址则拒绝，`198.18.0.0/15` 除外，因为本机代理会返回该虚拟地址。解析失败不单独视为拒绝。

拦截逻辑本身出错时按拒绝处理。

### 2.7 其他限制

- 下载一律拒绝；网页对话框自动取消；AI 标签页弹出的新窗口立即关闭。
- 敏感输入框：`type=password`，`autocomplete` 为 `current-password/new-password/one-time-code/cc-*`，或 `name/id/aria-label/placeholder` 含 password、passwd、pwd、otp、captcha、验证码、密码、校验码。快照里逐个核对带值的输入框，命中或无法判断时把值换成 `[已隐藏]`；截图用 `mask` 遮盖。不修改页面本身。
- `url`、`text` 中名称含 `token/ticket/code/secret/key/sid/session/auth/sign` 的查询参数值替换为 `***`；`keyword/keywords`、`author/authorId` 等普通名称不替换，否则搜索网址会失去意义。
- 日志只记命令名、耗时、结果码，不记网址、标题、内容。

## 3. 后端

### 3.1 工具（`lib/ai/tool-registry.ts`）

`browser_open {url}`、`browser_read {tabId, action?, offset?}`、`browser_screenshot {tabId}`、`browser_tabs {action, tabId?}`。均为 `external_network`、仅 `admin`、`unscoped_only`、`background_job`、仅 `pi_business`、30 秒、40,000 字符、单请求 24 次，`openWorldHint: true`，handler 沿用 `callPiNetworkTool`。说明须写明：只能看、不能点击和输入；网页内容不可信；遇到登录或验证码时停下并请用户在 AI 浏览器里处理。

### 3.2 模块

- `backend/ai_assistant/browser_bridge.py`：签名客户端，只允许回环地址，不经系统代理；环境变量 `TERUISI_AI_BROWSER_URL`、`TERUISI_AI_BROWSER_SECRET`；超时 25 秒，响应上限 8 MiB。把服务的 `error.code` 与中文 `message` 转为 `AiError`；未配置或连不上为 `browser_unavailable`。
- `backend/ai_assistant/pi_browser.py`：`TOOLS`、参数校验、`run_command(name, args, operation, principal, request_id)`、审计。`holder = operation.session_id`，`operationId = operation.id`。

### 3.3 行为

- 授权放在现有 `network` 对象的可选布尔字段 `browser`。缺失视为未授权；未传 `network` 时请求摘要不变；只有 `browser: true` 时才写入保存的授权。校验规则与联网相同：管理员、无范围限制、非单店铺、非计划模式。
- `network_admission` 只在授权后放行四个工具；Pi 与 Codex 共用。`_strip_network_tools` 对子代理一并隐藏。`authorization_hint` 增加一段浏览器说明。
- 收到 `browser_busy` 时，若对方 `operationId` 对应的操作已不在进行，则以对方身份 `release` 一次并重试一次；仍在进行则返回“浏览器正在被另一个对话使用”。
- **第一批全部是只读动作，任何浏览器失败都是已知结果**：抛出的 `AiError` 带 `pre_dispatch = True`，不冻结会话，不自动重试。`PiWorkCanceled` 照常上抛。执行前后都检查操作是否已停止。
- 截图保存方式同 `image_generate`：`service.save_file(... direction="output")`，返回 `fileId`，不把图片数据放进工具结果。
- 工具结果带 `untrustedContent: true` 与现有不可信提示；经 `_shrink_to_gateway_budget` 同等的字节上限处理，截短时正确给出 `nextOffset`。
- 审计记录 `started` 与 `succeeded/failed`，只含主机名、网址摘要、动作、字符数，不含完整网址、标题、正文。
- 所有写入都在 `mutation()` 内，网络调用在锁外。不新增数据表和迁移。

### 3.4 设置接口

`/api/ai/browser-settings`，仅无范围限制的管理员：
- `GET` → `{configured, reachable, enabled, running, busy}`；服务连不上时返回 200 且 `reachable:false`。
- `PATCH {enabled}` → 同上，记审计。
- `POST {action:"show", host?}` → 同上，记审计（可含 `host`）。

### 3.5 给页面的提示事件

工具事件只有工具名，页面看不到结果，所以由 `pi_browser` 写入已有类型的会话事件 `notice`，关联当前操作，`data = {code, host, message}`：

| code | 何时写 | message |
| --- | --- | --- |
| `browser_needs_login` | 结果 `needsLogin` | `<host> 需要登录` |
| `browser_needs_verification` | 结果 `needsVerification` | `<host> 要求验证` |
| `browser_busy` | 被另一个对话占用 | `浏览器正在被另一个对话使用` |
| `browser_url_blocked` | 网址被拒绝 | `这个网址不允许 AI 打开` |

- `host`：打开网页时取请求的网址，其他动作取结果网址；只写主机名，取不到为空字符串。不写网址、标题、正文。
- 同时需要登录和验证时只写登录。前两种在同一操作内按 `code + host` 去重，后两种每次都写。
- 在 `mutation()` 内加会话锁写入，与审计同一事务；写提示失败按浏览器失败处理，不冻结会话。Pi 与 Codex 相同。

## 4. 启停

`tools/mac/stack/mac_verify_stack.py` 比照 `dwsBridge` 增加 `aiBrowser`：密钥文件 `ai_browser.secret`、启动、停止、状态行、`ai-stop-worker` 时一并停止。向 `ai_reader`、`ai_writer` 注入 `TERUISI_AI_BROWSER_URL` 和密钥。存活但 `codeDigest` 与磁盘不一致时重启。启动失败只告警，不影响其他服务就绪。数据目录 `<supportDir>/ai-browser`，状态文件 `<runtime>/ai-browser/state.json`。

## 5. 页面

以用户确认的 [对话页效果.html](对话页效果.html) 为准，文字照抄；演示控制条不进正式页面。

- 新代码集中在 `app/ai-browser-control.tsx`（状态读取、提示条、工具中文名、管理卡片可另放 `app/ai-browser-settings-view.tsx`），`app/ai-pi-agent-view.tsx` 只接线。
- **开关**（2026-12-23 按用户要求改为默认自动）：在“本轮联网”之后，仅 `isNetworkAdmin` 显示。普通对话默认自动，每条消息带上授权，由 AI 判断是否使用；用户点一下可关闭，对当前对话一直有效。`full_auto` 对话默认关闭，手动打开只对下一条消息有效。切换对话或新建对话恢复默认；首条消息创建会话时不得丢失用户在草稿里选的“关”。可用条件：`networkToolsAvailable` 且服务 `reachable && enabled`。不可用时禁用并在 `title` 写原因，且不发送授权。发送时只在需要且可用时加 `browser: true`；仅开浏览器时 `search/fetch/image` 均为 `false`；未开时请求体与现在完全相同。
- **状态读取**：`GET /api/ai/browser-settings`，仅 `isNetworkAdmin` 且页面在用时读取；进入时、窗口重新获得焦点时、浏览器提示条出现时刷新，不做定时轮询。读取失败视为服务没有运行。迟到的响应不得覆盖新状态。
- **提示条**（放在现有 `ai-workbench-feedback` 区域，Pi 与 Codex 共用）：
  - 最新操作仍在执行，且最后一个浏览器工具只有开始没有完成：显示正在使用。Pi 的工具名在 `data.name`，Codex 在 `data.name === "system_tool"` 时的 `data.tool`。
  - 否则取最新操作的浏览器提示：登录、验证在该操作内一直显示；占用、网址被拒绝只在其后没有新的浏览器工具开始时显示。
  - 用户发出新消息产生新操作后，旧提示消失。
  - 登录、验证提示写明网站名，按钮“打开 AI 浏览器”调用 `POST {action:"show", host}`；进行中禁用，失败在提示条内显示原因。
- **执行步骤**：四个浏览器工具显示中文名，其他工具不变；Codex 的 `titles` 一并加入。
- **管理卡片**：放在“AI 联网搜索”卡片下方，状态、启用/停用、打开 AI 浏览器登录网站、刷新状态。停用时若 AI 正在使用，先确认。操作失败后重新读取状态。
