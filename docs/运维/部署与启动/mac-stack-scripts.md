# Mac 运行栈脚本（启停、守护、发布）

路径约定：反引号中的代码与工具路径均相对仓库根目录；Markdown 链接相对本文件。

Mac 是唯一运行环境。服务栈的启停、常驻守护、本机发布、钉钉常驻进程、数据库备份和店铺凭据录入脚本统一放在 `tools/mac/stack/`，受 Git 管理并随发布进入运行副本。AI 隔离层（Lima 虚拟机、pandas、Pi Runner）仍由 `tools/mac/ai_runtime.py` 负责，见 [Pi Agent 运行时](../../技术专题/AI助手/pi-agent-runtime.md)。

## 脚本与职责

| 脚本 | 职责 | 调用方 |
| --- | --- | --- |
| `mac_verify_stack.py` | `start`/`stop [--with-postgres]`/`status`：PostgreSQL 17、23 个 Django 服务、3000 前端；`ai-ensure`：AI 运行层；`manage <命令>`：以 AI writer 身份运行管理命令 | 守护、发布、桌面应用 |
| `mac_daemon_supervisor.py` | 常驻守护：15 秒巡检核心栈与 5791 辅助服务，60 秒触发本地定时维护和 `ai-ensure`，钉钉常驻进程守护与周报窗口 | LaunchAgent `com.teruisi.operations-system` |
| `mac_publish.py` | `status`、`publish`、`schedule status|enable|disable` | `~/Applications/发布到Mac运行版.command`；LaunchAgent `com.teruisi.mac-auto-publish`（每天 03:30）已于 2026-12-12 停用 |
| `mac_dingtalk_service.py` | 钉钉定时任务执行器、问数接收器、上新周报 | 守护、发布 |
| `mac_postgres_backup.py` | 业务库一致性备份、复验与三份轮换 | 夜间备份、后台“立即备份”、手动 |
| `mac_nightly_backup.py` | 每晚补齐数据库备份、附件快照和外置盘副本；`schedule`、`mirror`、`status`，规则见 [Mac 夜间备份](../备份与存储/backup-retention.md#mac-夜间备份) | LaunchAgent `com.teruisi.mac-nightly-backup`（须授权启用） |
| `mac_onboard_stores.py` | 店铺凭据弹窗录入并同步开启自动导入规则 | `~/Applications/录入剩余店铺密码并开启定时导入.command` |
| `mac_autoimport_helper.sh` | 5791 自动导入辅助服务启停 | 守护、发布、桌面应用 |
| `stack_layout.py` | 统一的路径推导，其他脚本只从这里取路径 | 全部 |
| `stack_process.py` | 识别并停止本运行副本的 3000 网页进程；核对 23 个 Django 服务进程的身份；服务启动锁的有界等待 | 启停、发布 |

## 路径推导与配置

脚本从运行副本内执行（例如 `本机文件/运营系统迁移/系统源码/tools/mac/stack/`），运行副本就是脚本所在的检出，与 `tools/mac/lima_control.py` 的规则相同。其余位置按主机目录结构推导：

| 位置 | 默认值 |
| --- | --- |
| 运行副本 `appRoot` | `tools/mac/stack` 上三级 |
| 主机目录 | 运行副本的上一级（`运营系统迁移/`） |
| PostgreSQL `pgRoot` | 主机目录下的 `PostgreSQL/`（Postgres.app、pgdata、口令与凭据文件） |
| 发布来源 `sourceRepo` | 主机目录上两级（外层开发仓库） |
| 支持目录 `supportDir` | `~/Library/Application Support/TeruisiMac`（node/dws、pg 套接字、备份状态、截图配置） |

当前布局无需任何配置。需要覆盖时，在 `~/Library/Application Support/TeruisiMac/mac-stack.json`（或环境变量 `TERUISI_MAC_STACK_CONFIG` 指向的文件）写一个 JSON 对象，只允许上表四个键，值须为绝对路径；未知键或相对路径直接报错。`mac_autoimport_helper.sh` 由 Python 调用方通过 `TERUISI_MAC_APP_ROOT`、`TERUISI_MAC_SUPPORT_DIR` 接收同一结果。`mac_onboard_stores.py` 的 workflow-vault 位置与 `lib/jackyun/mac-vault.ts` 一致，可用 `TERUISI_WORKFLOW_VAULT_BIN` 覆盖。

`.dev.vars`、`*.secret*`、钉钉凭据、PostgreSQL 数据目录和 `.runtime/` 都不进入 Git，脚本只在原位置读取。

各脚本入口先检查运行副本存在 `.runtime/mac-pg-runtime/venv`，开发检出或 worktree 中误执行会直接拒绝，不会按开发检出的路径启停服务；发布还拒绝发布来源与运行副本是同一目录或不是 Git 检出。

## 发布语义

- 只同步发布来源中 `git ls-files -z` 列出的文件（`--include-dirty` 才包含未跟踪文件），中文路径同样同步；`.dev.vars`、`.env*`、`.runtime/`、`.wrangler/`、`node_modules/`、`本机文件/` 等受保护路径从不覆盖；`backend/workflow/autoimport_rules.json` 保留运行副本中每条规则的 `enabled`。
- 定时发布（`publish --scheduled`）已于 2026-12-12 停用（`schedule disable`）；重新启用须用户授权。启用时它不拉取远端，只发布外层仓库本地 `main` 的当前 HEAD，有任何未提交改动（含未跟踪文件）时整次推迟。停用后发布只由人工执行，但本地 `main` 仍是发布来源，前移须有对应上线授权。
- 发布期间写入暂停锁 `.runtime/mac-pg-runtime/supervisor.pause`，守护进程看到后不抢占重启；锁在发布结束或失败时删除，超过 15 分钟视为陈旧并由守护清除。同一时间只允许一个发布（`mac-publish.lock`）。
- 同一时间只允许一处执行 `mac_verify_stack.py start`：守护、桌面应用和发布共用服务启动锁 `.runtime/mac-pg-runtime/desktop-launch.lock`。发布先写暂停文件，再等这把锁（最多 450 秒，覆盖守护和桌面应用一次启动的 420 秒上限），取得后一直持有到写完回执；等不到则不同步任何文件，按“暂缓”退出（手动为 2）。守护拿到锁后会再看一次暂停文件，发布在等就让出，并记 `core_stack_recovery_yielded`。发布期间打开桌面应用，会等发布结束再继续。锁由这三个调用方持有，`start` 自身不取锁，手工执行不在互斥范围内。
- 3000 网页进程以实际监听者为准，不以 `services.pids.json` 为准：监听进程的命令行是本运行副本的 Vite 及固定启动参数，才算自己的。记录的进程号失效而端口仍由自己的网页进程占用时，停掉实际监听者；身份不明的进程一律不结束，发布在同步文件之前就报错退出。停止后最多等 20 秒，端口未释放即报错，不强杀。Django 停止后同样等各端口释放（最多 20 秒）再启动。
- 端口是否空闲、谁在监听，一律按 `lsof` 查到的监听者判断（只看 127.0.0.1 和通配地址，别的程序占用同号的 `::1` 不算）；连接失败不算空闲，`lsof` 查不出（含超时，单次最多 10 秒）不算空闲也不算已释放。停服务后等端口释放时一次查完全部端口。网页进程、23 个 Django 服务、5791、DWS 桥和 AI 浏览器服务的启停都按此判断。
- `start` 只在新网页进程确实监听 3000 后才写入它的进程号；子进程因 `--strictPort` 抢不到端口退出时直接报错，不会因为别的进程答复了健康检查而算就绪。发现未记录的自己的网页进程时，停掉并重新启动，因为它可能还在运行旧代码。
- Django 服务同样以端口的实际监听者为准。`start` 查不出监听者就报错、不启动进程。端口上唯一的监听者通过 `django_owned()` 全部核对（本运行副本的工作目录、角色、端口、命令行）时沿用它，登记的进程号不对就改正；通过核对但未就绪的照旧报错；任何一项对不上的不停、不认领。新进程须仍在运行且是该端口唯一监听者才写入 `services.pids.json`，中途失败时已起来的服务保留登记；45 秒时仍在运行但还没成为监听者的新进程（启动慢，或 `lsof` 一直失败）不结束，只报错、不登记，它监听后由下一次 `start` 认领；只有确认端口已被别的进程占用时才结束它。仍在加载的服务在下一轮可能被多起一份，抢不到端口的那份会退出或被结束。
- 停 Django 前（发布和 `restart-full`）先核对全部服务，再逐个发停止信号；有一个认不清就一个 Django 也不停。`restart-full` 在停网页之前做与发布相同的登记核对。
- DWS 桥只在健康接口返回的进程号就是新进程时才登记；5792 仍被占用时只提示、不另起，此时旧桥可能仍在运行旧代码，需按提示核对。
- 范围含前端或后端的发布，在同步任何文件、停任何服务之前核对全部 23 个 Django 服务：能核实的改正登记并记入 `mac-publish.log`，有不能确认的直接退出。`mac_control.py` 的重启不做这项预先核对。
- 前端变化重启 Worker，后端变化重启 23 个 Django 服务、Pi worker 和已启用的钉钉进程。`tools/`、`lib/`、`config/` 或 npm 依赖变化会使 5791 重新加载。发布器先暂停新领取，核对 5791 进程、暂停编号和任务状态，再等待后台工作及在途请求退出。忙碌或身份不明则在同步前让路。同步后若无法确认 5791 已加载并就绪，停止写成功回执，保留现场。
- 发布器在同步第一个文件前写 `.runtime/mac-pg-runtime/mac-publish.unfinished.json`（本次范围），写完回执后删除。它还在就说明上次发布没走完：下一次发布即使没有文件差异，也会并上那次的范围重启，不会只补回执。`status` 的 `unfinishedPublish` 字段显示这一记录。崩溃遗留暂停标记需人工核对，禁止直接删除绕过。
- 服务使用生产配置和本地 PostgreSQL 55432。应用维护命令 `mac_control.py` 不写发布回执，`stop` 仍受守护进程影响。备份复用 `mac_postgres_backup.py` 的备份锁、三份轮换与至多两份保护策略，新清单只记录最近成功发布回执，回执缺失时版本未知。导入校验不恢复数据库。
- 新品周报由 workflow 服务与周报执行器共用 `supportDir/weekly-groups.json` 中明确批准的群名数组。未配置时只允许测试群聊，配置损坏时暂停投递。变更正式群需要另行授权并同步刷新服务配置。历史目标未获准时只允许原样停用或改到允许群，禁止重放投递状态不明的周报。
- `mac_onboard_stores.py onboard` 仅同步本次录入成功且就绪账号的规则，`sync` 须指定 `--key`。仅更新凭据使用项目 README 中的 setup 命令。天猫入仓始终排除在自动启用范围外。

## 脚本更新何时生效

`mac_verify_stack.py`、`stack_process.py`、`mac_dingtalk_service.py` 等每次调用都重新加载，发布后的下一次调用即用新代码；守护进程只导入 `stack_layout.py`，启停另起子进程执行，改前两个文件不需要重启守护。执行中的发布器在同步前已载入内存，改动 `mac_publish.py` 或它导入的模块要到下一次发布才生效（本次发布里另起的 `mac_verify_stack.py` 子进程已是新代码）。常驻的 `mac_daemon_supervisor.py` 只在进程重启后生效；发布改动了它时，需在 5791 空闲时执行 `launchctl kickstart -k gui/$(id -u)/com.teruisi.operations-system`（属于服务操作，需上线授权）。守护进程启动的子服务都在独立会话中，重启守护不影响它们；但若 5791 辅助服务是由守护进程拉起的，会随守护的进程组一起退出，并在 15 秒内由新守护重新拉起。

## 检查

```bash
python3 -B -m unittest discover -s tools/mac/stack -p 'test_*.py'
```

测试完全离线：在临时目录构造主机目录结构，不连接 PostgreSQL、不启动服务、不调用 launchd；网页进程和 Django 用例只在临时空闲端口上启动替身进程，不碰 3000 和各服务端口。覆盖路径推导与配置校验、23 个服务的端口与环境变量、守护与发布共用的暂停锁和服务启动锁、网页进程的识别与停止、启动后的进程号记录、Django 进程号登记的改正与拒绝认领、发布前的服务核对、定时发布只发本地 HEAD 及脏工作区推迟、发布锁、计划任务 plist 内容和 5791 脚本的路径推导。夜间备份用临时目录中的合成附件库和替身外置盘，覆盖班次判断、附件一致性、轮换与删除边界、外置盘识别和提醒次数，不连接 PostgreSQL，不弹通知。

## 来源

从 Git 之外迁入的过程、与旧脚本的等价性核对和一次性切换步骤见 [Mac 运行栈脚本迁入仓库](../../mac-stack-in-repo-20261212/README.md)。
