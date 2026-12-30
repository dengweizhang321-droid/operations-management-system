import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const source = (path: string) => readFile(new URL(path, import.meta.url), "utf8");

test("S3-3: import-module-view 移除硬编码店铺、不引入 config JSON 且 4 JD + 4 天猫全量强制选店", async () => {
  const view = await source("../app/import-module-view.tsx");

  // 严禁在 client 组件中直接 import config/*.json 或泄露本机路径
  assert.doesNotMatch(view, /from\s+["'][^"']*config\/[^"']*\.json["']/);
  assert.doesNotMatch(view, /jd-store-accounts\.json|tmall-store-accounts\.json/);
  assert.doesNotMatch(view, /\/Users\/zhang\//);

  // 移除 sourceOptions 中硬编码的默认店铺名
  const sourceOptionsStart = view.indexOf("const sourceOptions:");
  assert.ok(sourceOptionsStart >= 0, "未找到 sourceOptions 定义");
  const sourceOptionsEnd = view.indexOf("const activeSource =", sourceOptionsStart);
  assert.ok(sourceOptionsEnd > sourceOptionsStart, "未找到 sourceOptions 结束位置");
  const sourceOptionsBlock = view.slice(sourceOptionsStart, sourceOptionsEnd);
  assert.doesNotMatch(sourceOptionsBlock, /shopName\s*:/);
  assert.doesNotMatch(sourceOptionsBlock, /志高商用设备旗舰店|天猫-志高亿玖专卖店/);
  assert.doesNotMatch(view, /天猫亿玖店铺货品/);
  assert.doesNotMatch(view, /systemLabel:\s*"天猫亿玖"/);

  // tmall_product_master 文案去特定店化
  assert.match(
    view,
    /key:\s*"tmall_product_master"[^\n]*label:\s*"天猫店铺货品"[^\n]*systemLabel:\s*"天猫店铺"/,
  );

  // 4 类京东来源 + 4 类天猫来源全部启用 needsShopSelection: true
  const requiredShopSources = [
    ["jd_sku", "京东"],
    ["jd_sku_daily", "京东"],
    ["jd_spu_daily", "京东"],
    ["jd_sku_images", "京东"],
    ["tmall_product_master", "天猫"],
    ["tmall_product_assets", "天猫"],
    ["tmall_product_daily", "天猫"],
    ["tmall_promotion", "天猫"],
  ] as const;
  for (const [key, platform] of requiredShopSources) {
    assert.match(
      view,
      new RegExp(`key:\\s*"${key}"[^\\n]*platform:\\s*"${platform}"[^\\n]*needsShopSelection:\\s*true`),
    );
  }

  // 加载只读店铺清单接口且保留不含路径的 4 京东 + 6 天猫兜底常量
  assert.match(view, /fetch\("\/api\/netshop\/import\/shops"/);
  for (const shopName of [
    "志高商用设备旗舰店",
    "志高商用厨电旗舰店",
    "志高切肉机旗舰店",
    "志高商用洗碗机旗舰店",
    "天猫-志高亿玖专卖店",
    "天猫-志高丽力专卖店",
    "天猫-志高拓丰专卖店",
    "天猫-志高亿用专卖店",
    "天猫-志高炊之王专卖店",
    "天猫-志高马思图专卖店",
  ]) {
    assert.ok(view.includes(`shopName: "${shopName}"`), `缺少兜底启用店铺：${shopName}`);
  }
});

test("S3-3: import-module-view 默认未选店、切源清零、阻断提交并回显目标店铺", async () => {
  const view = await source("../app/import-module-view.tsx");

  // 默认 selectedShopName 为 ""（空字符串 = 未选择）
  assert.match(view, /const \[selectedShopName, setSelectedShopName\] = useState<string>\(""\);/);

  // 外部 importSource 切换与点击来源按钮均重置 selectedShopName 为 ""
  assert.match(view, /setSelectedSource\(importSource\);\s*setSelectedShopName\(""\);/);
  assert.match(view, /setSelectedSource\(item\.key\);\s*setSelectedShopName\(""\);/);

  // 首个下拉选项显式提示先选择目标店铺（受限范围账号显式提示不可选店）
  assert.match(
    view,
    /<option value="">\{isScopeRestrictedAdmin \? "— 受限范围账号不可选店 —" : `— 请先选择目标\$\{activeSource\.platform\}店铺 —`\}<\/option>/,
  );

  // 未选店前禁用提交按钮与状态提示均统一以已核验的 activeShopName 为门禁，且 importFile() 入口硬防呆拦截
  assert.doesNotMatch(view, /activeSource\.needsShopSelection\s*&&\s*!selectedShopName/);
  assert.match(
    view,
    /activeSource\.needsShopSelection && !activeShopName \? \(isScopeRestrictedAdmin \? "当前受限范围账号不支持跨店手工补数，请联系无范围限制管理员操作" : "必须先选择目标店铺才可导入"\)/,
  );
  assert.match(
    view,
    /disabled=\{!canImport \|\| !selectedFile \|\| uploading \|\| \(activeSource\.needsShopSelection && !activeShopName\)\}/,
  );
  assert.match(
    view,
    /if \(activeSource\.needsShopSelection && !activeShopName\) \{[\s\S]*?title:\s*"请先选择目标店铺"/,
  );

  // 受限范围管理员不请求店铺接口、不回退暴露全量兜底店铺，且权限变化时复位选店
  assert.match(view, /const canLoadImportShops = canImport && !currentUser\?\.scopeRestricted;/);
  assert.match(view, /const activeShopOptions: ImportShopOption\[\] = !canLoadImportShops\s*\?\s*\[\]/);
  assert.match(
    view,
    /if \(!canLoadImportShops\) \{[\s\S]*?shopCatalogLoadedRef\.current = false;[\s\S]*?setSelectedShopName\(""\);/,
  );
  assert.match(
    view,
    /if \(activeSection !== "files" \|\| !activeSource\.needsShopSelection \|\| shopCatalogLoadedRef\.current\) \{/,
  );
  assert.match(view, /当前受限范围账号不支持跨店手工补数，请联系无范围限制管理员操作/);

  // 401/403 禁止回退兜底名单并锁死避免死循环；catch 瞬时错误允许重试；abort 清理 loading 态
  assert.match(
    view,
    /if \(response\.status === 401 \|\| response\.status === 403\) \{[\s\S]*?shopCatalogLoadedRef\.current = true;[\s\S]*?setSelectedShopName\(""\);[\s\S]*?setShopCatalog\(\{ jd: \[\], tmall: \[\] \}\);/,
  );
  assert.match(
    view,
    /\} catch \(requestError\) \{\s*if \(controller\.signal\.aborted\) return;(?![\s\S]*?shopCatalogLoadedRef\.current = true;)[\s\S]*?setShopCatalog\(FALLBACK_IMPORT_SHOPS\);/,
  );
  assert.match(
    view,
    /return \(\) => \{\s*controller\.abort\(\);\s*setShopCatalogLoading\(false\);\s*\};/,
  );

  // 确认区醒目展示未选店阻断提示与已选店铺回显
  assert.match(view, /必须先选择目标店铺才可导入/);
  assert.match(view, /目标店铺：\$\{activeSource\.platform\} · \$\{selectedShopLabel\}/);
  assert.match(view, /准备导入 \$\{activeSource\.platform\} · \$\{selectedShopLabel\} 的 \$\{activeSource\.label\}/);
});

test("S3-3: BI 驾驶舱、销售总览与渠道分析、品类分析均显式标明「含配件」口径", async () => {
  const [biView, salesView, categoryView] = await Promise.all([
    source("../app/bi-cockpit-view.tsx"),
    source("../app/sales-module-view.tsx"),
    source("../app/sales-category-view.tsx"),
  ]);

  // BI 驾驶舱
  assert.match(biView, /<span>净销售额（含配件）<\/span>/);
  assert.match(biView, /hint="吉客云货品分类 · 净销售额（含配件，单位：元）"/);
  assert.match(biView, /<tr><th>店铺<\/th><th>本期净销售（含配件）<\/th><th>同比<\/th><th>级别<\/th><\/tr>/);
  assert.match(biView, /<tr><th>类目与份额<\/th><th>本期净销售（含配件）<\/th><th>环比<\/th><th>同比<\/th><th>本期走势<\/th><\/tr>/);
  assert.match(
    biView,
    /ERP 销售域[\s\S]*?吉客云日销售明细（排除刷刷仓）；净销售额含配件，大毛利率 = \(净销 − 货品成本\) ÷ 净销（不扣费用），客单价 = 剔除配件净销 ÷ 净数量。/,
  );

  // 销售总览 & 渠道分析
  assert.match(salesView, /label="销售净额（含配件）"/);
  assert.match(salesView, /note="按销售净额（含配件）统计渠道占比，并展示各渠道净销售同比"/);
  assert.match(salesView, /<strong>净销售额（含配件）<\/strong>/);
  assert.match(salesView, /按销售净额（含配件） 100% 堆叠展示头部贡献与长尾格局/);
  assert.match(salesView, /横轴为销售净额（含配件）、纵轴为大毛利率/);
  assert.match(salesView, /<th>销售净额（含配件）<\/th>/);

  // 品类分析 & 品类细分
  assert.match(categoryView, /<span>品类净销售额（含配件）<\/span>/);
  assert.match(categoryView, /<span>细分净销售额（含配件）<\/span>/);
  assert.match(categoryView, /\{\s*key:\s*"netSalesCents",\s*label:\s*"净销售额（含配件）"\s*\}/);
  assert.match(categoryView, /<th>净销售额（含配件）<\/th>/);
  assert.match(
    categoryView,
    /净销售额含配件；净销量与客单价沿用销售总览口径，排除配件、赠品配件、补差价专用和销售行未分类/,
  );
});
