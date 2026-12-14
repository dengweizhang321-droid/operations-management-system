# Mac 运行栈脚本迁入仓库

日期：2026-12-12
分支：`codex/mac-stack-scripts`（合并提交 `ec8a1c5`）
2026-12-12 00:54–00:58 已在本机切换上线。03:30 定时发布随后停用，旧脚本已于 2026-12-14 归档。详见[上线后反审与旧入口归档](../mac-postflight-20261214/README.md)。

以下为当时的切换与回退记录。现行操作遵循[验证与发布](../规范/验证与发布.md)，不再调用旧脚本或按历史步骤加载定时发布。

## 背景

Mac 运行栈的 7 个脚本原放在 `本机文件/运营系统迁移/`，该目录被 `.git/info/exclude` 排除：写死了绝对路径，改动没有版本和审查。2026-12-12 AI 执行器配置在 `mac_verify_stack.py` 中被置空而长期无人发现，原因之一就是这些脚本不在仓库里。

## 改动

- 新增 `tools/mac/stack/`：`mac_verify_stack.py`、`mac_daemon_supervisor.py`、`mac_publish.py`、`mac_dingtalk_service.py`、`mac_postgres_backup.py`、`mac_onboard_stores.py`、`mac_autoimport_helper.sh`，内容取自 2026-12-12 00:29 的现行版本（含 AI 运行层接入）。
- 新增 `tools/mac/stack/stack_layout.py`：运行副本 = 脚本所在检出，其余路径按主机目录结构推导，可选 `mac-stack.json` 覆盖四个根路径。各脚本只把模块顶部的路径常量改为取自它，函数体不变。
- 入口增加运行副本检查（缺 `.runtime/mac-pg-runtime/venv` 即拒绝），发布增加来源检查；`psycopg` 改为用到时导入，使脚本可离线加载测试；删除守护脚本中未使用的 `ctypes`、`struct` 导入；`mac_publish.py` 把计划任务 plist 文本提为 `schedule_plist_content()` 便于测试，生成结果不变。
- 修正 `mac_publish.py` 的 `is_protected()`：原实现用 `lstrip("./")`，会把 `.dev.vars`、`.runtime/`、`.wrangler/`、`.env`、`.next/` 的前导点一并去掉，这些保护实际从未生效。核对外层仓库全部 8945 个跟踪文件及未忽略的未跟踪文件，没有任何文件落在这些路径下，因此修正前后同步集合完全相同；修正只让文档承诺的保护真正生效。
- 新增 `tools/mac/stack/test_stack.py`（49 项离线测试）和运维手册 [Mac 运行栈脚本](../运维/部署与启动/mac-stack-scripts.md)；`docs/技术专题/AI助手/pi-agent-runtime.md` 中的脚本路径同步更新。

密钥、口令文件、`.dev.vars`、钉钉凭据与 PostgreSQL 数据目录均未进入仓库。

## 检查结果

| 检查 | 结果 |
| --- | --- |
| `tools/mac/stack` 离线测试 | 49/49 通过（venv Python 3.12.14 与系统 Python 3.9.6） |
| `tools/mac/test_ai_runtime.py` | 通过（未改动，确认共用模块未受影响） |
| `bash -n mac_autoimport_helper.sh` | 通过 |
| 与现行脚本的等价性（一次性核对，并排导入新旧模块，不读密钥、不连数据库） | 6 个脚本全部路径常量相同（仅 HTTP opener 对象不同；被调脚本路径按预期改到 `系统源码/tools/mac/stack/`）；23 个服务 × 2 种 application_name 共 46 种 `build_service_env` 结果完全相同；钉钉 `ai_writer`、`workflow_writer` 环境相同；`classify_scope` 相同；`is_protected` 对全部跟踪文件结果相同；以旧脚本路径生成的 03:30 plist 与现行 LaunchAgent 文件逐字节相同 |

未启动、停止或重启任何服务，未改动 launchd、`~/Applications` 或运行副本。

## 切换步骤

以下全部属于上线动作，需用户明确授权后按顺序执行（本次已于 2026-12-12 获授权并执行，记录见下一节）。变量约定：

```bash
HOST="$HOME/Documents/Codex/2026-12-10/b/outputs/运营管理系统/本机文件/运营系统迁移"
APP="$HOST/系统源码"
PY="$APP/.runtime/mac-pg-runtime/venv/bin/python"
BK="$HOST/backup/2026-12-12-mac-stack-cutover"
```

### 1. 把脚本发布进运行副本

前提：本分支已合并到 `origin/main`。外层仓库本地 `main` 当前故意停在 `2097aff`，快进后其中的 `b93849e`（虚拟机初始化修正与文档）会随本次一起发布；两者都只有 `tools/` 与文档变化，不重启 Django 和前端，只会在 5791 空闲时重启它。

1. 确认外层仓库干净、5791 空闲：`git -C "$HOST/../.." status --porcelain` 为空；`curl -s http://127.0.0.1:5791/health` 中 `busy` 不为 true。
2. 快进本地 `main`：`git -C "$HOST/../.." merge --ff-only origin/main`。
3. 用现行（旧）发布脚本手动发布：`"$PY" "$HOST/mac_publish.py" publish`。
4. 确认 `ls "$APP/tools/mac/stack"` 出现 9 个文件：7 个脚本、`stack_layout.py`、`test_stack.py`。

### 2. 在原位只读核验新脚本

```bash
"$PY" -B -m unittest discover -s "$APP/tools/mac/stack" -p 'test_*.py'
```

```bash
"$PY" "$APP/tools/mac/stack/mac_verify_stack.py" status
```

```bash
"$PY" "$APP/tools/mac/stack/mac_publish.py" status
```

第二条的输出应与 `"$PY" "$HOST/mac_verify_stack.py" status` 一致（PostgreSQL running、23/23、Worker ready、AI runtime 状态）。

### 3. 切换 03:30 定时发布

避开 03:25–03:35。先备份：`mkdir -p "$BK" && cp -p ~/Library/LaunchAgents/com.teruisi.*.plist "$BK/"`。然后：

```bash
"$PY" "$APP/tools/mac/stack/mac_publish.py" schedule enable
```

该命令按默认 03:30 重写 `com.teruisi.mac-auto-publish.plist` 并重新加载，只有脚本路径一项变化。核对：`plutil -p ~/Library/LaunchAgents/com.teruisi.mac-auto-publish.plist | grep tools/mac/stack`。

### 4. 切换常驻守护

1. 确认守护进程组里只有它自己（否则其中的进程会随守护退出）：`P=$(launchctl print gui/$(id -u)/com.teruisi.operations-system | awk '/pid =/{print $3; exit}'); ps -axo pid,pgid,command | awk -v p="$P" '$2==p'` 只应列出一行。2026-12-12 00:50 核查时如此，5791、Pi worker、隧道、Django、Worker 都在各自会话中。
2. 改路径并校验：`/usr/libexec/PlistBuddy -c "Set :ProgramArguments:1 $APP/tools/mac/stack/mac_daemon_supervisor.py" ~/Library/LaunchAgents/com.teruisi.operations-system.plist && plutil -lint ~/Library/LaunchAgents/com.teruisi.operations-system.plist`。
3. 重新加载：`launchctl bootout gui/$(id -u)/com.teruisi.operations-system`，再 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.teruisi.operations-system.plist`。
4. 核对：`launchctl print gui/$(id -u)/com.teruisi.operations-system | grep -E 'state|tools/mac/stack'`；`tail -n 3 "$APP/.runtime/mac-pg-runtime/logs/daemon-supervisor.log"` 应出现带 `appRoot` 字段的 `supervisor_started`。

### 5. 切换桌面入口

先把三个文件复制到 `$BK`，再修改：

- `~/Applications/发布到Mac运行版.command`：`PUB` 改为 `$APP/tools/mac/stack/mac_publish.py`。
- `~/Applications/录入剩余店铺密码并开启定时导入.command`：`ONBOARD` 改为 `$APP/tools/mac/stack/mac_onboard_stores.py`。
- `~/Applications/运营管理系统（本地版）.app/Contents/Resources/start.py`：`helper = REPO / "tools/mac/stack/mac_autoimport_helper.sh"`，`controller = REPO / "tools/mac/stack/mac_verify_stack.py"`。改动会破坏应用包的签名封印，改后执行 `codesign --force --sign - ~/Applications/运营管理系统（本地版）.app` 重新做临时签名。

### 6. 退役旧脚本

一次 03:30 定时发布和至少一天守护运行正常后，把 `$HOST` 下 7 个旧 `mac_*` 脚本移到 `$BK/old-scripts/`（不删除）。在此之前旧脚本保持原位，便于回退。

### 回退

把 `$BK` 中的两个 plist 复制回 `~/Library/LaunchAgents/` 并分别 bootout/bootstrap，把 `.command` 与 `start.py` 复制回原位（`start.py` 回退后同样重新临时签名）。旧脚本在第 6 步之前一直可用。

## 切换记录（2026-12-12）

| 步骤 | 结果 |
| --- | --- |
| 预检 | 外层仓库干净；5791 `busy=false`；无暂停锁；上次发布 `2097aff`。外层本地 `main` 已由其他会话前进到 `f3dbf3a`，其中 `.codex/config.toml`、文档、`tests/rendered-html.test.mjs`、`tools/mac/lima/provision-root.sh` 随本次一并发布（原本也会在 03:30 发布） |
| 备份 | 两个 LaunchAgent plist（另含 `com.teruisi.codex-mcp-env.plist`）、两个 `.command`、`start.py` 复制到 `本机文件/运营系统迁移/backup/2026-12-12-mac-stack-cutover/` |
| 1. 发布 | 本地 `main` 快进到 `ec8a1c5`；旧 `mac_publish.py publish` 同步 15 个文件，范围仅 `helperTools`，只重启 5791；发布后核验 PostgreSQL、23/23、Worker 就绪，回执 `ec8a1c5` |
| 2. 原位核验 | 运行副本内 49 项测试通过；新旧 `mac_verify_stack.py status` 输出逐字相同（含 AI 运行层状态）；`mac_publish.py status` 无待发布文件 |
| 3. 03:30 定时发布 | `schedule enable` 重写并重新加载，与备份相比仅脚本路径一行变化；launchd 显示 03:30 |
| 4. 常驻守护 | 切换前进程组只有守护自身；改路径、bootout/bootstrap 后新 PID 运行，日志出现带 `appRoot` 的 `supervisor_started`、`ai_runtime_ready`、`local_scheduled_ok`，未退出 |
| 5. 桌面入口 | 两个 `.command` 与 `start.py` 改为新路径；`start.py` 实跑返回 `http://127.0.0.1:3000/`，退出码 0（服务已就绪时只做核对） |

应用包签名在本次修改前已是“sealed resource is missing or invalid”（临时签名），应用照常可用；重新临时签名因包内 Finder 扩展属性被拒。清除扩展属性会改动包的来源标记，属于安全相关操作，未执行，签名状态与切换前相同。

切换后，`本机文件/运营系统迁移/` 下的旧脚本已无调用方，但保留原位以便回退，按第 6 步择期移入备份目录。

## 后续事项（未在本次处理）

1. `tools/mac/` 的改动按 `tools/` 归为 `helperTools`，会在 5791 空闲时无谓重启它；可新增独立范围：只改栈脚本时不重启 5791，改守护脚本时重启守护。
2. 发布不会重启常驻守护，守护脚本更新需手动 `launchctl kickstart -k`（见运维手册）。
3. 桌面应用的 `start.py` 仍在 Git 之外，可改为从仓库生成。
4. `mac_verify_stack.py` 与 `mac_dingtalk_service.py` 各有一份 `parse_dev_vars` 和 Django 环境构建，可合并。
