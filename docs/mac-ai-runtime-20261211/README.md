# Mac AI 运行层（Codex / Pi Agent / pandas 沙箱）

日期：2026-12-11
分支：`codex/mac-ai-runtime`（合并提交 `2097aff`）；补充修正 `codex/mac-ai-runtime-provision-fix`
状态：2026-12-12 已在本机上线，启动门禁全部通过；功能由用户上线后检测

## 背景与根因

Windows 停用后，Mac 上的 AI 助手无法使用 Codex：`/api/ai/pi/skills`、`/api/ai/consumer` 持续 503。根因有四项，须一起处理：

1. Mac 上没有 Linux 隔离层：Pi Runner（8123）和 pandas broker（8121）没有任何程序监听；规范要求它们只能运行在 Linux + rootless Docker 上，原由 WSL 发行版 `TERUISI-Pandas` 提供。
2. Mac 服务栈启动 AI writer 时，把 Pi/pandas 相关变量全部置空，也没有启动 Pi worker。
3. `AI_MODEL_ENDPOINT_ORIGIN_ALLOWLIST` 在 Windows 上由 DPAPI 凭据注入，Mac 上缺失。Codex 只接受 Responses 协议模型，而唯一的该类模型走第三方中转（用户确认继续允许），会被白名单拒绝。
4. 镜像依赖锁只有 x86_64，本机为 Apple M4（arm64）。

## 方案与反审结论

- 采用 Lima 虚拟机，broker 和 rootless Docker 放在虚拟机内，与 WSL 同构。反审否决了"broker 放在 Mac、只把 Docker 放进虚拟机"的初稿：那样 Django 与 broker 同属一个 macOS 用户，违反"只有 broker 账号持有 Docker socket"。
- 不用 Docker Desktop / OrbStack：守护进程不是 rootless，broker 预检会拒绝。
- 不用 Rosetta 跑 x86 镜像，改为原生 arm64。
- Lima 默认挂载家目录、自动转发所有端口，模板中都已关闭。
- 网关反向隧道必须使用独立 ssh 连接：实测发现复用 Lima 的 ControlMaster 时，转发会挂在常驻主连接上，隧道进程退出后转发仍然存在，无法停止。

## 可行性验证（P0，测试虚拟机 `teruisi-ai-p0`，已停止）

| 项目 | 结果 |
|---|---|
| Lima | 2.3.1，官方 SHA256SUMS 校验通过 |
| 虚拟机 | vz、aarch64、Ubuntu 24.04.5、内核 6.8；无主机目录挂载；cgroup v2 |
| rootless Docker | 29.10.2，账号 `teruisi-pandas` UID 1000；系统级 docker/containerd 已 mask |
| broker 预检九项 | OSType、rootless、seccomp、CgroupVersion=2、CgroupDriver=systemd、MemoryLimit、SwapLimit、PidsLimit、CpuCfsQuota 全部通过 |
| Runner 容器参数 | uid 65532、CapEff 0、NoNewPrivs 1、seccomp 2、memory.max 1 GiB、swap 0、pids 128、cpu 1、只读根、仅 lo 网卡；清理后零残留 |
| arm64 依赖 | Node 24.8.0、Codex 0.172.0 在 npm 官方源和 npmmirror 的 integrity 一致；uv 0.13.1 aarch64 wheel 存在；基础镜像 digest 为含 linux/arm64 的多架构索引 |
| Codex arm64 | `codex-cli 0.172.0`；codex、codex-code-mode-host 为静态链接；rg 15.2.0 在 glibc 上可直接运行 |
| 端口转发 / 反向隧道 | 12 MiB 双向传输 SHA-256 一致；未放行端口不出现在 Mac 上 |
| 时钟 | 偏差约 0.4 s（窗口 60 s）；timesyncd 已同步，Lima 主机代理也做时间同步 |

开发阶段用 `tools/mac/ai_runtime.py` 对同一测试虚拟机复测：预检通过；`limactl shell` 传递多行脚本、引号、中文和 `$(...)` 均原样到达，无 shell 注入；provision 可重复执行，Docker 四个包均已锁定版本；反向隧道启动、幂等重入、停止后虚拟机内 8112 消失，停止后检查按失败关闭处理。

## 代码改动

- `containers/pi-agent/runtime-lock.json`、`build_image.py`：新增 `platforms."linux/arm64"` 以及 `--platform`、`--transport lima`；WSL/amd64 调用不变；`backend/pi_runner/image-inputs.sha256` 同步更新。
- `tools/mac/lima/`：虚拟机模板和两个初始化脚本。
- `tools/mac/lima_control.py`、`tools/mac/ai_runtime.py`：Mac 侧控制，带离线单元测试 `tools/mac/test_ai_runtime.py`。
- 退役只读：`backend/ai_assistant/pi_retirement.py`、管理命令 `pi_retire_host_sessions`；`pi_service` 的列表、详情、事件、下载四条读取路径，`pi_views` 的统一写入拦截，`prompt()` 与工作区控制的直接拦截；前端 `app/ai-pi-agent-view.tsx`、`app/ai-conversation-shell.tsx` 的只读展示。实现中发现：对普通冻结会话发消息，会把它"复活"为新环境代际，而不是报错，所以退役会话必须显式拦截。

## 检查结果

- 镜像构建脚本测试 24 项、Mac 工具测试 21 项通过。
- Pi 后端全部测试模块：main 共 1200 项，分支共 1260 项（新增退役模块）；两边失败项完全相同，均为 9 项既有问题，无新增。
- 前端：新增 2 项测试通过；`ai-pi-frontend` 的第 9 项在改动前就失败（既有）。TypeScript 诊断改动前后都是 173 条，无新增；ESLint 改动前后都是 2 条既有错误。

## 用户决定（2026-12-11）

1. 中转地址 `https://chingsub2api.ccwu.cc` 允许继续使用。
2. 本次只更新 AI 相关文档；"发布入口改为 Mac 版"另立任务。
3. 76 个旧 Windows 会话不迁移运行环境，选择"退役只读"（方案 B）：界面上仍可查看历史对话和下载文件，不能继续执行。会话盘点：全部属于同一管理员账号，范围不限；约 30 次真实业务分析（京东志高商用设备旗舰店、直饮机、吉客云），约 9 个有业务价值的文件，其余为功能测试和能力询问。

## 上线记录（2026-12-12）

| 项目 | 结果 |
|---|---|
| 代码 | `2097aff` 经 `mac_publish.py` 发布到运行副本；23 个 Django 服务与前端 Worker 就绪；无迁移 |
| 虚拟机 | `teruisi-ai`（vz、aarch64、4 核、12 GiB），无主机挂载；预检九项通过 |
| Pi 镜像 | `sha256:dd973323af8bf8d0b6cb89fe013561a355eb586993aa12241cbcb2567e55e7b0`，linux/arm64，源提交 `2097aff`，输入摘要 `d1b5f6df…` |
| pandas 镜像 | `sha256:f6bad69f3b471404785b6997aaad887a38d62a061d2a1a6cd6a6b6baac47009b`，linux/arm64，基础镜像与 Pi 相同（Python 3.12.14 slim 多架构索引） |
| Runner 源摘要 | Pi `053b5eee…`；pandas `2c8147c5…`（运行副本与合并提交一致） |
| 启动门禁 | pandas 签名探针与合成自检（清理已核验）；Pi Runner 签名探针（镜像、源摘要、命名空间一致，0 活动、0 未知）；网关隧道；`pi_worker --check`；Django 侧签名通道与 3 个技能加载 |
| 模型白名单 | `https://chingsub2api.ccwu.cc`；"GPT（Responses 测试）"可供 Codex 使用 |
| 旧会话 | 76 个按 `mac-cutover-20261212` 退役只读；操作状态未改写，未新增清理派发 |
| 守护 | 每 60 秒 `ai-ensure` |

上线中现场处理的问题（均已补入本分支）：

1. 首次 `prepare-pi` 因虚拟机内缺少 `~/.cache` 在第一步失败；已核实虚拟机内无任何残留，Mac 侧意图与未用密钥归档到 `ai-runtime/config/failed-attempts/`，补建目录后重做成功。
2. pandas broker 在 systemd 下预检失败：AppArmor 拒绝 PrivateTmp 用户命名空间内的 Docker socket 连接；以 drop-in 只对该 unit 关闭 PrivateTmp。
3. Mac 发布脚本重启 Django 时不处理 Pi worker；服务栈改为 AI writer 重启时同步重启 Pi worker。
4. 复查初始化脚本时发现每次运行都会重启 broker 账号的 user manager（会停掉 Docker 和两个 broker）；改为仅在委派配置变化时重启，已在测试虚拟机核实重跑不重启。

`本机文件/运营系统迁移/` 下的启动与守护脚本不在 Git 中，改动前已备份到同目录 `backup/2026-12-12-mac-ai-runtime/`。

## 仍未覆盖

- Mac 睡眠唤醒后的时钟实测与整机重启后的自动恢复实测（守护逻辑已具备）。
- 测试虚拟机 `teruisi-ai-p0` 仍保留（已停止）。
