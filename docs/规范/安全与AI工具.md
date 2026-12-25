# 鉴权、敏感数据与AI工具

路径约定：反引号中的代码、配置和工具路径均相对仓库根目录；Markdown 链接相对本文件。

- 吉客云后台 PowerShell 凭据/进程核验使用显式 UTF-8 标准流，禁止依赖控制台编码设置；Node 按流解码多字节字符。凭据状态验收必须包含无控制台子进程和隔离 DPAPI 夹具，不能仅用交互终端的 ready 判断后台可用。原 ACL、CurrentUser、身份绑定及凭据类失败停止规则保持不变；详见 `docs/自动化/吉客云/吉客云DPAPI登录配置.md`。

- 应用角色固定为 `viewer`、`analyst`、`operator`、`admin`。所有权限和数据 scope 均使用服务端 `requireAppPrincipal()` 得到的真实身份；客户端、模型参数和请求正文中的身份/角色声明不可信。
- 店铺账号（`scope.stores`，编号取自两份店铺配置的 `storeKey`）的店铺是权限上限：只能是 `viewer`，仓库、渠道、平台三项必须为空；页面与成本授权在 `access_control_staff_profiles`，缺省即没有。解除绑定只认权限接口里的 `unbindStores: true`，同一请求须停用账号，且不能改成不限范围；其他请求不得放大店铺账号。接口默认拒绝这类账号，放开时必须同时声明 Django 的 `verify_principal(request, store_page=…)` 与 Next 的 `requireAppPrincipal(roles, { storeScoped: { page } })`，查询按 `resolve_principal_stores`（网页端 `resolvePrincipalStores`）的结果过滤，不直接用绑定编号（里面含已停用的店）；不得用 `platforms` 代替店铺，不靠前端隐藏当权限。编号到网店名、吉客云渠道只走 `store_scope` 精确对照（`backend/access_control/store_scope.py`、`lib/auth/store-scope.ts`），不裁后缀、不猜。每次放开页面前必跑两个接口遍历测试（`access_control.tests.test_store_scope`、`tests/store-scope-permissions.test.ts`）；CI 只含后者，没有 Django 环境，前者须手动跑。转发身份时保留 `stores`、`pages`、`canViewCost`。员工入口签名密钥 `TERUISI_DJANGO_STAFF_SECRET`（请求头 `X-Teruisi-Key: staff`）只认 `viewer` 加非空店铺，须与主密钥不同。
- 读取也要应用 principal scope；写入、配置、导入、发布、回滚、删除等操作按现有角色契约收紧，不能为了修复页面流程绕过鉴权。
- `.dev.vars`、API Key、Token、Webhook、AES Key、浏览器登录状态和原始客户聊天不得提交、打印到日志、写进审计摘要或持久记忆。列表接口只返回掩码。
- AI 模型域名若被代理 DNS 返回为 `198.18.0.0/15` 虚拟地址，只能对已有精确 HTTPS origin 白名单中的域名，通过固定公网 HTTPS DNS 取得并校验真实公网单播 IP 后固定连接；保持原域名 TLS 校验、总超时、响应上限、禁止重定向和模型 POST 不自动重发。不得放行虚拟地址段、私网或关闭证书验证；DNS 查询不得携带模型密钥和对话正文，内部回环工具桥不走该恢复路径。说明见 `docs/使用手册/AI助手/ai-assistant-setup.md`。
- 本地免登录管理员仅在 `TERUISI_LOCAL_DIRECT_ACCESS=true`、`TERUISI_RUNTIME_ENV=development` 与真实开发/受控本地构建标记同时满足时可用，并必须在 Worker 入口和身份解析两层把请求限制到精确回环地址；Host 不能作为开发证明，LAN 地址、任意域名和 DNS rebinding 必须失败关闭。所有非 Webhook AI 写请求还必须提供精确同源 `Origin` 或明确的 `Sec-Fetch-Site: same-origin`；生产环境必须保持拒绝匿名直连。
- 外部回调必须验签、解密、校验接收方并防重。聊天平台消息不能绕过后台权限直接修改运营数据。
- AI 编程助手（含受委派的子代理）默认只在仓库及其 worktree 内读写，不读写生产运行目录：Mac 上为运行副本 `本机文件/运营系统迁移/系统源码`（含其 `.runtime/`、`.wrangler/`）及 `~/运营管理系统业务数据`；Windows 历史上为 `D:\teruisi-runtime`（及相邻的 `django-sales-screenshot-profile` 等）。确需排障时只做只读、限定到具体文件或目录，不递归遍历、不修改权限与内容。部分 AI 编程助手的 Windows 沙箱（AppContainer，SID 以 `S-1-15-2-` 开头）读取某目录后，会给该目录加上只读 ACE；这会让运行目录和钉钉定时截图目录的精确 ACL 校验失败、发送员无法启动。定时截图目录校验仅放过此类只读 AppContainer ACE（见 `tools/django-ai.ps1` 的 `Assert-DingTalkScreenshotProfile`），运行目录发布契约不放宽；发现多出此类 ACE 时报告并按受控流程收紧，不自行手工改 ACL。

## 中央 AI 工具注册表

- AI 面向用户的自我介绍、系统称呼和连接测试文案使用中文名称，不添加 TERUISI 英文品牌前缀。保留既有内部标识、协议字段、数据库角色、环境变量及路径；不得以清理显示文案为由改动这些运行契约。

- 钉钉无响应排障必须区分 Stream 建联、callback 接收/拒绝、持久入队、模型处理与外部投递。进程 running、历史 connected 或定时任务 sent 不能替代新聊天验收；使用 `callback_received/accepted/rejected/unavailable` 固定标签及账本状态定位，不输出原始消息、身份 ID、凭据、Webhook 或 ticket，不自动重放旧消息和未知结果。诊断日志上线不等于聊天故障已修复，说明见 `docs/使用手册/AI助手/dingtalk-readonly-ask.md`。

- `run_pandas_analysis` 的 Python 代码只能在独立 Linux/rootless 容器执行；Worker 与 Django 仅做权限内数据集导出、签名传输和被动结果验证，不得使用宿主 Python 或 AST/eval 过滤模拟隔离。容器必须无网络、无宿主挂载/业务凭据、固定镜像与资源配额，成功或失败都须核验精确清理；源分页/字段截断、权限变化、未知执行或清理失败均失败关闭。源码接入不代表独立运行环境已部署，采用门禁见 `docs/技术专题/AI助手/ai-pandas-sandbox.md`。

- 钉钉“志高助手”问数使用独立 `dingtalk_chat` surface，在中央注册表逐项开放跨系统领域的只读工具，嵌套数据集查询必须保留此 surface；不得把未来新增工具自动开放给机器人。AI 群设置独立于周报，由 AI 0008 的 `ai_dingtalk_settings` 保存，仅无范围限制的管理员可改；受控接收器首次启动采用 runtime 中已有应用身份和群，后续启动不得覆盖管理员设置。组织/应用/staffId 与系统 principal 仍显式绑定，接收、执行、发送前重查；群名、精确 ID 和机器人入群关系在外发前动态核验。群内 @ 的回执和结果回复原群，私聊回复原提问者；禁止失败后改投私聊或其他群。群、用户和单聊历史隔离，配置版本变化撤销旧请求，不附加个人记忆或知识库，不开放凭据、原始客户聊天或其他用户私有内容。接收/投递账本属于 Django AI 域，使用既有 authority，外发未知结果不重试。新增表进入角色、readiness、备份和恢复清单；旧 45/46/48 表备份按其迁移版本继续验证。此增强须经受控发布后才改变首版生产行为，未经授权不得启动真实监听。销售品牌仍按 ERP 当前品牌精确关联。详见 `docs/使用手册/AI助手/dingtalk-readonly-ask.md`。

- 所有供模型调用的系统能力必须且只能在 `lib/ai/tool-registry.ts` 声明一次。不得从数据库表、任意 SQL、API 路由或 handler 自动暴露工具。
- 每个条目必须包含稳定名称、标题、精确描述、`additionalProperties: false` 的对象 JSON Schema、允许角色、`scopePolicy`、`risk`、annotations、有界执行策略和可调用 handler。
- 执行策略必须明确入口 surface、超时、响应字符上限和单请求调用上限。内联直调只允许只读工具；写入或危险工具必须走人工确认或持久化后台任务，不能伪装成只读。
- **会话级「全程自动授权（`executionAuthorization: "full_auto"`）」例外与底层数据只读红线**：仅限无数据范围限制的超级管理员（`role == "admin"` 且 `scope is None`）在非单店、非计划模式的智能体会话底栏显式开启，持久化于该会话 `PiWorkspace.state_json`，新建会话默认回落为 `execute`。开启后，当轮冻结 `"fullAuto": true` 至 `PiOperation.payload_json`（模型参数或协作子代理无法自行提权，且 Codex 子代理强制剥离写工具），允许 `execute_inventory_plan_action`、`execute_workflow_operation_action`、`execute_auxiliary_config_action` 与 `prepare_dingtalk_action_draft` 跳过人工确认卡，经统一 `AiConfirmedActionDraft` 账本（按 `(operationId, payloadDigest)` 幂等防重与审计）直接调用对应领域签名 `writer` 或 DWS 桥落库。**底层业务事实数据永久不可更改红线**：销售订单底表、财务账单底表、网店日数据/推广底表、ERP 货品主档、各仓实时库存/库龄/入仓原始快照、市场榜单采集快照、客服原始会话、账号权限、凭据密钥与审计账本在任何授权档位下均为 0 篡改接口、数据库角色物理隔离。
- 工具执行使用真实 principal 做角色和 scope 校验，输入和输出均有界且可取消。审计必须记录真实 actor、surface、request/invocation ID、脱敏参数摘要、状态、行数、耗时、响应摘要和错误码；审计不可用时应失败关闭。
- 每次注册表变更都要测试：名称唯一且条目完整、OpenAI/Anthropic schema 一致、handler 存在、角色与 scope 过滤、surface 和风险限制、参数/结果/调用次数边界，以及 registry/catalog/execution 同步。新增可检索业务数据却没有注册有界只读工具，或只有 schema 没有 handler，均视为失败。

- `risk: "external_network"`（`web_search`/`web_fetch`/`image_generate`）仅限无数据范围限制的管理员在 Pi/Codex 每轮对话时显式授权，授权冻结进该次 `PiOperation.payload_json`，之后的工具参数或模型文字不能扩大授权；计划模式和限定单店铺环境一律不展示也不可调用这三个工具。Codex 协作子代理（`client_metadata["x-openai-subagent"]`）不会在自己声明的工具目录里看到这三个工具，且系统提示不会告诉它已获授权——这是协作式限制，依赖子代理模型不去调用未声明的工具；`codex_mcp` 网关通道本身不携带线程标识，技术上无法在工具真正执行时判断某次调用是否来自子代理，因此这不是强制执行的边界，不能当作独立安全层使用。

- AI 浏览器工具（`browser_open`/`browser_read`/`browser_screenshot`/`browser_tabs`/`browser_act`）沿用上一条的授权边界，由本轮 `network.browser` 单独授权并冻结。与联网、生图不同，它不要求用户逐轮点选：管理员在 AI 管理里启用总开关后，对话页默认随每条消息带上该授权，由 AI 判断是否使用，用户可在当前对话关闭。开启 `full_auto` 的会话除外，须逐条手动打开，因为网页内容不可信，而该会话的写工具不经人工确认。不提供执行脚本、上传、下载和拖动。浏览器由宿主机回环签名服务 `tools/mac/ai_browser_bridge.mjs` 启动，使用独立数据目录和端口；不得连接用户日常 Chrome，不得使用店铺取数的 Profile、端口或运行锁。内部地址对整个浏览器拦截，因为本机访问运营系统免登录即为管理员；店铺后台、推广后台、吉客云、支付和网银由 `config/ai-browser-policy.json` 拦截。密码和验证码类输入框的内容不得进入页面文字或截图；日志与审计不记录完整网址、标题和正文。注册表的 `maxCallsPerRequest` 不约束 Django 派发的工具，浏览器工具的单轮次数上限由 `backend/ai_assistant/pi_browser.py` 执行，两处数值须一致。
- AI 浏览器的点击、输入、选择、勾选和按键（`browser_act`）由浏览器服务读取真实页面元素后分三级，模型的说法和提示词都不能降低级别：普通链接、翻页、页签、展开和搜索直接执行；其余默认须用户确认，新出现的按钮归入这一级；付款、投放出价、账号安全、登录、密码、验证码、银行卡和文件上传一律拒绝。确认卡是 `browser_action_draft`，只能由 `pi_browser` 调用 `action_drafts.create_browser_draft` 生成，只能由本人在网页上逐张确认；确认码、钉钉、定时任务和 `full_auto` 都不得代为确认。一张卡最多执行一次：先作废再执行，执行前核对网址和元素，有变化就不执行最后一步；最后一步发出后读不到结果时须报“结果不确定”，不得报“未执行”，也不得自动重试。卡片展示的网页文字按不可信内容处理。分级规则在 `tools/mac/ai_browser_policy.mjs`，约定见 [第二批约定](../ai-browser-act-20261224/CONTRACT.md)。

- `web_search` 的服务商配置优先读取 `ai_web_search_settings`（管理员可在界面编辑的单行表），没有该行或其 `provider` 为空时回退到环境变量 `TERUISI_WEB_SEARCH_PROVIDER`/`_API_KEY`/`_BASE_URL`/`_MODEL_ID`；两条路径最终都汇入同一组适配器（`bocha`/`tavily`/`model`），凭据只在真正发起请求时解密，列表与状态接口都不回显密钥本身。`model` 适配器不调用独立搜索 API，而是复用已启用 Responses 协议（`generationOptions.openaiApiMode = "responses"`）的 `AiModels` 配置，向该模型自带的联网搜索能力发起一次 Responses 请求，解密凭据、校验来源 origin 白名单的方式与 Codex 主线程请求模型完全一致；该模型未启用 Responses 协议时报“未配置”，不会以错误协议发出请求。此模式下搜索实际在模型供应商一侧的服务器完成，我方既不触达也看不到具体检索过程或所访问的网页内容，只拿到模型返回的回答文本与引用链接；按 `chat.dispatch_budget` 的全局/单人/单模型日限额计入该模型的真实派发次数（`bocha`/`tavily` 不计入），不产生独立搜索 API 费用。
