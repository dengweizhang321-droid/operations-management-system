# 京东四店客服聊天记录下载导入

2026-12-05起改为后端任务表调度（任务表方案见 [docs/jd-customer-service-task-queue-20261205/](../../jd-customer-service-task-queue-20261205/)），不再走 n8n 定时触发；n8n 库里原四条客服工作流保持暂停、不删，仅作历史参照。

## 规则与调度

| 门店 | `accountKey` | `ruleKey` | 每天（北京时间） |
| --- | --- | --- | --- |
| 志高商用设备旗舰店 | `jd-yiyong-director` | `jd-cs-equipment-daily` | 09:05 |
| 志高商用厨电旗舰店 | `jd-chudian-weizhang` | `jd-cs-chudian-daily` | 09:25 |
| 志高商用洗碗机旗舰店 | `jd-cuizhiwang-dengweizhang` | `jd-cs-dishwasher-daily` | 09:45 |
| 志高切肉机旗舰店 | `jd-maidehao-operator1` | `jd-cs-cutmeat-daily` | 10:05 |

规则定义在 `backend/workflow/autoimport_rules.json`（`chain: "jd_customer_service"`），链路为 `jd_customer_service`，每条规则单一来源 `rolling_window`：固定截至昨天的滚动 30 天导出并按日拆分导入。重试每 60 分钟一次，到 23:00 为止，不限次数；`needs_human` 结果不自动重试，其中包括已提交密码但未确认登录（`post_submit_unconfirmed`）。

## 执行路径

后端任务队列（`backend/workflow/autoimport.py`）按规则到点创建 `AutomationLogicalRun`，由 helper 认领后调用 `tools/autoimport/jd-customer-service-runner.ts` 执行：打开对应门店的专用 Chromium 会话，导出会话 Excel 与聊天记录 LOG（`exportCustomerServicePair`，来自 `tools/jd-customer-service-n8n-pipeline.ts`），按日拆分并逐日导入（`importCustomerServiceDailyPair`），每日导入后立即回查批次。京东确认框条数可能与列表总数不同，核对规则见 [条数核对](../../jd-cs-count-evidence-20261214/README.md)。失败归类、登录态识别沿用 `customerServiceFailureCode`/`customerServiceFailureReason`。

helper 入口固定为 `/jd/customer-service/autoimport-run`，走 `tools/tmall-sycm-cookie-pipeline.ts` 的 autoimport-run 准入；门店身份通过 `x-teruisi-jd-customer-service-store-key` 头传递并与认领的任务绑定，不接受跨店头。

## 监控与运行记录

链路规则页面（数据导入 › 链路规则）的"今天状态"直接读取 `AutomationLogicalRun`/`AutomationAttempt`（只读 SELECT），不再读 n8n execution。页面对任务表规则显示"任务表运行 · 运行记录见数据导入 › 运行记录"，不再提供"在 n8n 查看运行记录"链接。

- 完成：`finished` 且全部日期成功 → 页面显示"今天已完成"。
- 部分完成：`finished` 但 `plan_summary.finalOutcome === "partial"` → 额外提示"部分完成，缺的天数会按计划重试"，未成功的日期在重试预算内会自动重新排队。
- 需人工：`needs_human`（通常为登录态失效或身份不匹配）→ 额外提示"需人工处理后在运行记录里重新排队"，不自动重试；需要在数据导入 › 运行记录里人工重新排队。
- 失败：`failed`（重试预算内会自动重试）。

旧的 n8n 一键闭合控件、`/coordination/jd-customer-service-close*` helper 路由、`JD 客服闭合授权` 后端接口均已删除；不再需要人工在 n8n 侧闭合失败执行。

`tools/n8n_schedule_watch.py` 跳过 `source: "autoimport"` 的目录条目（它们没有 n8n execution 记录），不会因此误报"未运行"。
