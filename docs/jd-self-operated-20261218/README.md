# 京东自营入仓监控（2026-12-18）

位置：库存管理 → 京东入仓监控 → 自营入仓。来源为商智“供应链库存-商品明细日报表”全部纵版，口径见[业务口径](../规范/业务口径.md)。

## 实现边界

- 沿用京东物流来源表，独立 `source_kind=self_operated` 和 `jd-selfop-*` 范围；POP 的事业部、仓库、批次、对照和提醒均排除该来源。无新表、无迁移。
- 入口 `/api/inventory/jd-self-operated`：`monitor`、`trend`、`batches` 读取，管理员文件导入和补货周期设置。同一数据日整日替换；较早下载的文件不能覆盖较晚的。
- 默认视图为分仓总表：商品为行、仓为列，按中小件（8 仓）和大件（10 仓）分表，指标块和仓库顺序与业务库存通报表一致；点仓名进入单仓监控。
- 支持 RDC 和配送中心粒度。RDC 粒度文件的“配送中心”列为 `None`，以 RDC 为仓。“全国”行只核对合计。
- 尚未接入自动采集（2026-12-18 14:59 初版）；**2026-12-18 16:20 已补齐自动下载导入工作流与配送中心粒度真机核验**：
  - 独立自营账号配置：`config/jd-self-operated-accounts.json`（`jd-self-operated-masitu`，供应商简码 `fssmst`，页头身份 `志高商用自营 / 供应商`，独立 WorkflowVault Chrome Profile 与端口 `9424`，与 4 个 POP 店铺完全隔离，共用全局京东 Chromium 锁串行执行）。
  - 采集入口与协议（`jd-self-operated-direct-v2`，受控浏览器会话内网关直连）：`tools/jd-self-operated-export.ts` 在 `withJdChromiumRunLock` 锁内启动独立 `9424` 无头浏览器并完成受控登录（`ensureJdStoreAuthenticatedSession`），在同源会话内直接调用 `jdsz.jd.com/brand/common/newGetGlobalInfo.ajax` 核验 `partbType=1`、`vendor`、`vendorCode`、`vendorName`，通过 `zhgateway.jd.com` 的 `userType.ajax`、`template/list.ajax`（动态匹配唯一 `全部纵版` 模板 ID）与 `getStockRealTime.ajax` 构造参数后 POST `downloadERPSupplyChainProData.ajax`（仅在 HTTP 200 + `status=0` + 匹配 `taskName` 确认后才推进 `submitted`）；随后直查 `jdsz.jd.com/brand/reportCenter/myReport/getReportList.ajax` 按不可变 `reportId` 轮询直至 `status=2`，校验 `downloadLink` 域名白名单后直接拉取 `.xlsx` 二进制流原子落盘、做 `parseJdSelfOperatedWorkbook` 与全国汇总核对，再 POST 导入 `/api/inventory/jd-self-operated` 并独立回查精确 `batchId`；已落盘的 `downloaded` 清单重试时直接本地 SHA-256 续导，保留原 `collectedAt` 且不重复拉起浏览器。
  - 定时调度：接入 `backend/workflow/autoimport_rules.json` 规则 `jd-self-operated-daily`（链 `jd_self_operated`，`browserGroup: "jd"`，每天北京时间 `08:40` 自动执行，失败每 60 分钟重试至 `23:00`，登录/验证码/凭据被拒/身份不符/任务歧义立即暂停并触发钉钉人工提醒）。
  - 配送中心粒度真机核验：实测下载 `全部纵版-20261217-全部-全部-配送中心-纵版-实时-*.xlsx`（2.39 MiB，3496 源行、497 汇总行、2913 空行、86 有效明细行，覆盖 28 个有数 SKU，全国行 0 差异，缺少列 0 项；文件共出现 162 个配送中心，其中 14 个仓当日有库存/在途/出库）。

## 口径核对

以业务提供的库存通报表（数据日 2026-12-16，RDC 粒度）核对：表内 23 个 SKU 的分仓现货、可用、30天销量、30天周转、7天销量、在途、补货后库存共 1589 个单元格，1581 个一致；其余 8 个均为同一 SKU 的补货后库存，原因是原表第 15、16 行公式误用 `IF(BX="",0)`，漏加在途。
