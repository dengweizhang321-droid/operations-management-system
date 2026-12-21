# 吉客云 9401 残留浏览器：不再复用，关不掉时按进程号结束

状态：开发完成，未合并、未上线。

## 起因

2026-12-21 04:15 起，吉客云专用无头浏览器（端口 9401）停在登录页一直不退出，08:51 那次重试报 `MANUAL_ACTION_LOGIN_REQUIRED`，原因一直没查清。直接来源是当时网店商品自带的浏览器代码，已由 `5b6d022` 删除，并且该提交让 API 会话登录失败时也关闭自己启动的浏览器。

还剩两处会留下或用上残留浏览器：

1. API 会话开始时若专用端口上已有无头浏览器，会直接接管复用（可能停在过期的登录页），而且因为不是本轮启动的，结束时也不关闭。
2. 本轮启动的浏览器收尾时，workflow-vault 关闭失败会被静默忽略，没有兜底。

## 改动

| 项 | 改动 | 位置 |
| --- | --- | --- |
| 1 | 会话开始时发现无头浏览器，先关闭再启动新的；可见窗口仍拒绝接管；关不掉以 `waiting_login` 停下 | `lib/jackyun/vault-chrome-lifecycle.ts` `prepareVaultChrome`，`tools/jackyun-api-export.ts` |
| 2 | 关闭先走 workflow-vault，失败再按它报告的进程号（已核验 profile 和端口）SIGTERM，10 秒后 SIGKILL | `stopVaultChrome`，复用 `lib/jd/orphan-chrome.ts` 的 `terminateChromeProcess` |

所有调用方（每日自动导入、`jackyun-mac-export-verify`）都在吉客云运行锁内，持锁时专用端口上的无头浏览器只可能是遗留的。可视调试模式（`TERUISI_JACKYUN_VISIBLE=1`）行为不变。规则写入[导入与自动化](../规范/导入与自动化.md)。

## 已知边界

吉客云浏览器控制器 CLI（人工检查登录用）用另一把锁目录，它在 5791 空闲时才运行。若它刚以无头模式检查登录、5791 随即领取吉客云任务，这次检查会被关掉，概率很低。

## 检查

- `node --import tsx --test`：新增 `tests/jackyun-vault-chrome-lifecycle.test.ts` 8 项全过；`jackyun-api`、`jackyun-shop-goods-export`、`jackyun-page-selection`、`jackyun-sales-period`、`jackyun-mac-vault` 全过；`jackyun-daily-autoimport-runner` 8 项失败，在未改动的 `3f16914` 上同样 8 项失败，与本次无关。
- `eslint` 改动文件通过；`tsc --noEmit` 改动文件无错误。
- 未做真实浏览器验证。

## 上线影响

改动在 `lib/`、`tools/`：发布时重启 3000 Worker 和空闲的 5791 辅助服务；无后端、迁移、依赖变化。
