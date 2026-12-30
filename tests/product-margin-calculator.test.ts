import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import {
  buildDefaultCalculatorDraft,
  buildDefaultCalculatorInput,
  canIdentityViewCost,
  evaluateProductCalculator,
  formatCalculatorNumberInput,
  getCalculatorFieldHint,
  parseCalculatorDraft,
  parseCalculatorNumberInput,
} from "../lib/products/calculator";

test("missing averageCostCents leaves unitCost null and refuses silent zero calculation", () => {
  const source = {
    averageSalePriceCents: 10000,
    averageCostCents: null,
    observedFeeRate: 0.1,
  };
  const input = buildDefaultCalculatorInput(source);
  assert.deepEqual(input, { salePrice: 100, unitCost: null, feeRate: 10, promotionCost: 0 });
  assert.equal(getCalculatorFieldHint("unitCost", input, source), "缺历史均成本，请手动输入");

  const result = evaluateProductCalculator(input, { source });
  assert.equal(result.estimatedFee, 10);
  assert.equal(result.estimatedProfit, null);
  assert.equal(result.estimatedMargin, null);
  assert.deepEqual(result.missingFields.map((item) => item.field), ["unitCost"]);
  assert.equal(result.decision.tone, "warning");
  assert.match(result.decision.description, /历史单位成本/);
  assert.match(result.decision.description, /不会静默按 0 计算/);
});

test("missing observedFeeRate leaves feeRate null and sets estimatedFee/profit/margin to null", () => {
  const source = {
    averageSalePriceCents: 12000,
    averageCostCents: 4500,
    observedFeeRate: null,
  };
  const input = buildDefaultCalculatorInput(source);
  assert.deepEqual(input, { salePrice: 120, unitCost: 45, feeRate: null, promotionCost: 0 });
  assert.equal(getCalculatorFieldHint("feeRate", input, source), "缺历史费率，请手动输入");

  const result = evaluateProductCalculator(input, { source });
  assert.equal(result.estimatedFee, null);
  assert.equal(result.estimatedProfit, null);
  assert.equal(result.estimatedMargin, null);
  assert.deepEqual(result.missingFields.map((item) => item.field), ["feeRate"]);
  assert.equal(result.decision.tone, "warning");
  assert.match(result.decision.description, /平台综合费率依据/);
});

test("missing averageSalePriceCents leaves salePrice null and refuses calculation", () => {
  const source = {
    averageSalePriceCents: null,
    averageCostCents: 4000,
    observedFeeRate: 0.08,
  };
  const input = buildDefaultCalculatorInput(source);
  assert.deepEqual(input, { salePrice: null, unitCost: 40, feeRate: 8, promotionCost: 0 });
  assert.equal(getCalculatorFieldHint("salePrice", input, source), "缺历史均价，请手动输入");

  const result = evaluateProductCalculator(input, { source });
  assert.equal(result.estimatedFee, null);
  assert.equal(result.estimatedProfit, null);
  assert.equal(result.estimatedMargin, null);
  assert.deepEqual(result.missingFields.map((item) => item.field), ["salePrice"]);
  assert.equal(result.decision.tone, "warning");
  assert.match(result.decision.description, /预计成交价/);
});

test("multiple missing historical fields are all reported together", () => {
  const source = {
    averageSalePriceCents: 10000,
    averageCostCents: null,
    observedFeeRate: null,
  };
  const input = buildDefaultCalculatorInput(source);
  const result = evaluateProductCalculator(input, { source });
  assert.equal(result.estimatedFee, null);
  assert.equal(result.estimatedProfit, null);
  assert.equal(result.estimatedMargin, null);
  assert.deepEqual(result.missingFields.map((item) => item.field), ["unitCost", "feeRate"]);
  assert.match(result.decision.description, /历史单位成本、平台综合费率依据/);
});

test("real historical zero values participate normally in calculation", () => {
  const source = {
    averageSalePriceCents: 10000,
    averageCostCents: 0,
    observedFeeRate: 0,
  };
  const input = buildDefaultCalculatorInput(source);
  assert.deepEqual(input, { salePrice: 100, unitCost: 0, feeRate: 0, promotionCost: 0 });
  assert.equal(getCalculatorFieldHint("unitCost", input, source), null);
  assert.equal(getCalculatorFieldHint("feeRate", input, source), null);

  const result = evaluateProductCalculator(input, { source });
  assert.deepEqual(result.missingFields, []);
  assert.equal(result.estimatedFee, 0);
  assert.equal(result.estimatedProfit, 100);
  assert.equal(result.estimatedMargin, 1);
  assert.equal(result.decision.tone, "success");
});

test("manual zero input is preserved while empty string becomes null", () => {
  assert.equal(parseCalculatorNumberInput("0"), 0);
  assert.equal(parseCalculatorNumberInput("0.00"), 0);
  assert.equal(parseCalculatorNumberInput(""), null);
  assert.equal(parseCalculatorNumberInput("   "), null);
  assert.equal(parseCalculatorNumberInput("abc"), null);
  assert.equal(parseCalculatorNumberInput("-5"), 0);
  assert.equal(formatCalculatorNumberInput(null), "");
  assert.equal(formatCalculatorNumberInput(0), "0");
  assert.equal(formatCalculatorNumberInput(12.5), "12.5");

  const clearedResult = evaluateProductCalculator({
    salePrice: 100,
    unitCost: 40,
    feeRate: 10,
    promotionCost: parseCalculatorNumberInput(""),
  });
  assert.equal(clearedResult.estimatedProfit, null);
  assert.equal(clearedResult.estimatedMargin, null);
  assert.deepEqual(clearedResult.missingFields.map((item) => item.field), ["promotionCost"]);
});

test("manual override restores calculation after missing cost and fee rate", () => {
  const source = {
    averageSalePriceCents: 10000,
    averageCostCents: null,
    observedFeeRate: null,
  };
  const initial = buildDefaultCalculatorInput(source);
  assert.equal(evaluateProductCalculator(initial, { source }).estimatedProfit, null);

  const overridden = {
    ...initial,
    unitCost: parseCalculatorNumberInput("40"),
    feeRate: parseCalculatorNumberInput("10"),
    promotionCost: parseCalculatorNumberInput("5"),
  };
  const result = evaluateProductCalculator(overridden, { source });
  assert.deepEqual(result.missingFields, []);
  assert.equal(result.estimatedFee, 10);
  assert.equal(result.estimatedProfit, 45);
  assert.equal(result.estimatedMargin, 0.45);
  assert.equal(result.decision.tone, "success");
  assert.equal(result.decision.title, "该方案毛利健康");
});

test("salePrice equal to zero with complete fields prompts for sale price", () => {
  const result = evaluateProductCalculator({
    salePrice: 0,
    unitCost: 40,
    feeRate: 10,
    promotionCost: 5,
  });
  assert.deepEqual(result.missingFields, []);
  assert.equal(result.estimatedFee, 0);
  assert.equal(result.estimatedProfit, null);
  assert.equal(result.estimatedMargin, null);
  assert.equal(result.decision.tone, "warning");
  assert.equal(result.decision.title, "请输入成交价");
});

test("canViewCost=false never prefills historical averageCostCents", () => {
  assert.equal(canIdentityViewCost({ canViewCost: false }), false);
  assert.equal(canIdentityViewCost({ canViewCost: true }), true);
  assert.equal(canIdentityViewCost(undefined), true);

  const source = {
    averageSalePriceCents: 19900,
    averageCostCents: 7800,
    observedFeeRate: 0.12,
  };
  const hiddenInput = buildDefaultCalculatorInput(source, { hideCost: true });
  assert.deepEqual(hiddenInput, {
    salePrice: 199,
    unitCost: null,
    feeRate: 12,
    promotionCost: 0,
  });
  assert.equal(
    getCalculatorFieldHint("unitCost", hiddenInput, source, { hideCost: true }),
    "当前账号无成本查看权限，请手动输入模拟成本",
  );

  const hiddenResult = evaluateProductCalculator(hiddenInput, { hideCost: true, source });
  assert.equal(hiddenResult.estimatedProfit, null);
  assert.equal(hiddenResult.estimatedMargin, null);
  assert.match(hiddenResult.decision.description, /模拟单位成本/);

  const simulatedResult = evaluateProductCalculator(
    { ...hiddenInput, unitCost: 90 },
    { hideCost: true, source },
  );
  assert.equal(simulatedResult.estimatedFee, 23.88);
  assert.equal(simulatedResult.estimatedProfit, 85.12);
  assert.equal(
    getCalculatorFieldHint("unitCost", { ...hiddenInput, unitCost: 90 }, source, { hideCost: true }),
    "当前为手动输入的模拟成本（真实历史成本已隐藏）",
  );
});

test("calculator text draft preserves intermediate decimals like 12.0, 0.0, 12. and empty string", () => {
  const baseDraft = buildDefaultCalculatorDraft({
    averageSalePriceCents: 10000,
    averageCostCents: 4000,
    observedFeeRate: 0.1,
  });
  assert.deepEqual(baseDraft, {
    salePrice: "100",
    unitCost: "40",
    feeRate: "10",
    promotionCost: "0",
  });

  const typingSteps = [
    { ...baseDraft, salePrice: "12." },
    { ...baseDraft, salePrice: "12.0" },
    { ...baseDraft, salePrice: "12.05" },
    { ...baseDraft, feeRate: "0.0" },
    { ...baseDraft, feeRate: "0.05" },
    { ...baseDraft, unitCost: "" },
  ];

  assert.equal(typingSteps[0].salePrice, "12.");
  assert.equal(parseCalculatorDraft(typingSteps[0]).salePrice, 12);

  assert.equal(typingSteps[1].salePrice, "12.0");
  assert.equal(parseCalculatorDraft(typingSteps[1]).salePrice, 12);

  assert.equal(typingSteps[2].salePrice, "12.05");
  assert.equal(parseCalculatorDraft(typingSteps[2]).salePrice, 12.05);

  assert.equal(typingSteps[3].feeRate, "0.0");
  assert.equal(parseCalculatorDraft(typingSteps[3]).feeRate, 0);

  assert.equal(typingSteps[4].feeRate, "0.05");
  assert.equal(parseCalculatorDraft(typingSteps[4]).feeRate, 0.05);

  assert.equal(typingSteps[5].unitCost, "");
  assert.equal(parseCalculatorDraft(typingSteps[5]).unitCost, null);
  assert.equal(evaluateProductCalculator(parseCalculatorDraft(typingSteps[5])).estimatedProfit, null);
});

test("negative historical averages are treated as missing and never produce negative platform fee", () => {
  const source = {
    averageSalePriceCents: -2500,
    averageCostCents: -1000,
    observedFeeRate: -0.05,
  };
  const input = buildDefaultCalculatorInput(source);
  assert.deepEqual(input, {
    salePrice: null,
    unitCost: null,
    feeRate: null,
    promotionCost: 0,
  });
  assert.match(getCalculatorFieldHint("salePrice", input, source) ?? "", /历史均价为负/);
  assert.match(getCalculatorFieldHint("unitCost", input, source) ?? "", /历史均成本为负/);
  assert.match(getCalculatorFieldHint("feeRate", input, source) ?? "", /历史费率为负/);

  const directNegative = evaluateProductCalculator({
    salePrice: -100,
    unitCost: 40,
    feeRate: 10,
    promotionCost: 0,
  });
  assert.equal(directNegative.estimatedFee, null);
  assert.equal(directNegative.estimatedProfit, null);
  assert.equal(directNegative.estimatedMargin, null);
  assert.equal(directNegative.decision.title, "请输入成交价");
});

test("product-module-view labels order gross profit and gross margin rate distinctly and gates cost visibility", async () => {
  const [view, componentsTable, businessUi] = await Promise.all([
    readFile(new URL("../app/product-module-view.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/product-components-table.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/module-view-business-ui.tsx", import.meta.url), "utf8"),
  ]);
  assert.match(view, /订单毛利（扣费用）/);
  assert.match(view, /实际大毛利率（不扣费用）/);
  assert.match(view, /按订单毛利（扣费用）/);
  assert.match(view, /按实际大毛利率（不扣费用）/);
  assert.match(view, /订单毛利为导入明细毛利字段合计（已扣费用分摊）；实际大毛利率 =（销售净额 − 货品成本）÷ 销售净额（不扣费用分摊），二者口径不同/);
  assert.match(view, /请勿直接用订单毛利 ÷ 销售净额核算大毛利率/);
  assert.match(view, /"canViewCost" in identity && \(identity as \{ canViewCost\?: unknown \}\)\.canViewCost === false/);
  assert.match(view, /buildDefaultCalculatorDraft\(selectedProduct, \{ hideCost: userCannotViewCost \}\)/);
  assert.match(view, /setCalculatorDrafts\(\(current\) => \(\{[\s\S]*current\[key\] \?\? baseDraft/);
  assert.match(view, /type="text" inputMode="decimal"/);
  assert.match(view, /<ProductSalesTrend daily=\{detail\.daily \?\? \[\]\} selectedProductCount=\{1\} hideCost=\{hideCost\} \/>/);
  assert.match(view, /<th>退货率<\/th><th>快递费率<\/th><th>操作<\/th>/);
  assert.doesNotMatch(view, /formatCurrencyFromCents\(item\.feeCents\)/);
  assert.match(view, /colSpan=\{12\}/);

  assert.match(componentsTable, /<th>订单毛利（扣费用）<\/th><th>实际大毛利率（不扣费用）<\/th>/);

  assert.match(businessUi, /export function ProductSalesTrend\(\{ daily, selectedProductCount, hideCost = false \}/);
  assert.match(businessUi, /hideCost \? \["netSales", "netQuantity"\] : \(Object\.keys\(trendMetricMeta\) as TrendMetric\[\]\)/);
  assert.match(businessUi, /\{!hideCost && <div className=\{effectiveSelectedMetrics\.includes\("grossMargin"\)/);
  assert.match(businessUi, /availableMetrics\.map\(\(metric\) => <div className="ui-chart-tip-row"/);
  assert.match(businessUi, /availableMetrics\.map\(\(metric\) => <span key=\{metric\}><i className="trend-data-dot"/);
});
