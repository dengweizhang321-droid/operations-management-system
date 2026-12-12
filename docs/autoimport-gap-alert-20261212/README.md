# 45 天持续补缺与 Mac 人工提醒（2026-12-12）

状态：已合并到 `main`；上线以 `MAC-PUBLISHED.json` 回执为准。

## 原因

- 天猫商品日、推广日只查最近 7 天，且一天最多 6 次、每次 2 天。
- 京东 SKU/SPU 只查昨天所在月份，10-30、10-31 因此一直缺失。
- “需要人工处理”提醒调用 `pwsh.exe`，Mac 上不存在；helper 在工作线程中运行并丢弃 stderr，所以失败没有留下日志。

## 改动

- `tools/autoimport/tmall-daily-runner.ts`：窗口 45 天；从最近的缺失日补起；普通失败继续同次的另一天，需人工则停止。
- `backend/workflow/autoimport_rules.json`：天猫六店 `maxAttempts` 6 → 23，每小时一次直到 23:00。`enabled` 不变，发布时仍以运行副本为准，五家未录入的店铺保持关闭。
- `tools/autoimport/jd-products-runner.ts`：SKU/SPU 窗口 45 天；缺口按月拆分，从最近的补起。
- `tools/needs-human-alert-mac.mjs`（新）与 `tools/autoimport/needs-human-alert.ts`：Mac 上改用 Node + dws 发送。
- `lib/imports/chain-catalog.generated.json`：由 `tools/build-import-chain-catalog.mjs` 重新生成。

## 检查

- 相关前端与工具测试 101 项：96 通过，5 项因缺少真实样本或限 Windows 而跳过。
- `workflow.tests.test_autoimport` 67 项通过；`tools/mac/stack` 50 项通过。
- `workflow.tests.test_import_chain_status` 有 35 个报错，换回原规则文件后报错相同，不是本次引入。
- 改动文件没有 TypeScript 或 ESLint 错误。
- `needs-human-alert-mac.mjs --check` 在本机通过收件人和机器人核验。未真实发送过消息，发送回执格式未验证。
- 未用真实店铺验证 45 天补缺，平台能否提供较早日期的数据未知。

## 发布就绪说明

相对已发布提交 5694ba4，只含本任务的提交；没有删除或改名的文件。

含前端、后端和 `tools/` 改动：发布会重启前端、Django 服务和 5791 辅助服务，无迁移、无依赖变化。

10-30 的京东缺口只有在 12-14 10:00 的任务之前上线才会进入窗口，10-31 为 12-15 之前。
