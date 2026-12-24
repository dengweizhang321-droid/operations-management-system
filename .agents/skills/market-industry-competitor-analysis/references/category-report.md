# 品类专项分析报告

先读同目录的 `market-report-caliber.md`（市场类报告共用的取数口径），本文只写这份报告特有的部分。

## 要回答的问题

读的人想知道这个品类：

- 市场有多大，这段时间在涨还是在跌，哪几个月起落；
- 钱集中在哪些细分、哪些价格带，结构在怎么变；
- 谁在主导：集中度多高，头部品牌各占多少，每个上榜 SKU 平均能做多少；
- 卖得最好的是哪些单品，最近有哪些新进入者；
- 我们在里面是什么位置，离头部差多少，哪里有空位。

最后落到几条判断和可做的事，每条都能指回某个数。

## 必须覆盖的数

- 区间市场规模及环比、同比（同比照共用口径取），区间上榜品牌数（区间去重），自有份额。
- 逐月：规模、环比、加权均价、上榜 SKU 数与品牌数。
- 细分：各细分的规模、份额、均价、SKU 数、品牌数，以及细分 × 月的走势。
- 价格带：各价格带的 SKU 数占比与销额占比对照，价格带 × 细分。
- 品牌：头部二十个左右品牌的上榜 SKU 数、销额、份额、单 SKU 产出，集中度（CR5 / CR10），品牌 × 月。
- 单品：头部单品、各细分的头部单品、新入场 SKU。
- 我们：自有上榜 SKU 明细、自有份额、与头部品牌的差距；要对照自家经营时加 ERP 发货（照共用口径改名标注）。
- 口径说明：数据来源与估算方式、实际覆盖的区间、自有店范围、跳过了哪些部分及原因。

## 取数与口径要点

- 结构数从 `get_market_overview`、`get_market_brand_analysis`、`get_market_price_band_analysis`、`get_market_top_ranking_items` 取；要再加工就经 `describe_system_datasets` 核对后，通过 `start_pi_dataset_export` + `get_pi_dataset_export`（或 `request_codex_domain_dataset`、`query_system_dataset`、`run_pandas_analysis`）读取 `rows_market_ranking_entries`、`rows_market_master_identities`、`rows_market_sku_gmv_totals`、`rows_market_price_snapshots`、`rows_market_sku_annotations` 等真实系统数据集。
- 新入场：优先用 `get_market_top_ranking_items` / 榜单对比核对新上榜；自己从 `rows_market_ranking_entries` 判时，首次出现日期只表示「在本次取数窗口里第一次出现」，不是有史以来第一次上榜，写结论时照这个意思写。
- 单品与自有上榜明细从 `get_market_top_ranking_items` / `get_market_analysis_records` 或 `rows_market_ranking_entries` 取（必须带类目），按估算销额排序，带商品图与链接。
- 分价格带之前先看价格列的非空率（技能正文第 4 个坑）：整列为空时直接分档会得出「全部落在最低档」的假图。
- 细分标注覆盖不足时跳过细分拆解（见共用口径）。

## 做不到时怎么说

- 没有同期数据：写「无同期数据」，不填 0，不出同比。
- 细分标注覆盖不足：不做细分拆解，写明覆盖率与去哪里补标注。
- 工具实际覆盖的区间比请求的窄：照实际区间写，并说明少了哪一段、为什么（如当月不完整）。
- 某个数查空或对不上：先回头核参数（类目名放错位置、该传 `segment` 的传成了类目、区间写错），仍然为空就写「未取到」并说明查了什么，不编一个听起来合理的解释。
