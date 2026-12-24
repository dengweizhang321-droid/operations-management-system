---
name: sku-compare-report
description: 要出一份 SKU 对比分析报告（几个京东 SKU 为什么卖得不一样：访客与流量词、转化、调价轨迹、推广投入、退货、询单接待，日 / 周 / 月三档）时用：这份报告要回答什么、必须覆盖哪些数、各表能不能跨 SKU 相加与调价怎么判的取数要点、缺数时怎么写。只问单个 SKU 的一两个数时直接查，不必做成报告。
argument-hint: '[SKU编码…] [时间]'
---

# SKU 对比分析报告

Agent 按需调用 `describe_system_datasets` 核对数据集，并通过 `start_pi_dataset_export` + `get_pi_dataset_export`（或 `request_codex_dataset` / `request_codex_erp_dataset` / `request_codex_domain_dataset`、`run_pandas_analysis`）读取数据。只查场景仅用可见查询工具，说明缺口，不导出、不跑代码、不生成文件。

一个数能不能跨 SKU 相加、比率怎么算，拿不准就调 `search_system_knowledge`（或 `describe_system_datasets`）核对口径，与本文冲突时以系统口径为准。版式（章节顺序、卡片、图表、sheet）由你按读者需要定，本技能只管内容与口径。

## 要回答的问题

读的人通常拿着几个同价位、同系列的 SKU，想知道：

- 它们的销量差多少，差在哪一环：访客（从哪些搜索词来、排第几）、转化、价格，还是推广投入；
- 各自的价格是怎么走的：哪些是正式调价，哪些只是平台券或大促的临时低价；
- 退货率谁高，同样上市时长下比是不是也高；
- 询单接待与询单转化有没有差别，是不是在爬坡；
- 该加码哪个、该调整哪个，凭什么。

结论按「销量差距拆解 → 价格与选择 → 调价轨迹 → 退货 → 询单 → 建议」的逻辑讲清楚即可，呈现顺序你定。

## 必须覆盖的数

- 汇总对比（一行一个 SKU）：区间销量、销售额、访客、成交客户、转化率、UV 价值、成交均价、推广花费与 ROI、退货率、询单转化率。
- 日维度访客与正式调价点；销量与销售额的日 / 周 / 月三档（挑一档为主，其余给明细）。
- 推广：各 SKU 的花费、ROI、CPC（用户说要「对外版、不带推广」就整块去掉）。
- 转化率与 UV 价值的走势（主看对比最关键的两个 SKU，其余进明细）。
- 退货：累计退货率，以及同成熟期的对比（按发货月归属）。
- 询单：客服接待人数、促成下单人数、询单转化率的对比与爬坡走势。
- 流量词：各 SKU 在哪些搜索词上有排名、最好名次、带来多少曝光与点击。
- 月度明细（按 SKU 分组）。
- 口径说明：区间、店铺范围、各比率算法、调价判定规则、缺了哪些数据。

## 取数与口径要点

- 先确认对比哪几个 SKU、各自的业务名称；用户没给名称就用商品主数据里的型号，并在报告里注明。京东 SKU 对应哪个内部货品编号，唯一依据是 `lookup_erp_goods_by_jd_sku`（结合 `get_netshop_sku_attributes`）返回的精确 ERP 映射，未绑定就说未绑定，不推断。
- 用户没给区间：默认最近 6 个完整自然月（不含当月）；某个 SKU 上市不足 6 个月就从它首次成交那天算起，并写明。
- 访客、成交、转化用 `get_netshop_performance` / `get_netshop_page_data` / `get_netshop_product_detail`（或导出 `rows_netshop_rows` 的 `dataset="sku_daily"`）：`uv`、`buyers` 是按人去重的，跨 SKU 相加会高估（同一人看了同一 SPU 下的几个 SKU 会被重复计），只能逐 SKU 用；`sales`、`qty`、`orders` 与加购、曝光、点击可加。负值冲销行不要过滤。
- 流量词用 `get_jd_sku_keyword_ranks`，要明细经 `describe_system_datasets` 核对后导出 `rows_netshop_rows`（`dataset="sku_keyword_rank"`）。它回答「同价位两个 SKU 访客差几倍，差在哪」最直接：
  - 排名 `rank_value` 不能求平均：没上榜的词根本不在表里，跨日跨词平均会系统性虚高且不报错。只有三种用法成立：单个 SKU × 词按日期看走势；取最小值并写明是「最好名次」；数排进前 N 的词有几个（先用 `rank_max` 筛）。`rank_value` 为空的行排序前先剔掉，当成 0 会排到最前。
  - `search_users_mid` 是区间中值估算、又是去重人数，跨词相加没有意义，只能比大小、排序。
  - `exposure_people`、`click_people`、`buyers` 是每日去重人数，跨日跨词相加是人次；`ctr`、`conv_rate` 跨行聚合先求和再相除。
  - 它只含有排名的自有 SKU，与整店搜索词不是同一个盘子，同一个词两边的数不相等，更不能相减。它没有环比列，环比自己按日期算。
- 推广花费用 `get_netshop_promotion_insights` / `get_jd_promotion_diagnostic`（或导出 `rows_netshop_promotion_product_daily` / `rows_netshop_rows` 的 `promotion_daily`），按跟单 SKU 关联；比率先求和再相除，口径细节见技能 `promotion-diagnosis` 及其 `references/promo-roi-report.md`。
- 退货与实际成交价用 `get_sales_analysis_records` / `request_codex_erp_dataset`（或 `rows_sales_order_lines`）：退货行的数量、金额、成本按负向扣减，直接求和就是净额；总发货 = 正常销售与换货发出的合计，退货率的分母恒为总发货。它按内部货品编号 `product_code` 记账、以发货日期归属，所以同成熟期对比按发货月归属。保持页面默认口径。
- 询单接待与促成用 `get_jd_cs_manager` / `get_customer_service_conversations`（促成金额与归因修正后的业绩以权威汇总为准）；要按 SKU 拆接待量、画爬坡可导出会话明细数据集，但不拿它再算一遍同名指标。口径见技能 `cs-inquiry-conversion`。
- 调价判定：只有连续多日以新价成交才算正式调价；单日或零星的低价是平台优惠券或大促，不算调价，呈现时与正式调价区分开。价格阶梯起点 = 首次成交日，终点 = 在售的取数据末日、已下柜的取末次成交日。`get_netshop_product_detail` / `get_netshop_sku_attributes` 能看到系统记录的调价或当前观察价，但主数据导入时刻不是生效日，不能拿来做「调价当天销量变化」的日级判断。
- 对比的是同一店铺/范围的 SKU：网店、流量词、推广、ERP 与客服均须锁定同一筛选范围。
- 每一张一行一个 SKU 的表若需附商品图与商详链接：通过 `get_netshop_sku_attributes` / `get_netshop_product_detail` 按 SKU 编码取图与链接 URL 元数据，左连进来，缺图的行留着不删；按日 / 周 / 月的时间序列表不用。

## 做不到时怎么说

- 某个 SKU 上市不足区间：从首次成交算起，并在对比时注明各自的覆盖天数，不拿不等长的窗口直接比总量。
- 退货的某些发货月还没「成熟」（退货窗口没走完）：标注未成熟，不和成熟月直接比。
- 取不到客服数据：询单部分写「缺客服数据」，不编。
- 某 SKU 没有推广：写「本期无推广花费」，ROI 写「—」，不写 0。
- SKU 在 ERP 侧没绑定货品编号：退货与成交价那部分写「网店 SKU 映射未绑定」，不拿相近的货品顶替。
