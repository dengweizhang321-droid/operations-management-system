# Mac AI 运行层（Codex / Pi Agent / pandas 沙箱）

日期：2026-12-11
分支：`codex/mac-ai-runtime`
状态：代码与文档完成；本机部署、镜像构建与启动门禁尚未执行（需另行授权）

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

## 用户决定（2026-12-11）

1. 中转地址 `https://chingsub2api.ccwu.cc` 允许继续使用。
2. 本次只更新 AI 相关文档；"发布入口改为 Mac 版"另立任务。
3. 76 个旧 Windows 会话不迁移运行环境。处理方式待定：现有冻结会在界面上同时隐藏历史和文件，与"可查看"的预期不符，需用户重新确认。

## 尚未执行

- 在本机创建正式虚拟机 `teruisi-ai`，构建 arm64 镜像（需下载 Python 基础镜像和 npm 依赖）。
- `prepare-pi` / `prepare-pandas`，修改 Mac 服务栈（`本机文件/运营系统迁移/` 下的启动与守护脚本），设置模型白名单。
- 启动门禁：签名探针、pandas 合成自检、`pi_worker --check`。Mac 睡眠唤醒后的时钟、开机自启动。
- 旧会话处理。
