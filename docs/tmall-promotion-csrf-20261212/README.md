# 推广直连使用登录后的最新 csrfId（2026-12-12）

状态：已合并到 `main`；上线以 `MAC-PUBLISHED.json` 回执为准。

## 现象与原因

- 2026-12-12 11:00 `tmall-yijiu-daily` 推广日报建报表返回 HTTP 403，活动清单停在 `report_submitting`，商品主数据随后被跳过。
- 更正：下文「会话已过期」不准确，登录状态很可能是程序误判错店后清空的，见 `docs/tmall-identity-reset-20261212/README.md`。
- 页面时间线：11:00:09 打开下载列表时会话已过期并转入登录，11:00:17 重新登录后回到下载列表。原代码只保留第一次捕获的 `csrfId`，提交时很可能用了登录前的值。请求内容没有留存，此为推断。
- 平台只读核对该报表不存在（absent）；经用户授权，用 `tools/tmall-direct-promotion-admin.ts --action resolve-submitting` 恢复为 `planned`。

## 改动

- `tools/tmall-direct-promotion-export.ts`：捕获到新标识即替换旧值；出现登录跳转时清空；登录后没有新请求时重进下载页一次，仍没有则在提交前报错停止。
- `docs/规范/导入与自动化.md`：补充规则。

## 检查

- `tests/tmall-yijiu-direct-pm.test.ts` 新增 4 项并通过。天猫、推广相关测试与未改动的 `main`（138a399）对照，原有 13 项失败名称一致，没有新增。
- eslint 通过；`tsc --noEmit` 错误数与 `main` 相同（256 处，其中改动文件原有 2 处），没有新增。
- 未用真实店铺验证会话过期场景。
