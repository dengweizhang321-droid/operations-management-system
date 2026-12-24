# 推广 ROI 复盘报告

Agent 按需调用 `describe_system_datasets` 核对数据集，并通过 `start_pi_dataset_export` + `get_pi_dataset_export`（或 `request_codex_dataset`、`run_pandas_analysis`）读取数据。只查场景仅用可见查询工具，说明缺口，不导出或生成文件。

一个数能不能相加、比率怎么算，拿不准就调 `search_system_knowledge`（或 `describe_system_datasets`）核对口径，与本文冲突时以系统口径为准。本报告只读：不调任何改出价、预算、开关的写操作。

## 要回答的问题

读的人想知道这段时间：

- 推广花了多少、换回多少成交、值不值，比上期好还是差；
- 钱花在哪些计划、单元、商品上，哪些效率高、哪些在烧钱；
- 哪些计划只花钱不出单；
- 用户搜的哪些词在带单、哪些词烧钱不出单，智能投放占多大比重；
- 成交里直接与间接各占多少，结构在怎么变；
- 推广成交和实际发货在量级上是什么关系；
- 下一步：哪些加投、哪些观察、哪些收缩，各自凭什么。

## 必须覆盖的数

- 总览：花费、推广成交额、ROI、CPC、点击率、推广成交额占比，各带环比并写明基期区间。
- 走势：按日或按周的花费与 ROI，点出花费最高与 ROI 最低的几天。
- 计划与单元：花费、成交额、ROI、CPC、CPA、点击率排行；单列「只花钱没成交」的计划（花费大于 0、成交额为 0）。
- 跟单 SKU：花费靠前的 SKU 的 ROI、CPC、CPA，以及它们的自然表现（销售额、搜索曝光与点击）。
- 搜索词：带单的词、烧钱不出单的词，智能投放（无具体买词）那一桶的花费占比。
- 直接 / 间接：直接成交额、间接成交额、间接占比走势。
- 与 ERP 发货对照：同期 ERP 发货额与推广成交额并列看量级（只并列、不相减）。
- 建议：加投 / 观察 / 收缩三档，每条附支撑它的数。
- 口径说明：数据来源、区间与环比区间、各比率的算法、冲销行的处理、缺了哪些数据。

## 取数与口径要点

- 用户没给区间：默认最近 1 个完整自然月（不含当月），环比取等长的上一个自然月。全报告只用这一对区间。
- 同一笔推广费有两个来源：这份报告的总花费与 ROI 只取一个来源。要计划 / 单元 / 跟单 SKU 明细与按店拆，用推广分析页同口径的 `get_netshop_promotion_insights` / `get_netshop_promotion_object_detail`（或系统数据集 `rows_netshop_promotion_product_daily` / `rows_netshop_promotion_shop_daily` / `rows_netshop_rows` 的 `promotion_daily`）；只看京东单店 1–31 天深入诊断与关键词明细时可用 `get_jd_promotion_diagnostic`。两个来源不相加，成交额也不互相校验。
- `shop` 传完整店名（拿不准先 `get_operating_settings_summary` / `get_netshop_insights_context` 核对）；不传就是全部可见店铺，并自动排除不在网店分析里显示的店。
- 比率一律先求和再相除，绝不对比率列取平均：花费 = Σ`spend`；推广成交额 = Σ`total_amount`；ROI = Σ`total_amount` ÷ Σ`spend`；CPC = Σ`spend` ÷ Σ`clicks`；点击率 = Σ`clicks` ÷ Σ`impressions`；点击转化率 = Σ`total_orders` ÷ Σ`clicks`；CPA = Σ`spend` ÷ Σ`total_orders`。
- 推广日表（`rows_netshop_promotion_product_daily` / `rows_netshop_rows`）里负向异常冲销行是有效数据，不要过滤：它只把成交额冲成负数，花费、点击、展现都是 0。按计划分组时若出现花费为 0、成交额为负的冲销行，保留并在口径说明里点一句。
- 间接成交额 = `total_amount` − `direct_amount`，不直接用 `indirect_amount` 列；`total_orders` / `total_amount` 已经是直接加间接的合计，别再加一遍。
- 搜索词维度用 `get_jd_promotion_diagnostic`（`mode="table"`, `tableKey="searchTerms"` / `"keywords"`）或经 `describe_system_datasets` 导出 `rows_netshop_rows`（`dataset="promotion_keyword_daily"`），店铺参数与主口径传同一个值。它与计划维度明细是同一笔京准通花费的不同视角，任何情况下都不相加；全店花费与 ROI 以主口径为准，也不拿一张表的花费去除另一张表的成交额。
- 京准通关键词明细（`promotion_keyword_daily`）里 `keyword` 为 `-` 的行是智能投放（没有具体买词），通常是花费的大头：按买词分组时绝不能当脏数据丢掉，单独成一行讲。要按用户真实搜的词看用 `search_term`，它也有 `-` 桶（无搜索词归因的花费，推荐位等非搜索流量），同样单独成桶；要拆「搜索 vs 非搜索」就在搜索词表里按这个 `-` 桶拆，别用两张表的花费相减。
- 数据集导出没有率值列时按上面的公式自己算；`get_jd_promotion_diagnostic` 返回的率值是 0~1 的比值。数据量大（一个月十几万行），先按周取，或按 `plan`、`follow_sku`、`keyword_type` 收窄。系统里的搜索词数据只收京准通「自定义报表」那一版，不要拿别的版式来对齐。
- 关键词粒度的推广数据有起始日期（京准通直连从 2026-08-05 起才有），同比窗口覆盖不到时明说覆盖到哪一天、为什么，不拿低粒度数据硬凑同比。
- 推广成交额占比 = Σ推广成交额 ÷ 这批跟单 SKU 在 `rows_netshop_rows`（`dataset="sku_daily"`）里的 Σ销售额：先取推广表的跟单 SKU 去重集合，再查询同批 SKU 的商智日销。`sku_daily` 的访客数、成交客户数是去重人数，跨 SKU 相加会高估；负值冲销行不要过滤。
- 与实际成交对照用数据集 `rows_sales_order_lines`（配合 `get_sales_summary` / `get_sales_shop_detail`，保持页面默认口径）。推广成交额是平台归因口径（含间接成交、有归因窗口、按下单归属），ERP 是发货口径：两者只能并列看量级与趋势，绝不能相减去算「自然流量成交额」，这句要写进报告。
- 要结合企业购（B 端）看时，用 `rows_netshop_rows`（`dataset="trade_overview"`）或 `get_netshop_performance` 的企业购指标；`b2b_users` 是去重人数，跨日、跨店不能相加。
- 做某个事业部的复盘：推广表、商智日表与 `rows_sales_order_lines` 都锁定同一套事业部店铺范围，否则 ROI 的分子分母来自两批店。
- 天猫万相台的行只有「日期 × 主体」，没有计划、单元、跟单 SKU：多店一起看时按店分开讲，不要把空计划名混成一个大行当作一个计划。
- 跟单 SKU 效率表是一行一个 SKU，可附商品元数据与商详链接：通过 `get_netshop_sku_attributes` / `get_netshop_product_detail` 按 SKU 编码取图与链接元数据，左连进来，缺图留着；万相台的行没有 SKU，取不到图，表注说明一句，别拿别的列硬凑编码。

## 做不到时怎么说

- 基期没有数据：写「无同期数据」，不填 0（0% 读起来像「持平」）；卡片与表头上的「环比 / 同比」字样要与真实算法一致。
- 取不到数或数对不上：先回头核各数据集在 `describe_system_datasets` 中的店铺参数名与真实店名；没查清的原因写「未查明」，不要编一个听起来合理的解释。
- 关键词粒度覆盖不到同比窗口：只出能覆盖的部分，写明覆盖窗口，并给替代对比（如环比）。
- 某个店只有万相台汇总行：那部分只讲总量，不出计划与 SKU 明细，并说明原因。
