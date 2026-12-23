# AI 浏览器控制第一批：施工报告

状态：本机服务、后端接入、启停脚本已完成并反审；对话页只有 HTML 效果，正式页面代码待用户确认。**未合并、未上线。** 分工：Opus 5.6 方案与反审，Sonnet 5.6 编码。接口以 [CONTRACT.md](CONTRACT.md) 为准。

## 反审后修正

- 停用开关会排在正在执行的命令后面（实测 19 秒，且可能超时失败）：改为立即生效，实测 0.25 秒。
- 状态查询同样排队（实测 18.8 秒）：改为不排队，实测 3 毫秒。
- 普通买家登录页误列入禁止名单，AI 会报“网址不允许”：改为返回 `needsLogin`。
- 服务异常退出后遗留的浏览器在下次启动时先关闭；所有可拦截的请求都做域名解析检查；`keyword`、`authorId` 等普通参数不再遮盖。

## 检查结果（2026-12-23）

| 检查 | 结果 |
| --- | --- |
| 浏览器服务测试 `tests/ai-browser-bridge.test.ts` | 34/34 |
| 工具登记 `tests/pi-browser-tools.test.ts`、`tests/pi-network-tools.test.ts` | 12/12 |
| 启停脚本 `tools/mac/stack/test_stack.py` | 76/76 |
| Django `test_pi_browser`、`test_pi_network` | 124/124 |
| Django `test_pi_codex`、`test_pi_codex_follow_up`、`test_pi_runtime` | 736/736 |
| 真实 Django 代码 + 真实 Node 服务 + 无窗口 Chrome 对接 | 通过：停用时拒绝、打开、截图入库、密码不外泄、内部地址与跳转拦截、15 万字符分段读取不丢不重、占用与接管、审计不含网址路径和正文 |
| 改动文件 `eslint`、`vinext build`、迁移检查（无新迁移）、`check_catalog_baselines` | 通过 |
| `tsc --noEmit` | 171 个错误，编码时与原代码逐文件对比相同 |
| `check:backend-boundary` | 失败，报错与未改动的原代码相同（仅检查文件数多 1） |

## 未验证

- 有窗口方式：`open -g -n` 启动、是否抢焦点、置前、后台标签页截图、从其他应用点链接时系统会选哪个 Chrome。
- 真实网站，包括登录保留、是否要求验证、开着 Shadowrocket 时的表现。
- 与取数任务同时运行；PostgreSQL 正式角色下的写入。

## 已知限制

- AI 看不到截图画面，只能读页面文字；截图供用户查看。
- 网页后台线程（Worker）发起的 WebSocket，若指向不带点的主机名或解析到内网的公网域名，拦截不到。运营系统的免登录只接受 `Host` 为回环地址的请求，不受此影响。
- 密码框被网页改成普通文本框且名称无提示时无法识别；封闭 Shadow DOM 内的输入框无法检查。

## 上线时注意

- 默认停用，须在 AI 管理里启用。无数据库迁移。
- 有后端改动，发布会停启本机服务；仅改 `tools/`、`config/` 的后续发布不会自动重启浏览器服务。
- 首次启动会生成 `ai_browser.secret`。
