# 数据导入：时间轴优先与最近 30 天成功率（2026-12-13）

状态：开发完成，未合并，未上线。

## 改动

- 点击侧栏“数据导入”进入“链路规则”，默认显示排程时间轴；页签和二级导航中“链路规则”排在最前。URL 默认视图仍是文件导入，旧链接和带 `source` 的跳转不变。
- 并发槽位说明移到时间轴下方。
- 新增最近 30 天首次、最终成功率：顶部按全部、ERP、京东、天猫汇总；时间轴、矩阵和规则详情按规则显示。口径见[使用手册](../使用手册/数据导入/import-monitor.md#链路规则)。
- 后端新增只读接口 `import-chain-success`（workflow reader，两次查询），前端经 `/api/imports/chain-success` 访问，鉴权与今日状态接口相同。

## 检查

- 后端新增测试 5 项通过。
- 前端相关测试只有 2 项失败，在未改动的 `main`（76c3dd0）上同样失败：`data import navigation switches real workspaces…`、`module view registry covers every shell module…`。
- TypeScript 错误 173 项，与 `main` 基线数相同，改动文件没有；eslint 无问题。
- 用只读账号对正式库核对：165 次任务，首次成功 121，最终成功 160，与直接查询一致。

## 上线影响

无迁移、依赖变化，没有删除或改名的文件。含前端、`lib/` 和后端改动，会重启前端 Worker 和 Django 服务；是否重启 5791 以发布脚本判定为准。
