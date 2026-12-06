# 吉客云五表下载导入

2026-12-06 起改为后端任务表调度（任务表方案见 [docs/jackyun-daily-task-queue-20261206/](../../jackyun-daily-task-queue-20261206/方案.md)），不再走 n8n 定时触发；n8n 库里原工作流 `J8kY2mQ5vR7sT4pN`（“吉客云导入系统”）已暂停，仅作历史参照，详见[暂停记录](../../jackyun-daily-task-queue-20261206/暂停记录.md)。本页以下描述任务表执行后的现状；网页会话/HTTP 传输的历史发布记录见 [`吉客云n8n五表先导出后导入.md`](吉客云n8n五表先导出后导入.md)（已退役，仅供追溯）。

## 规则与调度

| 链路 | `ruleKey` | `accountKey` | 每天（北京时间） | 重试 |
| --- | --- | --- | --- | --- |
| 吉客云五表 | `jackyun-daily` | `jackyun-main` | 00:10 | 失败每 60 分钟重试一次，到 23:00 为止，最多 23 次 |

规则定义在 `backend/workflow/autoimport_rules.json`（`chain: "jackyun_daily"`）。一天一轮，同一天各次重试共用同一轮计划、下载目录和导入清单：已下载、已导入的表直接沿用，只重做没成功的表。

五表导出顺序：分仓库存（`inventory`）、组合装及子件（`combos`）、发货时间销售明细（`sales`）、库龄（`inventory_age`）、SKU 货品（`products`）；五表全部导出并校验通过后，再按货品、库存、库龄、销售、组合装顺序统一导入。库存采集日为当天，销售截止昨天、滚动 45 天；库存与库龄只标记实际采集日的当前查询结果。销售依赖本轮库存导入产生的成本源：库存本轮没导入成功时，销售记为失败，等下一次重试。

单次尝试超时上限 50 分钟。

## 执行路径

后端任务队列（`backend/workflow/autoimport.py`）按规则到点创建 `AutomationLogicalRun`，由 helper 认领后调用执行器 `tools/autoimport/jackyun-daily-runner.ts`：复用原有的 `runApiExports`（五表接口导出）、`runJackyunDownload`（单表校验与导入）、`verifyPublishedJackyunBatches`（复核）等函数，走专用 Chromium 的 DPAPI 登录会话。helper 入口固定为 `/jackyun/autoimport-run`，调度器路由到吉客云浏览器组（`.runtime/jackyun-chrome-profile`），不与京东、天猫共用登录目录。

## 需人工处理

| 类型 | 典型原因 | 处理 |
| --- | --- | --- |
| 登录/会话 | 吉客云登录失败、验证码、DPAPI 凭据被拒或锁定、浏览器未完成首次登录配置、接口风控需人工确认、直连会话失效需重新登录 | 暂停并发钉钉单聊提醒，不自动重试；打开专用浏览器登录或完成验证后，到数据导入 › 运行记录重新排队 |
| 导入结果不明 | 部署期间规则版本变化、导入结果无法证明等 `*_MANUAL_ACTION` 情形 | 暂停并发钉钉提醒；到数据导入页核对导入结果后重新排队 |

其余任务没出现、提交结果未知、下载超时、导入 502/503/504、服务器时钟异常、行数或证据不符、销售被库存阻塞等按普通失败处理，留给每 60 分钟的重试。

## 监控与运行记录

链路规则页面（数据导入 › 链路规则）的"今天状态"直接读取 `AutomationLogicalRun`/`AutomationAttempt`（只读 SELECT），不再读 n8n execution。页面对任务表规则显示"任务表运行 · 运行记录见数据导入 › 运行记录"。

- 完成：`finished` 且五表全部成功 → "今天已完成"。
- 部分完成：`finished` 但 `plan_summary.finalOutcome === "partial"` → 提示"部分完成，缺的表会按计划重试"；未成功的表在重试预算内自动重新排队。
- 需人工：`needs_human` → 提示"需人工处理后在运行记录里重新排队"，不自动重试。
- 失败：`failed`，重试预算内自动重试。

旧的一键闭合控件、`/coordination/jackyun-close*`/`jackyun-recovery*` helper 路由、后端闭合与恢复授权接口均已删除；不再需要人工在 n8n 侧闭合失败执行，也不再有按 n8n 执行号的续跑或从头重采入口。

## 首次登录与凭据配置

专用浏览器使用当前 Windows 用户加密保存的 DPAPI 凭据，与日常浏览器、京东、天猫 profile 隔离。

```powershell
npm run jackyun:credential:setup   # 首次录入或更换密码
npm run jackyun:credential:status  # 检查保存结果
npm run jackyun:authenticate       # 只验证平台登录，不筛选、不导出、不导入
npm run jackyun:login              # 遇验证码或安全验证时，人工在专用浏览器完成登录
```

详细步骤见 [吉客云 Windows DPAPI 登录配置](吉客云DPAPI登录配置.md)。浏览器状态机与下载后处理的执行规范（字段核对、单次导出、下载事件绑定等）不受本次调度方式变化影响，仍以 [吉客云自动化状态机与下载后处理](吉客云自动化状态机与下载后处理.md)、[吉客云五类数据导入可复用工作流](吉客云五类数据导入可复用工作流.md)、[Playwright 状态机执行规范](吉客云Playwright状态机执行规范.md) 为准。

## 运行记录与文件位置

- 原始文件：`D:\谷歌浏览器\jackyun\<RUN_ID>\<module>\`。
- 下载交接事件：`outputs/jackyun-browser-events/<RUN_ID>/`。
- 本轮尝试日志：`outputs/autoimport/jackyun-daily/<logicalRunId>/<attemptId>/`。
- 导入前校验（无业务写入）：`outputs/jackyun-export-first-validation/<RUN_ID>/`；正式导入及归档：`outputs/jackyun-import-runs/<RUN_ID>/`。

销售覆盖范围、成本匹配、仓库过滤等业务口径不变，详见 [45 天销售窗口](jackyun-sales-rolling-window.md)。
