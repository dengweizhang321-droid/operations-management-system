import { createXlsxWorkbookBytes } from "@/lib/imports/xlsx-write";
import type { XlsxCellValue } from "@/lib/imports/xlsx";

export type AnnualReportColumnKey =
  | "manager"
  | "salesProg"
  | "profitProg"
  | "profitRate"
  | "grossMargin"
  | "promoRate"
  | "coverage"
  | "smallMargin"
  | "inventoryCleanup"
  | "stagnantInventory";

export type AnnualReportRowExport = {
  level: "项目组汇总" | "平台组小计" | "店铺明细";
  platform: string;
  shopName: string;
  manager: string;
  salesTargetCents: number | null;
  netSalesCents: number | null;
  salesProgress: number | null;
  profitTargetCents: number | null;
  profitCents: number | null;
  profitProgress: number | null;
  targetProfitRateBps: number | null;
  actualProfitRateBps: number | null;
  profitRateGapBps: number | null;
  targetGmBps: number | null;
  actualGmBps: number | null;
  gmGapBps: number | null;
  targetPromoBps: number | null;
  actualPromoBps: number | null;
  promoGapBps: number | null;
  coverageText: string;
  smallMarginBps: number | null;
  inventoryCleanupTargetCents: number | null;
  stagnantInventoryTargetCents: number | null;
};

type ColSpec = {
  header: string;
  width: number;
  kind: "text" | "number" | "money" | "percent" | "ratio";
  value: (row: AnnualReportRowExport) => XlsxCellValue;
};

const centsToYuan = (value: number | null): XlsxCellValue =>
  value === null || !Number.isFinite(value) ? "" : Math.round(value) / 100;

const bpsToPercent = (value: number | null): XlsxCellValue =>
  value === null || !Number.isFinite(value) ? "" : Math.round(value) / 100;

const ratioToPercent = (value: number | null): XlsxCellValue =>
  value === null || !Number.isFinite(value) ? "" : Math.round(value * 10_000) / 100;

function specsForColumn(key: AnnualReportColumnKey): ColSpec[] {
  switch (key) {
    case "manager":
      return [{ header: "负责人", width: 14, kind: "text", value: (r) => r.manager || "—" }];
    case "salesProg":
      return [
        { header: "销售目标（元）", width: 16, kind: "money", value: (r) => centsToYuan(r.salesTargetCents) },
        { header: "年累计净销售（元）", width: 18, kind: "money", value: (r) => centsToYuan(r.netSalesCents) },
        { header: "销售完成率（%）", width: 16, kind: "percent", value: (r) => ratioToPercent(r.salesProgress) },
      ];
    case "profitProg":
      return [
        { header: "利润目标（元）", width: 16, kind: "money", value: (r) => centsToYuan(r.profitTargetCents) },
        { header: "年累计纯利润（元）", width: 18, kind: "money", value: (r) => centsToYuan(r.profitCents) },
        { header: "利润完成率（%）", width: 16, kind: "percent", value: (r) => ratioToPercent(r.profitProgress) },
      ];
    case "profitRate":
      return [
        { header: "纯利润率目标（%）", width: 16, kind: "percent", value: (r) => bpsToPercent(r.targetProfitRateBps) },
        { header: "年累计纯利润率（%）", width: 18, kind: "percent", value: (r) => bpsToPercent(r.actualProfitRateBps) },
        { header: "纯利润率差值（pp）", width: 17, kind: "ratio", value: (r) => bpsToPercent(r.profitRateGapBps) },
      ];
    case "grossMargin":
      return [
        { header: "大毛利率目标（%）", width: 16, kind: "percent", value: (r) => bpsToPercent(r.targetGmBps) },
        { header: "年累计大毛利率（%）", width: 18, kind: "percent", value: (r) => bpsToPercent(r.actualGmBps) },
        { header: "大毛利率差值（pp）", width: 17, kind: "ratio", value: (r) => bpsToPercent(r.gmGapBps) },
      ];
    case "promoRate":
      return [
        { header: "推广费率目标（%）", width: 16, kind: "percent", value: (r) => bpsToPercent(r.targetPromoBps) },
        { header: "年累计推广费率（%）", width: 18, kind: "percent", value: (r) => bpsToPercent(r.actualPromoBps) },
        { header: "推广费率差值（pp）", width: 17, kind: "ratio", value: (r) => bpsToPercent(r.promoGapBps) },
      ];
    case "coverage":
      return [{ header: "财报数据覆盖", width: 22, kind: "text", value: (r) => r.coverageText }];
    case "smallMargin":
      return [{ header: "小毛利率目标（%）", width: 16, kind: "percent", value: (r) => bpsToPercent(r.smallMarginBps) }];
    case "inventoryCleanup":
      return [{ header: "库存清理目标（元）", width: 18, kind: "money", value: (r) => centsToYuan(r.inventoryCleanupTargetCents) }];
    case "stagnantInventory":
      return [{ header: "呆滞库存目标（元）", width: 18, kind: "money", value: (r) => centsToYuan(r.stagnantInventoryTargetCents) }];
  }
}

export function buildSelectedAnnualReportWorkbook(params: {
  year: string;
  cutoffMonth: string | null;
  columns: AnnualReportColumnKey[];
  rows: AnnualReportRowExport[];
  scopeNote: string;
}): Uint8Array {
  const baseSpecs: ColSpec[] = [
    { header: "层级", width: 12, kind: "text", value: (r) => r.level },
    { header: "平台 / 分组", width: 16, kind: "text", value: (r) => r.platform },
    { header: "店铺 / 项目名称", width: 28, kind: "text", value: (r) => r.shopName },
  ];
  const dynamicSpecs = params.columns.flatMap((key) => specsForColumn(key));
  const specs = [...baseSpecs, ...dynamicSpecs];

  const dataRows: XlsxCellValue[][] = [
    specs.map((spec) => spec.header),
    ...params.rows.map((row) => specs.map((spec) => spec.value(row))),
  ];

  const metaRows: XlsxCellValue[][] = [
    ["说明项", "内容"],
    ["目标年份", `${params.year} 年`],
    ["财报截至月份", params.cutoffMonth ?? "暂无财报"],
    ["导出范围", params.scopeNote],
    ["导出行数", params.rows.length],
    ["金额单位", "元（缺失财报留空，不补零）"],
    ["比率单位", "%（差值单位为百分点 pp）"],
  ];

  return createXlsxWorkbookBytes([
    {
      name: `${params.year}年度目标进度报表`,
      rows: dataRows,
      headerStyle: true,
      freezeHeader: true,
      autoFilter: true,
      columnWidths: specs.map((spec) => spec.width),
      columnKinds: specs.map((spec) => spec.kind),
    },
    {
      name: "口径与导出说明",
      rows: metaRows,
      headerStyle: true,
      columnWidths: [18, 48],
      columnKinds: ["text", "text"],
    },
  ]);
}
