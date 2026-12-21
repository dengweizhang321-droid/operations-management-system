# 京东残留浏览器占住端口：流水下载取消、强制结束与锁内回收

状态：2026-12-21 用户授权合并，`fd666d4` 已推送到 `origin/main`；未上线，上线须另行授权。

## 起因

2026-12-21 京东亿用（`jd-yiyong-director`，端口 9403）入仓流水 08:50、09:51 两次都把 CSV 完整下载（4,118 行，与查询总数一致），但收尾报 `JD_LOGISTICS_BROWSER_CLEANUP_FAILED`，已校验的文件被丢弃。09:51 启动的无头 Chrome 之后一直不退出，同店入仓、商品（7 个来源）、推广每小时重试都在几秒内报 `*_BROWSER_NOT_OWNED`、`*_BROWSER_BUSY`、`*_CHROME_PORT_BUSY`。13:00 前后按用户指示结束该进程（SIGTERM 即退出）。

用 CDP 只读查看那个 Chrome：流水页和 `chrome://downloads/` 都还开着；下载列表里有一份页面自己发起的流水下载（`s3-ipv6.cn-north-1.jdcloud-oss.com/.../stock_flow_...`，2.1 MB）停在 0 B。推断：浏览器有下载未完成时不响应 `Browser.close`；程序 10 秒后判失败并关掉直连代理，那份下载就永远挂着。该机制未在 Chrome 源码中证实。12-20 前流水超过 1 万行不给附件，所以以前没出现。

## 改动

| 项 | 改动 | 位置 |
| --- | --- | --- |
| 1 | 流水附件由 Node 直接下载；页面自己发起的浏览器下载记录后立即取消 | `tools/jd-logistics-export.ts` `flowDownloadWatch` |
| 2 | 收尾时正常关闭失败，按启动时的进程号 SIGTERM，10 秒不退出再 SIGKILL；端口释放后才关直连代理 | `tools/jd-logistics-export.ts` `exportJdLogistics`、`lib/jd/orphan-chrome.ts` |
| 3 | 只需强制结束就能关掉时，已校验的文件照常交回入库；强制结束也失败才报清理失败（`browserClosed: true` 契约不变） | 同上 |
| 4 | 进入京东全局 Chromium 锁后，先回收上一轮遗留的无头 Chrome（精确匹配店铺 profile 目录和端口），只在 Mac 运行副本执行 | `lib/jd/chromium-run-lock.ts`、`lib/jd/orphan-chrome.ts` |

规则写入[导入与自动化](../规范/导入与自动化.md)。

第 3 项没有改成“清理失败也入库”：入仓清单要求 `browserClosed: true`，通知前也复核这一点。强制结束基本都能成功，所以实际效果相同，契约不用放宽。

## 未覆盖

- 吉客云 9401 在 12-21 04:15 也留下过孤儿 Chrome，它用自己的锁，本次未处理。
- 商品、推广等其他京东工具收尾时没有加强制结束；它们留下的残留会在下一次持锁时被第 4 项回收，最多影响一次。

## 检查

- `node --import tsx --test`（京东锁、入仓导出、流水闭合、浏览器模式、直连线路、市场图片等 11 个文件）：本分支 203 项，192 通过、11 失败；同一组文件在未改动的 `origin/main`（653d7a6）上 193 项，182 通过、同样 11 项失败（`jd-browser-mode` 源码检查 1 项、入仓闭合/崩溃检查点 10 项），均与本次无关。新增 10 项全部通过。
- `eslint` 改动文件：通过。
- `tsc --noEmit`：全项目有既有错误，改动文件无错误。
- 未做真实浏览器或业务验证，按规范由上线后的真实任务检验。

## 上线影响

改动在 `lib/`、`tools/`，发布时重启 3000 Worker 和空闲的 5791 辅助服务；无后端、迁移、依赖变化。

## 发布就绪说明（2026-12-21 合并时写，只读）

- 已发布提交：`653d7a6`（`MAC-PUBLISHED.json`，2026-12-21 10:53，`deployed_and_ready`）。
- 目标：`origin/main` 上包含 `fd666d4` 的最新提交（本说明所在的纯文档提交紧随其后）。两者之间只有本任务的提交，没有其他人的改动。
- 文件差异：`lib/jd/chromium-run-lock.ts`（改）、`lib/jd/orphan-chrome.ts`（新）、`tools/jd-logistics-export.ts`（改）；`tests/` 3 个、`docs/` 2 个只同步。
- 按发布脚本归类：`lib/` 计前端和辅助工具，`tools/` 计辅助工具。将重启 3000 Worker，5791 空闲时重启辅助服务（5791 正忙则发布退出码 2，未同步任何文件，可稍后重试）。无后端、迁移、npm 或 Python 依赖变化。
- 删除或改名的文件：无。
- 本机外层仓库本地 `main` 仍在 `653d7a6`，未前移。
