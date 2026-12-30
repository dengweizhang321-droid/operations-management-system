export type ProductCalculatorInput = {
  salePrice: number | null;
  unitCost: number | null;
  feeRate: number | null;
  promotionCost: number | null;
};

export type ProductCalculatorField = keyof ProductCalculatorInput;
export type ProductCalculatorDraft = Record<ProductCalculatorField, string>;

export type ProductCalculatorSource = {
  averageSalePriceCents: number | null;
  averageCostCents: number | null;
  observedFeeRate: number | null;
};

export type ProductCalculatorMissingField = {
  field: ProductCalculatorField;
  label: string;
  reason: string;
};

export type ProductCalculatorDecision = {
  tone: "warning" | "danger" | "success";
  title: string;
  description: string;
};

export type ProductCalculatorEvaluation = {
  estimatedFee: number | null;
  estimatedProfit: number | null;
  estimatedMargin: number | null;
  missingFields: ProductCalculatorMissingField[];
  decision: ProductCalculatorDecision;
};

export type ProductCalculatorOptions = {
  hideCost?: boolean;
  source?: ProductCalculatorSource | null;
  formatMoney?: (value: number) => string;
};

function isFiniteNumber(value: number | null | undefined): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

const defaultFormatMoney = (value: number) => `¥${value.toFixed(2)}`;

export function parseCalculatorNumberInput(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === "") return null;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return null;
  return Math.max(0, parsed);
}

export function formatCalculatorNumberInput(value: number | null): string {
  return isFiniteNumber(value) ? String(value) : "";
}

export function canIdentityViewCost(identity: unknown): boolean {
  return !Boolean(
    identity
    && typeof identity === "object"
    && "canViewCost" in identity
    && (identity as { canViewCost?: unknown }).canViewCost === false,
  );
}

function isNonNegativeFiniteNumber(value: number | null | undefined): value is number {
  return isFiniteNumber(value) && value >= 0;
}

export function buildDefaultCalculatorInput(
  product: ProductCalculatorSource | null,
  options?: { hideCost?: boolean },
): ProductCalculatorInput {
  if (!product) {
    return { salePrice: null, unitCost: null, feeRate: null, promotionCost: 0 };
  }
  return {
    salePrice: !isNonNegativeFiniteNumber(product.averageSalePriceCents)
      ? null
      : Number((product.averageSalePriceCents / 100).toFixed(2)),
    unitCost: options?.hideCost || !isNonNegativeFiniteNumber(product.averageCostCents)
      ? null
      : Number((product.averageCostCents / 100).toFixed(2)),
    feeRate: !isNonNegativeFiniteNumber(product.observedFeeRate)
      ? null
      : Number((product.observedFeeRate * 100).toFixed(2)),
    promotionCost: 0,
  };
}

export function buildDefaultCalculatorDraft(
  product: ProductCalculatorSource | null,
  options?: { hideCost?: boolean },
): ProductCalculatorDraft {
  const input = buildDefaultCalculatorInput(product, options);
  return {
    salePrice: formatCalculatorNumberInput(input.salePrice),
    unitCost: formatCalculatorNumberInput(input.unitCost),
    feeRate: formatCalculatorNumberInput(input.feeRate),
    promotionCost: formatCalculatorNumberInput(input.promotionCost),
  };
}

export function parseCalculatorDraft(draft: ProductCalculatorDraft): ProductCalculatorInput {
  return {
    salePrice: parseCalculatorNumberInput(draft.salePrice),
    unitCost: parseCalculatorNumberInput(draft.unitCost),
    feeRate: parseCalculatorNumberInput(draft.feeRate),
    promotionCost: parseCalculatorNumberInput(draft.promotionCost),
  };
}

export function getCalculatorFieldHint(
  field: ProductCalculatorField,
  input: ProductCalculatorInput,
  source: ProductCalculatorSource | null,
  options?: { hideCost?: boolean },
): string | null {
  if (field === "unitCost" && options?.hideCost) {
    return input.unitCost === null
      ? "当前账号无成本查看权限，请手动输入模拟成本"
      : "当前为手动输入的模拟成本（真实历史成本已隐藏）";
  }
  if (isFiniteNumber(input[field])) return null;
  if (field === "salePrice") {
    if (source?.averageSalePriceCents === null) return "缺历史均价，请手动输入";
    if (source && source.averageSalePriceCents < 0) return "历史均价为负（可能受大额退货影响），请手动输入";
    return "请输入预计成交价";
  }
  if (field === "unitCost") {
    if (source?.averageCostCents === null) return "缺历史均成本，请手动输入";
    if (source && source.averageCostCents < 0) return "历史均成本为负，请手动输入";
    return "请输入单位成本";
  }
  if (field === "feeRate") {
    if (source?.observedFeeRate === null) return "缺历史费率，请手动输入";
    if (source && source.observedFeeRate < 0) return "历史费率为负，请手动输入";
    return "请输入平台综合费率";
  }
  return "请填写促销/履约成本（无此项可填 0）";
}

export function evaluateProductCalculator(
  input: ProductCalculatorInput,
  options?: ProductCalculatorOptions,
): ProductCalculatorEvaluation {
  const hideCost = Boolean(options?.hideCost);
  const source = options?.source ?? null;
  const formatMoney = options?.formatMoney ?? defaultFormatMoney;
  const missingFields: ProductCalculatorMissingField[] = [];

  if (!isFiniteNumber(input.salePrice)) {
    missingFields.push({
      field: "salePrice",
      label: "预计成交价",
      reason: source?.averageSalePriceCents === null ? "缺历史均价，请手动输入" : "请输入预计成交价",
    });
  }
  if (!isFiniteNumber(input.unitCost)) {
    missingFields.push({
      field: "unitCost",
      label: hideCost ? "模拟单位成本" : "历史单位成本",
      reason: hideCost
        ? "当前账号无成本查看权限，请手动输入模拟成本"
        : source?.averageCostCents === null
          ? "缺历史均成本，请手动输入"
          : "请输入单位成本",
    });
  }
  if (!isFiniteNumber(input.feeRate)) {
    missingFields.push({
      field: "feeRate",
      label: "平台综合费率依据",
      reason: source?.observedFeeRate === null ? "缺历史费率，请手动输入" : "请输入平台综合费率",
    });
  }
  if (!isFiniteNumber(input.promotionCost)) {
    missingFields.push({
      field: "promotionCost",
      label: "促销/履约成本",
      reason: "请填写促销/履约成本（无此项可填 0）",
    });
  }

  const estimatedFee = isNonNegativeFiniteNumber(input.salePrice) && isNonNegativeFiniteNumber(input.feeRate)
    ? (input.salePrice * input.feeRate) / 100
    : null;

  if (missingFields.length > 0) {
    return {
      estimatedFee,
      estimatedProfit: null,
      estimatedMargin: null,
      missingFields,
      decision: {
        tone: "warning",
        title: "缺少历史测算依据，暂不计算",
        description: `缺少${missingFields.map((item) => item.label).join("、")}。系统不会静默按 0 计算，请先手动输入对应数值后再查看预估毛利与毛利率。`,
      },
    };
  }

  const salePrice = input.salePrice as number;
  const unitCost = input.unitCost as number;
  const promotionCost = input.promotionCost as number;

  if (salePrice <= 0) {
    return {
      estimatedFee,
      estimatedProfit: null,
      estimatedMargin: null,
      missingFields: [],
      decision: {
        tone: "warning",
        title: "请输入成交价",
        description: "成交价大于 0 后即可得到测算结果。",
      },
    };
  }

  const profit = salePrice - unitCost - (estimatedFee ?? 0) - promotionCost;
  const margin = profit / salePrice;
  return {
    estimatedFee,
    estimatedProfit: profit,
    estimatedMargin: margin,
    missingFields: [],
    decision: {
      tone: margin < 0 ? "danger" : margin < 0.2 ? "warning" : "success",
      title: margin < 0 ? "该方案预计亏损" : margin < 0.2 ? "该方案毛利偏低" : "该方案毛利健康",
      description: `每售出 1 件，预计保留 ${formatMoney(profit)} 毛利。`,
    },
  };
}
