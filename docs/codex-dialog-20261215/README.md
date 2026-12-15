# Codex 第二批对话与文件历史

2026 年 12 月 15 日。分支 `codex/codex-dialog-1215` 基于第一批已发布提交 `5ee10ee`。只提取对话与原有文件历史相关代码，保留第一批的按轮展示、长文目录、表格、复制和滚动。以下记录限开发分支及隔离检查。

## 接口和用户可见行为

| 操作 | 行为与边界 |
| --- | --- |
| 同步回复 | [对话入口](../../app/ai-pi-agent-view.tsx)先取得详情和事件页，仅对前台的活跃 Codex 任务尝试订阅。按帧合并增量，按事件序号去重，有缺口时回到上一次连续位置重新读。切换会话、权限失效及环境代际变化时清理对应状态。恢复只读，不重发任务。 |
| 切换标签页 | 切换到普通对话或浏览器后台时关闭订阅和历史面板，Codex 后台常规刷新间隔 10 秒。回到前台立即补读。 |
| 回答阶段 | [公开输出](../../backend/ai_assistant/pi_public_text.py)按同轮正文摘要匹配来源。识别进度、答复片段和最终答复。来源的未知、显式空值或首尾冲突记作未分类，保留正文。旧记录全无阶段标记时沿用第一批的最后一条正文定位。 |
| 追问 | 同一任务保留一条待执行追问。会话详情返回 `queuedFollowUp`，发送时附 `queueVersion`。替换需确认，编辑和取消按当前版本执行。旧页面可首次排队，覆盖已有内容缺少版本返回 409。当前任务成功后再核实权限、范围、环境与父任务，消费和下一轮创建同事务提交。 |
| 停止 | 新页面携带原轮次 `operationId`。服务端在会话锁内核对目标，过期返回 409，禁止转向新任务。原轮同一回执可重读。旧页面未传目标时仍沿用原流程。停止时丢弃待执行追问。保留可见正文。 |
| 历史文件 | [历史面板](../../app/ai-codex-history.tsx)支持按文件名及扩展名筛选、翻页和原接口下载。[服务端](../../backend/ai_assistant/codex_history.py)只取有权读取的当前会话原有文件元数据，按创建时间及 ID 倒序。默认 50 条，最高 100 条。翻页游标绑定会话、环境代际、身份、权限和筛选条件。刷新可见新增文件，跨页无固定快照。 |

下表路径相对于 `/api/ai/pi/sessions/{id}`。接入沿用[签名转发](../../lib/ai/django-route.ts)、[AI writer 路由](../../backend/ai_assistant/pi_views.py)和[会话权限检查](../../backend/ai_assistant/pi_service.py)。

| 方法和路径 | 参数 |
| --- | --- |
| GET `/events` | `after`、`limit`，浏览器以 `Accept: text/event-stream` 及 `X-Codex-Stream-Key` 请求订阅，网关签名后短读。旧 JSON 接口保留。 |
| POST `/messages` | 原消息体可带 `queueVersion`，已处理的排队请求使用原 `clientRequestId` 防重。 |
| PATCH `/follow-up` | 必填 `version`、`action`。替换使用 `replace` 和 `message`，取消使用 `cancel`。 |
| POST `/abort` | 原 `clientRequestId` 加可选目标 `operationId`。 |
| GET `/artifacts` | `q` 最长 160 字，`format` 单个扩展名最长 16 字符，`cursor` 原样回传，`limit` 为每页条数。返回 `items`、`nextCursor`。 |

## 容量与降级

- [Worker 订阅](../../lib/ai/codex-stream.ts)仅在 Worker 的 `AI_CODEX_STREAM_ENABLED=true` 时启用。未配置时直接返回 JSON，当前页面继续按 2.5 秒刷新。之后开关改为开启，需要重新加载页面。遇到临时拥塞或断流，先回退轮询，通常在 30 秒后再试。
- 每段最多 8 秒或 32 次短读，间隔 250 毫秒。Worker 实例和 [Django 写进程](../../backend/ai_assistant/codex_stream.py)分别限制 8 路订阅和 3 个同时短读。首读等待预算 350 毫秒，后续 125 毫秒。写进程 12 线程，订阅不长期占用线程。普通轮询和其他入口仍会占用服务资源。多实例部署需重新核定总预算。
- 独立文件预览、分片传输、大文件扩容、办公镜像和新数据集均留在第三批。本批不改原有上传上限、文件存储或数据库结构。

## 隔离检查记录

前端构建和 Django 系统检查通过。指定的 Django 测试集运行 299 例通过，其中含继承的公共用例。前端及转发路由 12 例通过。全仓 TypeScript 仍有与基线逐行相同的报错，后端边界检查仍报告既有引用 `tools/tmall-warehouse-login.ts` → `tools/worker-local-release.mjs`。

[组件回放](../../tests/codex-ui-replay.mjs)使用断网 Chrome 和合成事件，覆盖 20 轮、5 万中文字符、表格放大、重复与断线、迟到响应、排队编辑取消、四档屏宽和 106 个文件的 50/50/6 分页。另核对搜索、扩展名筛选、下载链接及搜索框按 Esc 关闭。合成数据不代表实机业务结果。

[并发回放](../../tests/codex-stream-replay.mjs)通过[隔离服务](../../tests/codex-stream-fixture.py)启动临时 SQLite WAL 与 12 线程 Waitress，使用真实签名短读和 Worker 订阅代码。每轮 8 路，每路正文及工具各 12 条。第 9 路订阅按预算拒绝，另一个排队任务测试停止。检查了过期停止、停止回执重放、排队版本冲突和历史文件翻页。

| 最终代码复跑 | 正文 P95（毫秒） | 工具 P95（毫秒） | 排队停止受理（毫秒） |
| --- | ---: | ---: | ---: |
| 1 | 272.5 | 262.6 | 9 |
| 2 | 270.0 | 258.6 | 16 |
| 3 | 266.4 | 277.2 | 15 |

计时自合成事件事务提交后开始，到同一离线浏览器前台页中各 React 对话组件提交后第二次动画帧回调。包含本地签名 HTTP、Node 中的订阅代码和浏览器组件更新，工具详情使用测试展示组件。未包含模型生成、上游落库等待、实际网络、独立多设备和完整页面负载。停止列为排队任务收到 HTTP 202，未测真实模型中止耗时。未做 PostgreSQL 17 多端并发和生产验证。

```sh
node tests/codex-ui-replay.mjs
node --import tsx tests/codex-stream-replay.mjs /absolute/path/to/isolated/venv/bin/python
node --import tsx --test tests/ai-pi-frontend.test.ts tests/ai-pi-retired-session.test.ts
```

## 后续发布与回退

当前没有操作生产环境。若后续获授权发布，按当时完整差异重新判定。此分支涉及 `app/`、`lib/` 和 `backend/`，预计需重启前端 Worker、Django 服务及已启用的钉钉服务，且 `lib/` 会触发 5791 空闲时重启。无依赖更新或数据库迁移。启用实时订阅需明确配置开关。

遇到订阅异常时可先停用开关，页面恢复轮询。排队及停止的保护独立于订阅开关。队列使用原有派发表，已消费的条目会保留完成状态并清空消息体。旧版消费逻辑依赖删除或改写请求摘要，回退须保留兼容队列处理并核对在途任务，不直接用旧消费者接管。实际回退需按项目发布流程另行执行。
