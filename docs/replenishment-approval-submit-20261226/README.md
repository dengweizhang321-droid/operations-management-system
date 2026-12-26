# 备货自动提交审批：分支说明

分支 `codex/lean-restock-submit`，2026-12-26。未合并、未上线。整个功能和“系统自动发起”两个开关都默认关闭。

## 合并前必须先处理：两条分支都有 0025

| 分支 | 迁移 | 依赖 |
| --- | --- | --- |
| 本分支 | `inventory/0025_replenishment_submissions` | `0024_plan_evidence` |
| `codex/lean-step2c-restock-supply` | `inventory/0025_bi_reader_arrival_read` | `0024_plan_evidence` |

两个文件同时进 `main`，Django 会因为有两个末端迁移而拒绝执行。本分支暂时保留 0025（可能比另一条先上线）。后上线的那一批要改成 0026，并把依赖改到先上线的那个 0025 上，改完重新演练一次迁移和回退。

## 回退

用过一次以后，计划历史里会有“已提交审批”的记录，上一版的数据库限制不认识这个动作。本迁移的回退步骤会先删掉这类记录，再装回旧限制并删掉三张新表。

顺序：**先退数据库，再退代码。** 反过来的话，旧代码的就绪检查会因为库里多出三张表的权限而不通过。

1. 停止库存写入服务和定时进程。
2. 用现版本代码执行 `manage.py migrate inventory 0024_plan_evidence`。
3. 换回上一版代码，启动。

回退会丢掉：审批提交的全部记录，和计划历史里的“已提交审批”几条。钉钉里已经发起的审批、备货表里的内容、发过的群消息不受影响，需要的话由人处理。回退属于生产数据库操作，须另有授权。

演练用例：`backend/inventory/tests/test_replenishment_migration.py`（只在 PostgreSQL 上跑）。
