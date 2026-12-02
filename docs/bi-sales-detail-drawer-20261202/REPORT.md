# BI 看板 / 销售分析右侧详情 + 工作计划标题显示

日期：2026-12-02　分支：`codex/bi-sales-detail-drawer-mockup-20261202`　基线：`origin/main` `32cc58b4`

## 需求与依据

1. 运营事务 · 工作计划表格：“工作事项”标题单行省略且无悬停提示 → 最多两行 + 悬停显示全文。
2. BI 看板、销售分析：表格行可点开右侧详情（带趋势图），参照网店分析 SPU 详情。
3. 外观依据：[样稿](BI看板与销售分析右侧详情样稿.html)（合成数据），用户确认“按样稿开发”。

分工：Sonnet 5.5 编码，Opus 5.5 规划与独立反审（用户 2026-12-02 指定）。开发前曾派 Codex 执行，按用户改定分工中止；其未提交半成品备份于 `.runtime/codex-bridge/runs/7cefebe7f4c540798f70c52d5cc2d939/partial-uncommitted.patch`，Sonnet 在其基础上核对、修正后继续。

## 提交

| 提交 | 内容 |
| --- | --- |
| `02e5bbc6` | 样稿 HTML |
| `6862effa` | 后端：只读店铺详情接口；品类详情追加日序列与店铺走势 |
| `28a294f9` | 共用右侧详情组件、Worker 薄代理、图表对比线 |
| `bc64e4f0` | 接入 BI 看板、销售分析店铺明细、品类分析；同步两处源码断言测试 |
| `25ef1789` | 工作计划标题两行 + 悬停提示 |
| `7cd97634` | 反审修复：品类详情按页面范围复用 `_period_for` 推上期；汇总走势改为显式开关 |
| `e69f2f59` | 反审修复：默认维度改回“销售渠道”、文案、抽屉宽度、切页清理、重复触发、旧样式删除、BI 表头 |
| `15128347` | 复审修复：销售分析页 full 请求固定带走势，切换维度不再整页重读 |

## 改动文件

- 后端（Django）：新增 `backend/sales/detail.py`、`backend/sales/tests/test_detail.py`；修改 `backend/sales/{views,urls,category,summary}.py`、`backend/bi/cockpit_sales.py`。无 migration。
- Worker：新增 `app/api/sales/shop-detail/route.ts`（薄代理，角色清单同现有品类详情路由）。
- 前端：新增 `app/sales-detail-drawer.{tsx,css}`、`lib/sales/detail-response.ts`；修改 `app/{bi-cockpit-view,sales-module-view,sales-category-view,operations-view,module-view-shared}.tsx`、`app/ui/charts/AnimatedBarTrendChart.tsx`、`app/globals.css`、`app/sales-category.css`、`lib/bi/cockpit-contract.ts`。
- 测试：`tests/filter-refresh-experience.test.ts`、`tests/table-column-filter-scope.test.ts`（断言随旧抽屉迁到新组件，检查项未削弱）。

## 接口

### `GET /api/sales/shop-detail`（新增，只读）

- 必填：`startDate`、`endDate`（1–366 天）、`targetPlatform`、`targetShop`。
- `identityMode`：`category`（默认，BI 与品类页店铺键）或 `summary`（销售分析汇总口径店铺键）。
- 上期：`previousStartDate`/`previousEndDate` 成对可选；缺省时若带 `range` 且起止日期等于该范围窗口，复用 `_period_for`，否则按 `_custom_period`。
- 页面筛选：`platform`、`outlet`、`channel`、`productQuery`、`scopeCategory`。
- 返回：`comparisonPeriods`；`current/previous/yearAgo`（净销售、大毛利率、订单数、客单价）；`mom`、`yoy`、`shareRate`（分母为当前筛选范围）；`daily`、`previousDaily`（按日期稠密对齐）；`categories[]`（类目、净销售、占本店、环比、同比，降序，上限 500，带 `pagination`）。

### 既有接口的兼容追加

- `GET /api/sales/category-analysis/detail`：原字段不变；追加 `detail`、`shopTrendMeta`，店铺追加 `daily`（最多 50 家）；新增可选 `range`。
- `GET /api/sales/summary`：新增可选 `includeOutletTrend=1`，返回 `outlets[].daily` 与 `outletTrend`。仅销售分析页带；商品、网店、BI、AI 工具 `get_sales_summary` 不带，响应不变。
- BI cockpit：`categories[].daily`（本期最后 30 天迷你线）。

口径：净销售、大毛利率、订单数、客单价、去年同期均复用 `metric_aggregates`/`serialize_metric`/`_period_filter`/`add_years`/`sales_queryset`；退款按负值计入；店铺身份“平台 + 店铺”隔离，数据范围沿用现有 principal 过滤。

## 检查

只做构建、部署、启动所需程序检查，未做浏览器功能验收与生产数据回查。

- `npm run build`：通过。
- `tsc --noEmit`：本次改动文件无错误；剩余错误位于未改动文件（`lib/ai/business-market-v2-tool-candidate.ts`、`tests/`、`tools/`）。
- Django `check`：无问题；sales/bi 受影响测试 97 项通过（含新增上期推算、走势开关用例；4 项原有跳过，SQLite）。
- `check-django-production-boundary`：无违规。
- 相关前端断言测试 27 个文件，HEAD 与基线 `02e5bbc6` 对照：均 122 通过 / 7 失败，失败项相同，均为原有失败。

## 独立反审

Opus 新上下文只读审查两轮：首轮无阻断，3 项应修（品类详情上期口径、汇总走势对所有调用方生效、缺开发记录）及 8 项建议；修复后增量复审结论可合并，新发现“切换维度整页重读”已于 `15128347` 修复，并经 Opus 主代理核对。

发布守卫：新路由不需要加入 `tools/worker-local-release.mjs` 的 `salesDjangoSourceChecks`（白名单式断言，不拒绝清单外路由；现有 `analysis-options`、`data-health` 亦不在清单内）。

## 发布范围与已知限制

- 前端 Worker + Django 均有变化，无 migration；上线需两者都发布。
- 对比线颜色变量 `--ui-chart-compare`/`--sales-detail-compare` 未定义，按兜底色显示，暗色模式不适配。
- 品类详情店铺走势覆盖整个本期，最多 50 家 × 366 点，长周期响应约 1MB（未超网关上限）。
- BI 类目表“本期走势”实际为本期最后 30 天。
