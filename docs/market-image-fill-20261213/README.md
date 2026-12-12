# 市场补图改用新版榜单页（2026-12-13）

状态：已合并到 `main`；上线以 `MAC-PUBLISHED.json` 回执为准。未用真实京东页面验证。

## 原因

- 京东 2026-09-15 更新商智后，旧页面 `industry-product-rank-temp.html` 失效。榜单下载当时已迁到 `industry-top.html`，补图仍打开旧页面。
- 2026-12-11 补图被转到 `noPageAuth.html?menuCode=industryProductRank`（无页面权限），2026-12-12 等待旧页面容器超时。
- `market_image_cache` 最后一次新增在 2026-09-14；审计日志中没有任何 `fill_market_missing_images`，说明自动补图从未成功写入。
- 截至 2026-12-12 有 8,237 个 SKU 没有任何主图，因此不会进入 AI 标注。

## 改动

- `lib/market/jd-image-fill.ts`：补图留在调用方已登录、已核验店铺的新版榜单页。先用页面自身接口返回的图片（只认明确的 SKU 字段和京东主图地址），其余再调用原有的 `getImageURL.ajax`。接口中途失败时保留已取得的图片并记录错误。
- 单轮 SKU 上限 5,000 → 10,000：候选顺序固定，较低上限可能使后面的 SKU 一直轮不到。时限仍为 14 分钟。
- 结果新增 `source`：两种来源的数量、接口错误、页面接口的地址与字段名。不含接口数据、账号或请求头。
- `tools/jd-market-ranking-daily.ts`：首次导航前安装被动记录；页面地址常量移到共用模块。

补图仍为尽力而为，失败不影响榜单导入。

## 未确认

- `getImageURL.ajax` 在新版页面能否直接调用、新版页面接口是否带图片，均未实测。2026-12-13 00:02 经用户同意尝试登录商智一次，未建立会话，没有继续重试。
- 第一次真实运行后看 `[autoimport] finished … jd-market` 日志中的 `imageFill.result.source`，即可判断哪条来源有效，或下一步应接哪个接口。

## 上线后的影响

- 图片补齐后，AI 标注在下一次榜单导入并完成图片缓存后自动创建任务，会对新得到图片的 SKU 调用视觉模型，首次最多约 8,200 个，产生模型费用。

## 检查

- 相关测试 78 项：76 通过，1 项跳过；`JD market store key resolves only to the controlled Profile 3 identity` 失败，原因是测试仍写 Windows 店铺配置，`main` 上同样失败。
- 改动文件没有 TypeScript 或 ESLint 错误。

## 发布就绪说明

相对已发布提交 121870d，只含本任务的提交；没有迁移、依赖变化，也没有删除或改名的文件。发布会重启前端 Worker 和 5791 辅助服务，Django 不重启。
