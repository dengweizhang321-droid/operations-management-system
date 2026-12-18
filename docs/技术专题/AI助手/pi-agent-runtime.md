# Pi Agent 工作区运行说明

Pi Agent 位于“AI 对话 → 输入区 Agent”，可在同一页面切换 Chat / Agent；两种模式分别保留会话、草稿和请求，切换不停止后台任务。原 Agent 工作流、DAG 与 pandas 沙箱继续使用各自路径。Pi 使用独立 Django 队列、操作账本、独立 Runner 和真实 `@earendil-works/pi-coding-agent@1.3.0` RPC 进程。

## 使用

1. 选择已启用的系统模型与运营分析技能，创建环境。技能来自已部署的可信资源包，并在每轮记录版本、内容摘要和资源清单。
2. 输入任务。可选择销售推广库存联合分析、库存积压与补货建议、Excel 报告；也可明确使用 `/skill:技能标识`。脚本在独立容器执行，不能获得业务写权限。
3. 查看执行状态、来源清单和文件，下载产物。上传文件是本环境内的不可信输入；HTML 等活动内容只作附件下载。
4. 下一轮沿用同一环境、工作文件和 Pi 历史。刷新或失联只恢复状态，不重发 prompt；结果未知时保留原操作栅栏。
5. 只保留一家店时，填写独立的“本轮店铺”平台和精确店名。服务端强制此范围，并切换新环境代际，隔离旧上下文和产物。单店环境只能使用有明确店铺归属的获准工具；不把仓库或 ERP 渠道假定为店铺。

来源分页完整不等于跨页原子快照。导出保留查询、字段、单位、来源域、版本、截止日、行数、完整性、文件 SHA 和缺口说明；无法证明的水位和映射不会补成完整事实。现有逐行明细的管理员限制保持。

## 首次安装与启动

源码合并和结构迁移不代表 Runner 已启用。默认没有 Pi 配置时不启动新执行器，不影响原 AI。

先在独立 rootless WSL 环境按 `containers/pi-agent/Dockerfile` 和锁文件构建并核验精确镜像 ID；本任务验证材料见 [Runner 证据](../../piagent-phase1-20261017/runner-validation.md)。镜像只能固定为 `sha256:<64位摘要>`，不使用浮动标签。构建所用 Node/Python 和 npm 包摘要均保存在该证据中。

由操作者在已采用对应源码、AI reader/writer 已停止时执行一次原生准备入口：

```powershell
& "D:\teruisi-runtime\django-sales\app\tools\django-ai.ps1" `
  -Action PreparePi -PiImage "sha256:<已核验的镜像ID>" -PiSkillVersion "1.0.0"
```

该命令复用现有 AI authority 和受管互斥，自动生成独立随机通道密钥；Windows 仅存当前用户 DPAPI 密文，Linux 私有密钥只经 stdin 写入。它安装固定源摘要的 Runner 和 user unit、写入绑定镜像及来源的 Pi 配置，**不启动服务，不启用独立登录自启动**。之后由原 AI Start/Stop 管理 Runner 和独立 Pi worker。无需在聊天中提供密钥或手抄 authority。

准备失败时保留 `config/pi-agent-prepare-intent.json` 及原现场，不删除记录后重做，也不自动换操作 ID。已有配置的升级不走首次准备命令。签名状态检查：

```powershell
& "D:\teruisi-runtime\django-sales\app\tools\django-ai.ps1" -Action PiCheck
```

正式准备、迁移、服务启停和采用按当前原生发布规范及当次授权执行；不默认要求用户点击BAT。有限结构recipe、Runner升级安装器及隔离证明随任务交付，准备不等于上线。

## macOS 运行方式

2026-12 起 Windows 停用，Mac 为唯一运行环境。Linux 隔离层由 Lima 虚拟机 `teruisi-ai`（Apple Virtualization、aarch64、Ubuntu 24.04）代替原 WSL 发行版 `TERUISI-Pandas`，其余边界不变：

- 虚拟机内仍是 `teruisi-pandas`（UID 1000）账号、rootless Docker、`teruisi-pi-runner.service` 与 `teruisi-pandas.service` 两个 systemd user unit；Linux 侧安装、升级和 broker 代码与 WSL 相同。Docker socket 不出虚拟机，Mac 上的 Django 账号接触不到它。
- 虚拟机不挂载任何 Mac 目录，只把 8121、8123 转发到 Mac 回环地址，其余端口一律不转发（`tools/mac/lima/teruisi-ai.yaml`）。模型网关通过独立 ssh 连接反向映射到虚拟机内 `127.0.0.1:8112`，不复用 Lima 的 ControlMaster，进程退出即撤销。
- 镜像原生 arm64：`containers/pi-agent/runtime-lock.json` 的 `platforms."linux/arm64"` 固定 Node、uv 与 Codex 的 arm64 包和二进制摘要；Pi、npm、package-lock 和多架构基础镜像索引与 amd64 共用。构建：`python3 containers/pi-agent/build_image.py --platform linux/arm64 --transport lima ...`。
- Mac 侧控制入口 `tools/mac/ai_runtime.py`：`provision`（固定版本 Docker 并锁定升级、委派 cgroup、rootlesskit AppArmor 放行、为 Pi 准备创建 `~/.cache`、为 pandas unit 关闭 PrivateTmp；可重复执行，委派配置不变时不重启 broker 账号的 user manager）、`preflight`（与 broker 完全相同的九项隔离条件，并在时差超过 5 秒时校时）、`prepare-pi` / `prepare-pandas`（只创建、不启动、不覆盖，复用 Linux 侧安装逻辑）、`upgrade-pi`（已停 `pi_worker` 前提下复用 Linux `pi_runner.runtime_upgrade` 完成新源码/镜像准备、旧 Runner 停止、账本备份迁移、user unit CAS 切换、签名探针及 Mac `pi-agent.json` 原子更新）、`reconcile-frozen-holds`（默认只读观察；`--apply` 仅在 `pi_worker` 与 Runner 已停机时，对 Django 已确认 `frozen` 且容器确已停止的 `resumeHold` 残留项移除死容器壳、保全命名卷并将账本状态对齐为 `frozen` 审计记录）、`start` / `stop` / `status`。密钥为 `~/Library/Application Support/TeruisiMac/ai-runtime/secrets/` 下的 0600 原始文件，目录 0700 并排除出 Time Machine；不打印、不进 Git、不作为参数传递。
- 启动顺序（Mac 服务栈 `tools/mac/stack/mac_verify_stack.py start`）：Django 23 个服务就绪（AI reader/writer 已带 `django_env()` 的白名单与密钥路径）→ 虚拟机未运行则启动 → 预检 → pandas 启动、签名探针与合成自检 → Pi Runner 启动与签名探针 → 网关反向隧道（需 Django 8112 已就绪，隧道检查即从虚拟机内访问其 `/health/ready`）→ `pi_worker --check` → Pi worker。本次若重启了 AI writer（发布了新后端代码），先按控制文件停止旧 Pi worker 再启动新的。AI 侧任一步失败只关闭 AI 执行，不阻塞核心服务。停止时先停 Pi worker；Runner 与 broker 不随 Django 重启，停止 Runner 前必须通过停止就绪检查。守护进程（`tools/mac/stack/mac_daemon_supervisor.py`）每 60 秒执行 `mac_verify_stack.py ai-ensure`，缺失即按上述顺序拉起。Mac 服务栈通过 `ai_runtime.django_env()`、`start_pi_worker()`、`stop_pi_worker()` 取得环境与生命周期，不另写一份配置；`mac_verify_stack.py manage <命令>` 以 AI writer 身份运行管理命令。
- Ubuntu 24.04 默认开启 `kernel.apparmor_restrict_unprivileged_userns`：user unit 中的 PrivateTmp 会创建用户命名空间，并落入 `unprivileged_userns` 配置，Docker socket 连接被拒，pandas broker 预检失败（WSL 内核无 AppArmor，故原先未出现）。只对 pandas unit 关闭 PrivateTmp，主机级限制保留；代价是 broker 与同虚拟机另一服务共用 `/tmp`。
- `AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST` 存于同目录的 `config/ai-settings.json`（`ai_runtime.py set-model-origins`），同时提供给 AI reader 与 writer。

- 原 Windows Runner 的会话无法迁移运行环境，按"退役只读"处理：会话保持 `frozen`（所有写入口和后台清理/预热照旧关闭），另记一条 `environment_retired` 事件；只有原账号、角色与范围仍覆盖原会话时，列表标题、详情、历史事件和文件下载才重新开放，界面标注"已退役·只读"，只提供"新建对话"。退役不调用 Runner、不排队清理、不改写"未知"操作、不删除任何行。普通冻结（权限变化、维护隔离）仍然隐藏。对已退役会话发消息、上传、工作区和"关闭环境"一律拒绝（`pi_environment_retired`）；业务动作只保留取消与核对。执行：先 `python manage.py pi_retire_host_sessions --created-before <切换时间>` 查看候选，再加 `--apply --request-id <标识> --confirm-count <候选数>`；候选集变化或存在排队/执行中的操作时整批拒绝。须在新 Pi worker 启动前执行。

可行性与实施证据见 [Mac AI 运行层](../../mac-ai-runtime-20261211/README.md)。

## 恢复、资源与保留

- Pi 正常收尾必须有真实 `agent_settled` 和文件收集完成回执；`agent_end` 不独立代表完成。`disposition=handled` 无 run 另按命令回执完成。
- 用户停止和总任务期限会撤销新网关调用并发送正确 abort。已发送模型请求的结果未知不自动重放，不通过更换请求标识绕过。
- Runner 重启保留会话和工作文件。中断中的原操作冻结，精确停止所属旧容器，仍可读取状态并受控处理；已确定终态的会话可以恢复。
- 容器无网络、无宿主磁盘绑定、无生产凭据和 Docker socket。专属 Docker named volume 保存本会话 HOME、历史与工作文件。CPU、内存、PID、tmpfs 和单文件限制有硬边界（现行新建容器规格为 2 核、2 GiB 禁 Swap、512 PID、512 MiB `/tmp` tmpfs、256 MiB 单文件 `fsize`，`Broker.inspect` 同时白名单兼容存量 1 核/1 GiB/128 PID 旧停机容器；默认工作区软配额 1 GiB/5000 文件、上限 2 GiB，默认空闲停机 `idleSeconds=3600` 并与 `pi_worker` 满 16 槽按需回收窗口同步）；总工作区大小/文件数量采用软扫描，可能有扫描窗口超调，超限暂停并冻结环境同时保留文件。
- 空闲停止保留持久工作区；取消不等于删除文件。权限收窄隔离旧环境、上下文及产物，不只清理 data 目录。当前不设置自动删除 TTL，持久字节保留随会话；物理删除须经受控维护，不能以自动清理抹掉未知操作与审计。测试环境清理只删除明确测试命名空间的容器及卷。
- 技能包仅在空闲安全点更新，重新发现后才使用；运行中的版本和资源摘要固定。资源错误、冲突和加载失败明确拒绝，不回退其他技能包。
- 技能选择控制本环境的活动技能和命令发现集；可信镜像中的其他预置只读技能源码仍可读取。勾选不是文件系统权限，也不能增加中央工具或数据授权。
- 库存试算脚本只输出建议；正式近 30 日、分仓、在途及补货口径优先消费原领域工具，不把任意窗口试算冒充正式库存指标。

## 二期工作区

二期复用原AI对话控制器，新增“对话 / 文件 / 终端”和会话、环境菜单。实际采用须同时具备0085结构、新Django/Worker、匹配的Runner源码和二期镜像；已合入main不能单独证明已上线。[实施与证据](../../pi-phase2-workspace-20261018/REPORT.md)。

- 运行中可按steer插话或follow_up排队；接收、排队与实际处理各有回执。停止会清除待执行队列，之后不新增模型、业务工具和导出页派发。
- `!命令`按Pi bash协议把结果留在后续上下文，`!!命令`排除输出；实时输出、退出码、截断和取消独立显示。停止bash与停止Agent是不同按钮。
- 文件面板只开放工作根。文本读取带SHA，保存/重命名/删除校验原版本；所有写者在提交期间由Runner冻结。大文件/二进制不打开空白编辑器。下载绑定先前收集的字节。
- 网页PTY支持中文、交互、resize、Ctrl+C、多终端、退出和重连。输出有界且缺口可见，输入有独立序号/回执；断线不重发。终端输出不会自动进入模型上下文，用户可引用选中输出。
- 树、fork/clone/switch/new、compact、导出和统计按Pi1.3真实RPC开放。切换/分叉只改历史，不回滚文件或依赖。会话标识由服务端登记，旧权限代际不能切回。该版本没有直接navigate RPC和TUI自定义组件，不伪造支持。
- confirm/select/input/editor与通知、状态、文本widget、标题和编辑器填充严格区别内部pi-gateway。普通确认不授予业务写入；填充不自动发送，扩展HTML/JS不执行。
- 公开研究为容器外GET搜索/文档读取，返回来源与时间，不带业务上下文或正式账号Cookie。数据容器保持无网络，不开放任意代理；DNS/重定向的公网地址固定与SSRF防护均在容器外执行。动态脚本浏览器、登录、提交与发送未开放。
- pip/npm/uv依赖按精确完整清单由外部broker校验后离线安装，结果/来源/锁跨轮保留；不支持的native构建、sdist或标记明确拒绝。外部下载有持久活动租约，GET不续租。
- 停止任务、关闭终端、暂停、重置与升级不同。暂停保留持久文件但结束进程；重置保留原卷隔离；升级只接受服务端登记计划，原卷/原容器保留，兼容不符拒绝或另行重建，不复制旧site-packages冒充兼容。

## 原生交互与协作增量

本增量沿用Pi1.3.0 RPC与独立隔离环境，新增模型提问、计划模式、独立子代理协作及内置Skills语义。生效需153结构、新Worker/Django、对应Runner和新镜像全部采用；源码或页面出现入口不单独代表已上线。[实施契约](../../pi-native-capabilities-20261020/PLAN.md)、[结构交付](../../pi-native-capabilities-20261020/SCHEMA.md)及[用户自测](../../pi-native-capabilities-20261020/SELF_TEST_PROMPTS.md)分别记录。

- 新对话默认执行模式；明确要求先做方案或手动选择时进入计划模式。计划模式只允许权限内读取、固定分析及保存计划，禁止任意命令、交互终端输入、依赖安装、一般文件修改与业务副作用。切换先收紧整树准入，再等待在途执行排空。
- 模型可请求结构化问卷；网页一次提交或取消，刷新恢复原问题。问卷答案仅提供任务信息，不替代模式切换或业务确认。开始执行绑定实际计划、范围和协作树版本，旧按钮不能执行修改后的计划。
- 子代理使用独立会话、容器与凭据能力；只接收明确交接的材料。消息、续聊、等待、取消与关闭分别记录。业务委派沿用原动作身份和单一执行者，根任务停止约束全部后代，未知效果不重放。
- 本轮完成与整树完成分别显示；等待回答、结果未知及尚未收集或交接的结果不得冒充全部成功。关闭已终结节点仅释放执行资源，不抹掉历史与已收集文件。
- 插话与排队续问可明确目标代理。会话树展示有效分叉起点；历史分叉不回滚文件或业务效果，也不复制业务授权和子代理树。
- 思考档按模型、供应商配置与Pi真实支持交集显示，包含实际支持时的max；请求、待生效及实际值分开，不静默降档或公开私有推理。
- 新内置Skills包1.3.0沿Pi原生发现、渐进读取、显式命令、相对资源与诊断语义，区分发现、选择、读取和调用。仅加载审核内置根，不加载workspace或宿主技能，不开放用户导入。allowed-tools不增加业务权限。

## 已有Runner升级

首次`PreparePi`只用于尚无配置的环境。二期原生发布准备通过`PreparePiUpgrade`登记独立计划，绑定已PrepareApp的精确包、原配置/密钥/原单元、新源码/镜像与协议；只准备代码和证明，不停止旧服务。`PiUpgradeCheck`只读复验。发布授权后在原生维护与AI停止后，`UpgradePi`复制最新账本/下载并切换精确user unit，签名确认后CAS更新Windows配置。丢回执保留原intent，仅`ReconcilePiUpgrade`验证同意图已完成事实后协调配置/结果，不重跑Linux升级。

旧会话继续绑定原镜像和原卷；网页显示“需要镜像升级”时，须提供与该环境实际依赖/历史匹配的独立登记镜像计划，或明确新建环境。不能把Runner源码更新当作所有旧容器已变成二期镜像。Skills沿用原选择、版本与权限规则，不自动加载宿主或用户安装的扩展。

## 三期业务执行

在Agent输入区选择“本轮业务动作”，并在正文明确目标与参数；选择只对本轮服务端意图有效。首批入口要求未限定单店的Pi环境及所属writer允许的数据权限；当前计划和库存writer仅支持未受限操作账号。普通Chat、钉钉问数与Pi只读入口不因此增加写权限。

工作计划需明确目标、事项、负责人、店铺及日期，参数完整后直接持久排队。补货草稿使用正式库存、两类在途、近30日销量及领域建议，保存为可编辑备货草稿，不自动确认采购、调拨或通知供应商。成功卡提供精确对象链接和领域回执。

补缺与投递先生成具体预览，再通过专用业务卡确认。确认绑定对象版本、店铺、日期、数量、正文、收件人、渠道及附件摘要，期限不超过原意图24小时。Pi普通confirm/select/input/editor不替代业务授权。每次领取、领域副作用和n8n节点复核当前真实账号、scope、代际、取消及有效期。

n8n首批仅登记六店tmall-seven-day-gap-v1：截至上海昨天的七个完整日、商品与推广整链，含原到期货品节点。候选另获生产授权采用并激活，活动版本与可信候选图精确匹配才启动。无缺口不创建动作或execution。受理、工作流、下载、导入批次及目标覆盖分别显示，原生execution和完成证据齐全才成功。

报告先生成并收集为当前环境获准的PDF/XLSX（≤2MiB），下一轮可选择当前目录文件和获准对象准备投递。预览正文、附件摘要、机器人和接收人后确认；正文与附件分别保存真实提供商受理回执。未知或部分成功不重发、不改投，不编造送达和已读。

业务卡展示待确认、排队、执行中、成功、失败、取消请求、已取消和结果未知。刷新只读，未知保留原actionId及幂等键，协调原回执，不换ID重放。取消阻止后续派发，不表示在途效果回滚。每轮至多四个意图、每类一个动作，副作用沿原worker及资源规则串行；未增加多Pi副作用DAG。

采用需要结构152、新Worker/Django、匹配Runner、1.2.0技能及对应镜像；源码和制品不代表已上线。原技能版本和旧环境保留，已有Runner走升级准备与采用，不能用首次PreparePi代替。实现、限制、证据与用户自测提示词见 [三期报告](../../piagent-phase3-20261019/REPORT.md)。
