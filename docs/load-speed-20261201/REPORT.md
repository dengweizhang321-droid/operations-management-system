# 首页与库存加载提速（2026-12-01）

状态：开发分支 `codex/load-speed-20261201`，未合并、未上线；统计信息维护脚本已于 2026-12-01 14:56 经用户授权执行（见文末）。

## 实测现象（生产只读，2026-12-01 14:3x）

| 接口 | 耗时 |
| --- | --- |
| 页面框架（HTML/JS/CSS） | 约 0.01 秒，已压缩并长期缓存 |
| `/api/bi/cockpit`（首页默认“本月”） | 每次约 8.3 秒，库存来源 `unavailable` |
| `/api/inventory/overview` 首次 / 缓存后 | 30.7 秒 / 0.6 秒 |
| 市场筛选、客服会话首次 / 之后 | 约 6 秒 / 0.06–1 秒 |

## 根因

1. 库存 `_stockout_days_map` 每 1000 个货号一条查询，`product_code IN` 加批次子查询。只读 EXPLAIN 显示单个分片 9.8 秒（嵌套循环 32 次重扫 55.5 万行），超过 reader 7 秒语句超时；首页库存来源每次等满 8 秒后失败，失败结果不进缓存，下次照旧。
2. 规划器统计过期：`inventory_stock_lines` 的 `snapshot_date` 直方图仍为 2026-06-24～07-12；`netshop_rows`、`inventory_age_lines`、`market_ranking_entries` 等大表自 11-28 启动以来从未 ANALYZE。PostgreSQL 日志显示 11-19、11-26、11-28 有非正常关机，计数器清零，大表按默认 10% 阈值长期达不到自动 ANALYZE 条件。

## 修改

- `backend/inventory/query.py`：先取完成批次 id，再单次扫描窗口，货号在 Python 内过滤（≤1000 个时仍下推）。同一 SQL 只读 EXPLAIN 实测 0.41 秒；口径不变。
- BI 驾驶舱：新增 `deferInventory`，首屏不再等库存；新增 `/api/bi/inventory`（Django `read_inventory` + Worker 路由/契约），独立读取并复核销售版本，单独给 25 秒预算让冷缓存一次算完。前端库存卡片仿照流量卡片独立加载。
- 首页缓存预热：`worker/home-cache-warmup.ts` 挂在既有本地每分钟定时入口，上海 07:00 后每 5 分钟最多一次，按浏览器相同路由与本机身份依次读取首页三项默认请求；开机预热期跳过，失败静默。

## 检查

- 后端：`bi`、`inventory` 测试 289 项，5 项失败/错误与未修改 main 完全相同（既有，非本次引入）；新增延后库存测试通过。
- 前端：新增预热测试与 BI 契约测试 7 项通过；改动文件 eslint 0 问题、无新增类型诊断；`vinext build` 成功；Django 边界检查 0 违规。

## 待授权的生产维护

`refresh-planner-stats.ps1`：`ALTER SYSTEM SET autovacuum_analyze_scale_factor = 0.02` + `pg_reload_conf()` + 全库 `ANALYZE`。不停服、不改数据；`postgresql.auto.conf` 未被发布/启动工具读取。

执行结果（2026-12-01 14:56，用户授权“统计信息修复”）：全库 ANALYZE 45.2 秒，`autovacuum_analyze_scale_factor` 回读 0.02，五张大表 analyzed 时间均为 14:56–14:57。仅统计修复、代码未上线时复测：

| 接口 | 修复前 | 修复后 |
| --- | --- | --- |
| `/api/bi/cockpit` 本月，库存来源 | 8.3 秒，unavailable | 冷 6.6–8.3 秒 → 缓存后 0.37–0.49 秒，ready |
| `/api/inventory/overview` 冷 | 30.7 秒 | 6.4 秒 |
| 客服会话冷 | 6.5 秒 | 3.9 秒 |
| 市场筛选冷 | 6.1 秒 | 5.4 秒（主要非统计原因） |

库存 reader 日志此后无 `QueryCanceled`。首页冷读取仍需本分支代码上线（延后库存 + 预热）消除。
