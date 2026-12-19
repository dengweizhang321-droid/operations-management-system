# 市场 SKU 标注第一批：分类继承、当日主图、停止重复待审

状态：2026-12-19 用户授权开发并确认 4 项决定；2026-12-20 授权合并。未上线，未写入任何业务数据；上线结果以 `MAC-PUBLISHED.json` 回执为准。

## 原因

- 每日榜单文件没有细分品类，导入也不继承已确认的分类。12 月 1–18 日 7 个类目 8,240 个 SKU 中有 8,228 个未分类。
- 补图只处理“从没有过图”的 SKU，旧接口 `getImageURL.ajax` 自 12-14 起返回 -402。
- 自动识别每天把未处理的待审整批复制一次，12-19 一天新建 30,019 条。

## 改动

规则见[导入与自动化](../规范/导入与自动化.md)和[前端与性能](../规范/前端与性能.md)。

- `backend/market/classification.py`（新增）：继承查询、历史补齐与撤回。取值以榜单行上最近的非空分类为准，因为批量入库和主数据页都会同步改写该商品的全部榜单行；标注表只作后备。
- `backend/market/import_service.py`：导入时继承；同一天重新导入时保留已有分类和后补的主图；后补的主图不影响重复文件判断；同一图片换地址不清除确认价。
- `backend/market/images.py`：`apply_ranking_images` 按导入批次写当天主图；图片缓存完成后按内容判断是否换图。
- `backend/market/annotation_planning.py`、`system_kpis.py`：不再重复生成待审，已知结果仍写到新月份快照，待标注统计同步。
- `backend/market/annotation_cleanup.py`（新增）：隐藏重复待审与恢复。复用既有 `superseded` 状态，行上保留批次号和原状态。
- `tools/autoimport/jd-market-runner.ts`、`lib/market/jd-image-fill.ts`：每导入一天就写当天主图，不再调用失效接口；覆盖率低于 80% 时来源显示 `JD_MARKET_IMAGES_LOW`。
- `tools/market-review-maintenance.ts`（新增）：补齐、去重、撤回和恢复的入口，默认只预演。

没有改数据库结构。旧的 n8n 榜单入口 `runJdMarketDailyPlan` 未改，仍走原补图逻辑；每日任务不使用它。

## 检查

- 市场后端测试：新增 9 项通过；原有 357 项没有新增失败（原本有 11 项因本机临时目录是链接、缺少历史提交等原因失败）。
- 工作流后端测试与改动前失败项一致。
- 在一次性的独立 PostgreSQL 17 上跑过新增测试，并用 14 万条待审、27 万条榜单行试过规模：隐藏 5,000 条约 1.5 秒，补齐 5,000 条约 0.4 秒。
- 前端相关 48 项测试：47 项通过，`JD market store key resolves only to the controlled Profile 3 identity` 在原代码上就失败。改动文件没有类型或 ESLint 错误。

## 未确认

- `productRank.ajax` 的请求里能否认出类目和日期，未用真实页面验证。认不出时当天主图留空并提示 `JD_MARKET_IMAGES_LOW`，不会错配。
- 主图变多后首日最多约 1,400 次识别。

## 上线后的数据写入（各需单独授权）

1. 历史补齐：`npx tsx tools/market-review-maintenance.ts backfill --start 2026-09-01 --end 2026-12-31`，核对后加 `--apply`。
2. 隐藏重复待审：`npx tsx tools/market-review-maintenance.ts dedupe --category <三级类目>`，核对后加 `--apply`。

顺序：先上线再补齐，否则次日导入的新行仍是空白。回执写入 `outputs/market-review-maintenance/`，撤回与恢复用法见工具文件开头。

只读预演（榜单截至 2026-12-18）：9–12 月可补 30,115 条、7,221 个商品，12 月未分类销售额占比由约 100% 降到 19%；505,819 条待审去重后保留 31,510 条，没有发现人工改过的记录。执行前须重新预演。

## 发布就绪说明

- 已发布提交：`ea83e95`（2026-12-20 01:29:02）。目标：`216468b`（本任务 `fefafc1` 与已发布提交的合并）及本说明提交，中间没有其他任务的提交。
- 范围：网页 `app/`、`lib/`，后端 `backend/market/` 与 `backend/workflow/autoimport.py`，`tools/` 下 2 个文件（新增 1 个），另有测试和文档。没有删除或改名的文件。
- 动作：重启全部 Django 服务、已启用的钉钉服务、3000 网页和 5791 自动导入辅助服务（需空闲）。无迁移、无依赖变化。
- 合并后检查：Django 系统检查和迁移检查通过；市场后端测试没有新增失败；相关前端测试 36 项通过；改动文件没有类型或 ESLint 错误；生产构建成功。
- 上线后立即生效的行为：新导入的榜单继承分类；每日主图写入当天；不再重复生成待审。首次导入后新图变多，识别次数最多约 1,400 次。历史补齐和隐藏重复待审不会自动执行。
