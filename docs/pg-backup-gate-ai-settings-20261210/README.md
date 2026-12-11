# 备份闸登记 ai_assistant 0092/0093 新表（2026-12-10）

## 现象

2026-12-10 09:03 每日备份和 18:08 控制台「立即备份」都在 `consistent_dump` 阶段失败：`pg_dump` 跑完约 20 分钟后，`django-postgres-maintenance.ps1:874` 抛出 `PostgreSQL AI table is outside the adopted inventory: ai_customer_service_auto_analysis_settings`。最后一个成功恢复点是 `daily-20261209T005300Z-1365196f1a67`。

## 根因

`ai_assistant` 0092 建表 `ai_customer_service_auto_analysis_settings`，0093 建表 `ai_web_search_settings`。Python 侧 `backend/ai_assistant/table_manifest.py` 已登记，PowerShell `Assert-MaintenanceEvidence` 的 `ai_*` 清单没有登记。代际闸（165/166）此前已扩，只差表清单。

## 修复

- `Get-MaintenanceAiTaskTables`：按迁移回执承认两张表。0092 须有 0091 与 0090 前驱，0093 须有 0092；重复回执、无回执而表存在一律拒绝。
- `tests/test_postgres_no_key_generation_159.py`：补 7 个用例，真实 PowerShell 5.1 与 7 双宿主运行。

## 必需检查

- 两种 PowerShell 解析 0 错误；文件保持 UTF-8 BOM + LF。
- `tests/test_postgres_no_key_generation_159.py` 5/5；`tests/schema-addition-enumeration-consistency.test.mjs` 32/32。

载荷：`tools/django-postgres-maintenance.ps1`，随 Django app 发布，无 migration。
