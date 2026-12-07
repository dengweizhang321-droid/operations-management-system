# 数据导入：链路规则与任务队列运行记录改版报告

- **日期**：2026-12-07
- **基线提交**：`origin/main` `23623986`
- **开发分支 / Worktree**：`codex/import-chain-rules-task-queue-20261207`（`D:/wt-import-chain-rules-task-queue-20261207`）
- **方案稿**：[数据导入-链路规则与任务队列方案稿.html](数据导入-链路规则与任务队列方案稿.html)（已在 Windows `file:///` 路径无错验证并经用户确认）
- **数据库迁移**：无新增 Django migration（纯复用既有 `automation_logical_runs` / `automation_attempts` / `automation_module_results` 只读投影及既有 `POST /api/workflow/autoimport/requeue`）

## 1. 变更范围

### 后端与目录生成（Django + 工具）
- `tools/build-import-chain-catalog.mjs`、`lib/imports/chain-catalog.generated.json`、`backend/workflow/import_chain_catalog.json`：
  - 全部 7 条生产链路（19 条规则）统一改为从 `backend/workflow/autoimport_rules.json` 生成（`source: "autoimport"`，`workflowIds: []`）；
  - 京东商品数据拆分为 4 店独立规则；按用户决定隐藏尚未接入任务表的 `tmall_warehouse`（天猫入仓监控）；
  - 补充前端展示所需的无敏感静态元数据（`ruleKey`、`backendChain`、`accountKey`、`browserGroup`、`scheduleAt`、`retry`、`sources`、`timeoutMinutes`、并发与异常分级说明）。
- `backend/workflow/import_chain_status.py`：
  - 当 `workflowIds` 为空时直接只读查询任务表并返回 `source: "autoimport_task_queue"`，不再强依赖 `N8N_STATUS_DATABASE_PATH`；保留 `workflowIds` 非空时的旧 n8n 读取兼容路径；
  - 批量查询今日 `AutomationLogicalRun` / `AutomationAttempt` / `AutomationModuleResult`（零 N+1），增量返回 `ruleKey`、`chainKey`、`browserGroup`、`overallStatus`、`attemptCount`（排除 `ABANDONED_*`）、`maxAttempts`、`heartbeatAt`、`nextRetryAt`、`lastErrorClass`、`noAutoRetry` 与 `sourceResults[]`。
- `backend/workflow/automation_run_query.py`、`backend/workflow/automation_run_views.py`、`app/api/workflow/automation-runs/route.ts`：
  - 增量放行并实现 `overallStatus`（支持 `partial` 与 `EXECUTION_VALUES`）、`ruleKey`、`browserGroup` 服务端筛选；
  - 列表项增量返回 `ruleKey`、`browserGroup`、`finalOutcome`、`lastErrorClass`、`heartbeatAt`、`noAutoRetry`、`verifiedModuleCount`、`countedAttemptCount`、`lastFinishedAt`（在现有批量聚合 SQL 内顺带统计，零 N+1）。

### 前端与类型契约（Worker）
- `lib/imports/chain-status.ts`、`lib/imports/autoimport-presentation.ts`、`lib/ai/page-data-tools.ts`：
  - 扩展 `ChainTodayResponse` / `ChainTodayItem` 支持 `source: "autoimport_task_queue"` 及任务表新字段；
  - 同步更新 AI `getAutomationRunStatusPageData` 对 `jd_promotion` / `jd_promotion_cut_meat` 的新 `workflowId` 匹配；
  - 抽取链路规则与任务队列运行记录共用的状态归类、中文数据源名称、浏览器组标签与阶段徽章辅助函数。
- `app/import-chain-rules-view.tsx`、`app/import-monitor.css`：
  - 新增顶部任务表模式说明、今日状态大盘汇总胶囊（可点击筛选）、浏览器组筛选、「仅看异常」开关，以及右上角 **「矩阵视图 / 排程时间轴」** 切换；
  - 矩阵单元格与时间轴卡片完整展示状态、来源进度、排程与重试规则、浏览器组与槽位归属；
  - 规则详情右侧抽屉重构为 A/B/C/D 四区块（规则配置、今日运行态与四阶段来源表、业务口径与异常分级、配置来源），支持直达「任务队列运行记录」及管理员二次确认「重新排队」。
- `app/import-automation-queue-view.tsx`、`app/import-module-view.tsx`、`app/import-run-records-view.tsx`：
  - 在「数据导入 › 运行记录」二级页签新增 **「任务队列运行记录」** 子视图（服务端按日期/链路/状态/浏览器组分页，支持请求取消与代次防竞争）；
  - 行展开按需懒加载 `attempts`（标明 `ABANDONED_*` 锁忙不计次数）与 `module-results`（四阶段与批次 ID）；
  - 管理员对 `needs_human` / `failed` 任务可执行二次确认「重新排队」（调用 `POST /api/workflow/autoimport/requeue`）。

## 2. 必需代码检查结果

| 检查项 | 命令 / 范围 | 结果 |
| --- | --- | --- |
| 链路目录生成一致性 | `node tools/build-import-chain-catalog.mjs` | 通过（7 链路 / 12 主体 / 19 任务表规则 / 0 n8n ID） |
| 前端与 AI 工具单元测试 | `npx tsx --test tests/import-monitor.test.ts tests/ai-page-data-tools.test.ts` | 通过（25/25 pass，0 fail） |
| Django 后端测试 | `manage.py test workflow.tests.test_import_chain_status workflow.tests.test_automation_run_query workflow.tests.test_automation_run_views workflow.tests.test_autoimport` | 通过（137/137 OK，System check 0 issues） |
| TypeScript 类型检查 | `npx tsc --noEmit`（核查全部本次修改与新增文件） | 本次涉及文件 0 错误 |
| 定向 ESLint | `npx eslint <本次修改与新增的 11 个 JS/TS/TSX 文件>` | 通过（exit 0，0 错误 0 警告） |
| Git 差异格式 | `git diff --check` | 通过（无格式问题） |

## 3. 范围与后续动作

- **按完整差异判定的发布组件范围**：同时包含前端（Worker：`app/`、`lib/`）与后端（Django：`backend/workflow/`），无 Django migration 变化。
- **当前状态**：代码修改、必需检查与本地提交已完成；**尚未合并至 `main`，尚未准备生产制品，尚未发布上线**。
- **下一步**：等待用户明确授权「合并并准备制品」后，按规范推送并合并至最新 `main`、生成对应 Worker + Django 制品并回传绑定摘要；上线需另行明确授权。
