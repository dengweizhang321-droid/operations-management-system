# Django 进程号登记错误导致发布中止（2026-12-26）

## 经过与原因

发布在同步完文件、停掉网页后中止：`services.pids.json` 的 23 个 Django 进程号有 22 个属于早已退出的进程，`django_owned()` 拒绝停止，守护进程也拉不起来，网页停了约 3 分钟。

推断来源（日志有 `Address already in use`，未在生产复现）：01:45 本机端口耗尽，守护进程执行 `start`；`is_port_listening()` 把连接出错当成端口空闲，新进程抢不到端口，健康检查由旧进程应答，已退出的进程号被存下。隔离测试用替身进程复现了这条路径。

## 改动

分支 `codex/fix-django-pid-records`，只改 `tools/mac/stack/` 和对应文档。现行规则见 [Mac 运行栈脚本](../运维/部署与启动/mac-stack-scripts.md#发布语义)。

## 上线时的生效范围

- 本批只改 `tools/` 和文档，发布范围是 `helperTools`：只重启 5791（需 5791 空闲），不重启网页和 23 个 Django 服务，不迁移、不更新依赖。
- 守护进程不需要重启：它只导入 `stack_layout.py`（本批未改），启停另起子进程执行 `mac_verify_stack.py`，下一次调用即用新代码。桌面应用同样如此。Pi worker、钉钉进程、AI 浏览器服务不加载这几个文件。发布脚本覆盖不到、需要另行重启的常驻进程：无。
- 本次发布执行的仍是旧发布器，没有发布前核对。单独发布本批时它不停 Django；如果和后端改动一起发布，旧发布器会按登记表停服务，登记错就会重现本次故障。

## 上线前手工核对登记表（只读）

在运行副本的 `tools/mac/stack` 目录执行，使用现役代码；不发信号、不写文件：

```bash
LC_ALL=en_US.UTF-8 ../../../.runtime/mac-pg-runtime/venv/bin/python -B -c '
import json, stack_layout, stack_process as p
L = stack_layout.load()
r = json.loads((L.runtime_dir / "services.pids.json").read_text())["django"]
bad = []
for name, rec in r.items():
    try:
        if not p.django_owned(rec, L.backend): bad.append((name, rec["pid"], "没有在运行"))
    except RuntimeError as e:
        bad.append((name, rec["pid"], str(e)))
print("登记", len(r), "条（应为 23）；不一致：", bad or "无")
'
```

结果须为“登记 23 条”且“不一致：无”。不是这样就先不发布。2026-12-26 开发时执行一次，结果为 23 条、无不一致；上线前仍须重做。

## 未改的相邻问题

- `mac_publish.restart_django_and_worker()` 停服务后仍用连接判断端口已释放。端口耗尽时如果有旧服务没退出，发布可能把它当作新服务沿用，代码仍是旧的（改动前同样如此）。
- `mac_control.py restart-full` 没有发布前核对，登记错时仍是先停网页、再在停 Django 时报错。
