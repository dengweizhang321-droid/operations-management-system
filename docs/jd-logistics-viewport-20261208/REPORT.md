# 京东物流导出页面桌面视口修复（2026-12-08）

状态：开发候选，未合并、未准备制品、未发布。分支 `codex/jd-logistics-viewport-20261208`，基于 `origin/main` `e19a443b`。

## 现象

- 2026-12-08 京东物流每日任务 `jd-logistics-daily`（逻辑运行 ID `e85f22eb-2222-4e28-8bbf-56e921af5fdc`）4 个来源中，`flow`、`shop_products`、`realtime_inventory` 均成功导入并验真，仅第 4 个来源 `inventory_snapshot`（目标日期 `2026-12-07`，周一）连续失败，耗尽当日 6 次尝试上限（`3/4 项验真`、`6/6`）。
- 第 2~6 轮（09:56 ~ 14:01）中，`inventory_snapshot` 均已进入 `https://jh.jdl.com/#/OfflineInventorySmall`、完成事业部与筛选范围校验并拿到 `listPageDetail` 响应（908 行），在 `export-manifest.json` 写入 `stage: "submitting"` 后精准耗时约 32.5–32.8 秒失败，后端错误归类为 `JD_LOGISTICS_EXPORT_CONTROL_FAILED_NO_REQUEST`，京东下载中心 5 轮均无新增库存快照任务。

## 根因（真机只读复现确认）

- 经用户确认后，使用 `jd-yiyong-director` 专用 Chromium（全局锁内、阻断 `**/exportDetail*`、不点击最终导出）只读复现京慧「库存快照监控 → 下载报表 → 按周期导出」弹窗。
- 无头 Chromium 默认视口为 `800×600`。在该宽度下，京慧外层左侧固定侧边栏 `<aside class="newhome-sidebar">` 遮挡了业务 iframe 内双月日历左面板的第一列（星期一：7、14、21、28 号），导致点击 `2026-12-07` 时 Playwright 持续报 `<img class="newhome-sidebar__arrow">` `intercepts pointer events`，30 秒超时后被 `settleLogisticsExportSubmission` 归类为 `JD_LOGISTICS_EXPORT_CONTROL_FAILED_NO_REQUEST`。
- 12 月 4 日~7 日采集的目标日为周四至周日（未落在第一列），因此均通过；12 月 8 日采集周一 `12-07` 首次命中遮挡。
- 在同一页面将视口设为 `1920×1080` 后只读复验：双月日历完整居中无遮挡，`2026-12-07` 两次点击均成功并精确读回起止日期，`导出` 按钮 `trial: true` 检查通过。

## 改动

1. `tools/jd-logistics-export.ts`：导出 `jdLogisticsViewport = { width: 1920, height: 1080 } as const`（对齐 `tools/jd-customer-service-n8n-pipeline.ts` 既有桌面视口），在 `exportJdLogistics` 创建 `page` 后立即执行 `await page.setViewportSize(jdLogisticsViewport)`。不改变锁、manifest、错误分类、跨店隔离或重试规则。
2. `tests/jd-logistics-date-picker.test.ts`：新增本地离线真实 DOM 回归测试，复现 `800×600` 下 `newhome-sidebar` 拦截星期一 7 号指针事件（`dayClicks === 0`），并验证切换到 `jdLogisticsViewport` 后 `visibleRangeDates` 正常选定并读回 `2026-12-07`。
3. `tests/jd-logistics-export.test.ts`：断言 `jdLogisticsViewport` 为 `1920×1080` 且 `exportJdLogistics` 在 `context.newPage()` 后调用 `page.setViewportSize(jdLogisticsViewport)`。

## 检查与审查

- `node --import tsx --test tests/jd-logistics-date-picker.test.ts tests/jd-logistics-export.test.ts tests/jd-logistics-helper-bundle-contract.test.ts`：42/42 通过。
- `node tools/build-worker-helper.mjs`（输出至临时目录）：通过，helper 打包闭包无新增 `import.meta` 或外部依赖。
- `eslint tools/jd-logistics-export.ts tests/jd-logistics-export.test.ts`：0 错 0 警（`tests/jd-logistics-date-picker.test.ts` 仅原有 L43–44 有既有 `no-explicit-any`）。
- `tsc --noEmit -p tsconfig.json`：改动文件零报错。
- 独立只读审查（新上下文，受客户端工具限制未切换至映射表中的外部模型 ID）：首轮指出回归夹具几何细节，加固后复审结论 **PASS**。

## 变更范围与未执行项

- 变更仅涉及 Worker/helper 自动化脚本与测试（无 Django/migration/依赖/配置变更），合并后仅需按 Worker 路径准备制品并在另行取得上线授权后通过 `tools/publish-latest-main.mjs` 发布。
- 尚未合并至 `main`、尚未推送、尚未准备生产制品、尚未上线、尚未补采 `2026-12-07` 库存快照。
