# 市场类报告的共用取数口径

品类专项分析报告与竞品动态跟踪报告都先读这一份。

Agent 按需调用 `describe_system_datasets` 核对数据集，并通过 `start_pi_dataset_export` + `get_pi_dataset_export`（或 `request_codex_domain_dataset`、`run_pandas_analysis`）读取数据。只查场景仅用可见查询工具，说明缺口，不导出或生成文件。

一个数叫什么、能不能相加、能不能跨期平均，拿不准就调 `search_system_knowledge`（或 `describe_system_datasets`）核对口径，与本文冲突时以系统口径为准。

## 时间

- 用户没给区间：默认取最近 6 个完整自然月，不含当月（当月没走完，跟整月比会得出「腰斩」的假结论）。用户给了就一字不改照用。
- 整份报告只用这一个区间：正文、每张表和图、文件名、标题、口径说明都一致。
- 不传时间不等于取全部：榜单类工具会回落到「最新一期」，常常只是一天的日榜。
- 工具返回的 `period_used` 是实际用到的周期，可能比请求的窄（按月只收被完整覆盖的整月）；口径说明照实际的写。

## 结构数（大盘、品牌、细分、价格带）

- 优先用 `get_market_overview`、`get_market_brand_analysis`、`get_market_price_band_analysis`、`get_market_top_ranking_items`（与市场分析页逐值一致）。
- 它已经算好的数直接用返回值：集中度、区间品牌数、均价、市场份额、区间同比。自己另算出一个不一样的数时必须改名、写明算法差别，不许还叫同一个名字；同一个指标在一份报告里只出现一个值。
- 要自己画图、拼表、与 ERP 对照，优先用 `get_market_overview`、`get_market_brand_analysis`、`get_market_price_band_analysis`、`get_market_analysis_records` 的月度/区间结果，或经 `describe_system_datasets` + `start_pi_dataset_export` / `get_pi_dataset_export`（或 `query_system_dataset`、`request_codex_domain_dataset`）读取 `rows_market_ranking_entries`、`rows_market_master_identities`、`rows_market_sku_gmv_totals`、`rows_market_price_snapshots`、`rows_market_sku_annotations`。注意月度序列若含没覆盖满整月的月，求区间合计前先剔掉不满整月的月份，或者直接用工具给的区间值。
- 市场规模、份额优先按权威来源选择规则：每个类目每个月有全月日榜累计或官方整月榜时按系统来源选择规则选定唯一来源，日榜不满月回退整月榜（只有 Top200，漏掉榜外长尾）时，工具与页面会标明下限与来源类目：报告里照实写这几个月的规模是下限，并点名对应类目；拿它跟全用日榜的月比时说明变化里有一部分是换来源造成的。
- 月度表的环比、同比列为空，意思是基期不在你的取数窗口里，不是 0，不许补 0。区间同比只取 `get_market_overview` 返回的同比（它会另查去年同期）；没有就写「无同期数据」。
- 能相加的只有金额类（`gmv_wan`、`own_gmv_est_wan`、`own_gmv_real_wan`）；均价、品牌数、各种份额与集中度都不能相加，多月的比率一律分子分母各自求和再相除。
- 区间上榜品牌数既不是各月相加（重复计），也不是某一个月的值（漏计）：取概览返回的区间品牌数，或品牌维度返回的品牌总数。品牌维度只列前若干个品牌，列表长度不是品牌数。
- 品牌汇总里榜外品牌合计行（其他品牌）：排名、画图时剔掉，算大盘时算进去。`cr5` / `cr10` 是当月的值，同月每行重复，取用前先按月去重。

## SKU 级明细

- 单品名次、价格轨迹、新上榜 / 掉榜、榜单全量这类 SKU 级的东西才用 `get_market_top_ranking_items` / `get_market_analysis_records` 或数据集 `rows_market_ranking_entries`。绝不要拿它不区分榜期粒度直接按月分组求和当月度序列：同一个月的官方整月榜与单日榜并存、永不相加。
- SKU 明细与市场规模核对榜期粒度：跨月按月分别核验覆盖天数，不要把 1 天日榜与 30 天整月榜混算。整月榜只用来看整月排名或按权威来源规则采用，不能与同月单日榜重复相加。
- 查询 `rows_market_ranking_entries` 必须先经 `describe_system_datasets` 核对真实过滤字段（类目、榜期起止、榜单范围 `pop`/`self`），细分品类名来自 `rows_market_sku_annotations`，不要把细分名填进类目参数。
- 不同价格段或不同榜单范围（`pop` / `self`）的榜单按各自口径分析，避免把全盘榜与子榜重复相加。
- 榜单明细的销售额以系统估算销售额口径为准（不直接拿脱敏区间粗糙中值冒充精确成交）；按名次保底修正过的单品在下结论时注明。
- 榜单是 Top200 截断、指标是脱敏区间的估算值：只判方向与量级，写「估算」。本期查不到不等于停售，只能写「跌出 Top200」。
- 竞品 SKU 信息优先用 `get_market_top_ranking_items` 与 `get_market_sku_trend`。累计销额不能回答某个月的规模或份额。对标组与自有对竞品对比用 `get_market_workspace_data`（`view="compare"`）。

## 细分品类

- 细分用 `segment`（已复核入库的标注）。动手前先算已标注部分占销额多少；占比很低（5% 上下）就不做细分拆解，写明「细分标注覆盖不足，请到市场分析的 AI 标注页复核入库后再做」。
- 没标注的 SKU 归「未分类」，那一行往往很大，别当成一个真实细分来解读。

## 自有份额（全报告只有一个定义）

- 自有份额 / 自有销额 = 榜单里自有 SKU（`is_own`）的估算销额 ÷ 同一批榜单的估算销额，分子分母同源。`get_market_overview` 返回的 `market_share` / 份额就是它，直接用。
- 另外两个长得像的数必须改名并标注口径，不能与它混用：商智自有店的真实销额（`own_gmv_real_wan`，叫「自有真实销额（商智口径）」），ERP 发货额（叫「自有发货额（ERP 口径）」）。
- 「自有」包括哪几家店由市场分析页的自有店铺配置决定：口径说明照当次配置写，不要把店名写死；当次配置只覆盖部分自有店时，说明份额可能被低估。

## 与自家经营对照（ERP）

- 先调 `get_product_subdivision_mapping`（结合 `search_system_knowledge`）确认榜单类目名与 ERP 侧分类/细分的映射关系，并把口径说明写进报告。榜单类目名不带斜杠、ERP 货品小类带斜杠，自己拿名字直接连是 0 行且不报错。
- ERP 侧选定货品小类（`category_mid`）之后，不许再按商品名或关键词二次过滤：榜单类目常是几个品类的合称，拿其中一个词卡商品名会把其余几片静默砍掉，数字看着照样正常。要缩小范围只能换 `category_mid` / `category_sub` 的取值。
- 用货品细分类（`category_sub`，与榜单的 `segment` 同名同义）拆细分前先算覆盖率并写进报告；没覆盖满时注明未标注部分未计入。
- ERP 发货额 ÷ 榜单销额不是市场份额（分子含非京东渠道、分母是京东榜单估算），只能叫「ERP 渗透率（跨口径参考）」并注明。两套数只能并列或相除，不能相加。
- `rows_sales_order_lines`（配合 `get_sales_summary` / `get_sales_category_analysis`）不传店铺参数就是页面默认视角；看某个事业部或渠道传对应参数。市场类工具与数据集没有店铺维度，不收店铺参数。

## 热词（大盘在搜什么）

- `get_jd_hot_keywords`：两个周期同词对比时传对应日期、榜单（`hot` / `soar`）与类目，看名次变化、新进榜、掉榜。热词的类目与周期是导入时人工填的文本，不是榜单类目名；不确定就先用 `get_market_filter_options` 或不带过滤查一次，看库里有哪些组合。
- 热词是区间估算的量级，与商品榜单不同源：不能相除算「搜索贡献占比」、不能相减、不能放进同一张表。词跌出榜只能写「跌出榜」，不能写「没人搜了」。

## 商品图与链接

- 一行一个 SKU 的明细表若需附商品元数据与商详链接：通过 `get_netshop_sku_attributes` / `get_netshop_product_detail` 按 SKU 编码取图与链接元数据（`is_own` 区分自有与竞品），按 SKU 编码左连，缺图的行留着不删。商详链接只有京东有，其他平台别自己拼。
