# 全系统动态效果排查、侧面树状详情抽屉扩展与 BI 子版块跳转修复报告

日期：2026-12-04  
分支：`codex/bi-motion-drawer-nav-20261204`  
基线：`origin/main` `4af25316`  
离线交互样稿：[全系统动态效果与侧面树状详情扩展样稿.html](全系统动态效果与侧面树状详情扩展样稿.html)（合成演示数据，支持 `file:///D:/...` 直接打开）

---

## 一、销售分析 - 销售总览动态效果拆解与全系统借鉴排查

### 1.1 销售总览现有五层 GPU 零重排动态体系
- **第一层（分阶段骨架屏渐进揭示）**：`app/sales-module-view.tsx` 先请求 `view=core` 快速渲染核心 KPI，再并行拉取 `full` 渲染趋势与明细，配合 `DashboardGridSkeleton` 微光扫掠（`ui-skeleton-shimmer`）与 `StableReadContent` 防抖高，消除白屏跳动。
- **第二层（卡片上浮与悬停微抬）**：`app/styles/perceived-speed.css` 定义 `.ui-reveal-section`（`translateY(8px → 0)` 300ms）与 `.metric-card:hover` 微抬 `-2px` 加森林绿柔光边框。
- **第三层（环形图扫入与双向聚焦）**：`InteractiveDonutChart` 逆时针旋转扫入（`ui-donut-sweep` 580ms），悬停扇区或右侧渠道行时圆心数字、阴影与非激活项透明度实时联动（`ui-sync-row`）。
- **第四层（横向进度条错峰生长）**：`charts.css` 对 `.progress-track > i` 与 `.shop-distribution-name small i > b` 应用 `ui-hbar-grow`（`scaleX(0 → 1)` 620ms + 每行 `60ms` 阶梯延迟）。
- **第五层（480ms Canvas 柱线缓动）**：`ProductSalesTrend` 在打开及切换日/周/月或柱线/平滑模式时执行 480ms 帧动画，并配毛玻璃十字准星浮层。

### 1.2 全系统 12 模块排查结论与优先借鉴清单
1. **高优借鉴（体验断层明显、改造成本最低）**
   - **销售分析 · 渠道分析 / 品类分析**（`app/sales-module-view.tsx`、`app/sales-category-view.tsx`）：同属销售分析模块，但 `.channel-kpi-card` 与 `.category-kpi-grid > article` 未纳入悬停微抬选择器；渠道排行条与品类结构/排名条未命中 `ui-hbar-grow` 动画；品类分析首屏仍为文字等待态，建议替换为同构骨架屏。
   - **商品经营 · 商品经营总览**（`app/product-module-view.tsx`）：单品详情子页已有动态趋势，但主列表首屏缺少同构骨架屏，毛利率四档筛选卡与净额占比条可引入微抬与错峰生长。
   - **市场分析 · 行业汇报**（`app/market-view.tsx`）：品牌集中度、价格带份额、三级子类目构成目前为静态块，非常适合直接复用 `InteractiveDonutChart` + `ui-hbar-grow` 横向错峰条。
   - **客服分析**（`app/customer-service-view.tsx`）：顶部会话匹配 KPI 卡片可加微抬动效，并可引入“9 大问题类型分布”联动环形图或横向生长条。
2. **局部增强（已有基础动效）**
   - **BI 看板**：已有同构骨架屏与动态柱图；「库存健康」6 个覆盖天数分桶可升级为横向生长条，「待处理」展开任务列表可加 `.ui-reveal-section`。
   - **网店分析 · 网店总览(旧视图) / 平台对比**：首屏旋转圈文字态可统一升级为同构骨架屏与双柱对比上升动效。
   - **库存管理 · 三大入仓监控（京东/天猫/广东）**：子页切换可统一补齐 `SectionKpiSkeleton` 与风险卡微抬。

---

## 二、各子版块引入“侧面树状详情抽屉”规划方案

当前系统仅在 **4 处表格**（BI 店铺下滑、BI 类目表现、销售渠道分析的“店铺明细”单维度、销售品类经营表）接入了 `SalesDetailDrawer`，且抽屉底部为静态平铺分块。建议升级为**可折叠多级侧面树状详情抽屉（Side Tree-Breakdown Drawer）**，按优先级推广至以下 5 大高频场景（已在同目录 HTML 样稿中完整实现可点击交互原型）：

1. **销售分析 · 渠道分析全维度 & 销售总览**
   - 补齐「平台汇总」与「销售渠道」维度的右侧抽屉：点击平台滑出 **`平台 ▸ 销售渠道 ▸ 店铺 ▸ 核心品类`** 三级可折叠树状表 + 上期同位虚线对比趋势图 + 迷你走势线；销售总览底部「店铺销售分布」同步支持点击直开店铺树状抽屉。
2. **销售分析 · 品类细分（一/二/三级细分）**
   - 点击任意细分品类行，右侧滑出 **`平台 ▸ 店铺 ▸ 具体规格编码（SKU）`** 树状拆解（含组合装拆分销量归因）。
3. **商品经营 · 单品与组合装总览（替代整页跳走）**
   - 将当前点击商品整页替换（丢失列表滚动位置与筛选上下文）升级为右侧滑出抽屉：展示商品日/周趋势 + **`平台 ▸ 店铺 ▸ 单机/组合装子件配比与毛利`** 树状结构，支持左侧列表连续上下点选对比。
4. **库存管理 & BI 广东仓异常 · 多仓与库龄树**
   - 点击任意预警 SKU，右侧滑出 30 日出库趋势 + **`纳入健康分布四大仓别（广东仓/京东仓/天猫履约仓/自营仓） ▸ 物理仓库 ▸ 库龄桶与在途备货单`** 树状明细。
5. **网店分析 & 市场分析 · 流量场域与竞品树**
   - 网店分析点击店铺滑出 **`流量场域（付费推广/自然搜索） ▸ 推广工具（快车/全站） ▸ 承接 SPU 转化与 ROAS`** 树状明细；市场榜单点击品牌/竞品滑出跨月排名趋势与价格带树状对标。

---

## 三、BI 看板子版块跳转失效排查结论与代码修复

### 3.1 根因定位
`app/page.tsx` 中的 `selectModule(key, nextImportSource, requestedView)` 在 `requestedView` 缺省时统一回退至 `getDefaultModuleView(key)`（如 `sales -> overview`、`workflow -> plan`、`inventory -> overview`）。而 `app/bi-cockpit-view.tsx` 存在以下四类缺陷：
1. **漏传 `view` 参数**：`店铺净销售同比下滑`（`查看店铺经营`）、`库存健康`（`查看库存预警`）、`待处理`（`进入运营事务`）均未传 `view`，点击后全部落回模块默认首页而非对应子版块；且进入销售渠道分析后默认停在“销售渠道”而非“店铺明细”维度。
2. **传错 `view` 目标**：`网店流量与转化` 传入了 `view="outlets"`，跳到了无访客、无转化率、无推广 ROI 的旧版 ERP 网店总览表，而非承载完整流量与投产数据的 `店铺分析(analysis)` / `商品表现(products)` / `推广分析(promotion)`。
3. **缺失跳转入口**：`类目经营表现` 卡片右上角漏掉了前往 `销售分析 → 品类分析 (category)` 的入口；`目标进度` 缺少前往 `目标进度情况 (targets)` 的入口。
4. **页内大纲合并漏锚点**：顶部 `SectionOutline` 将 8 张卡片合并为 6 项，`类目经营表现` 与 `广东仓异常` 无独立 `id`，无法单独滚动定位。

### 3.2 本次已落地源码修改（仅限前端 Worker 侧，无后端与数据库迁移）
- `app/bi-cockpit-view.tsx`、`app/bi-cockpit-view.module.css`：
  - `action()` 升级为泛型强类型签名，显式绑定全部卡片的合法 `ModuleViewKey`；
  - `目标进度`：补充 `目标进度情况 ›`（`sales` → `targets`），保留管理员 `设置ERP目标 ›` 弹窗；
  - `待处理`：根据 `activeGroup?.kind` 动态主跳 `launch`（新品上架）或 `plan`（工作计划），并并列提供双入口；
  - `本月经营 / 本期经营`：显式绑定 `overview` 并补充 `财报分析 ›`（`finance`）；
  - `店铺净销售同比下滑`：绑定 `sales` → `channel` 并携带 `{ salesChannelDimension: "shop" }` 自动切至「店铺明细」；
  - `类目经营表现`：新增 `查看品类分析 ›`（`sales` → `category`）并赋予 `#bi-sec-categories`；
  - `库存健康`：显式提供 `查看库存预警(overview)`、`库龄分析(age)`、`滞销清理(stale)` 子版块直达入口；
  - `广东仓异常`：赋予 `#bi-sec-guangdong` 并保持 `guangdong` 精准跳转；
  - `网店流量与转化`：修正主入口为 `进入店铺分析(analysis)`，附 `平台对比(platforms)` / `商品表现(products)` / `推广分析(promotion)`，且自动透传当前选中的平台/店铺 `ShopDrillScope`，表格行支持点击与键盘回车直达；
  - 顶部 `SectionOutline` 精确对齐全部 8 张卡片 `id`。
- `app/page.tsx`、`app/sales-module-view.tsx`：
  - `selectModule` 支持透传可选 `shopScope`（经既有 `serializeShellLocation` 写入规范 URL）与 `salesChannelDimension` 意图；直接从导航栏进入渠道分析仍保持默认 `"channel"`（销售渠道）不变。
- `tests/bi-cockpit-subview-navigation.test.ts`：
  - 新增 3 项自动化契约测试，锁死 BI 全部跨模块按钮的显式合法 `ModuleViewKey`、8 卡片大纲锚点一一对应及店铺/渠道维度透传。

---

## 四、检查与验证记录

1. **构建检查**：`npx vinext build` 五阶段（client references / server references / rsc / client / ssr）全部通过。
2. **生产边界守卫**：`node tools/check-django-production-boundary.mjs` 检查 823 个模块，`violations: []`。
3. **新增与关联测试**：`tests/bi-cockpit-subview-navigation.test.ts`、`tests/app-shell-navigation.test.ts`、`tests/frontend-foundation.test.ts`、`tests/dynamic-charts.test.ts` 全部通过。
4. **本地 `file:///D:/...` 样稿验证**：对单文件 HTML 样稿在 Windows `file://` 协议下完成读取、三页签切换、骨架屏与图表动效重播、右侧树状抽屉打开及多级节点折叠展开验证，零外部请求、零盘符路径泄漏。
