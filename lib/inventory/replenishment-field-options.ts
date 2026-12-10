// Shared choice lists for replenishment plan fields (create dialog, import template, import parser).
// Departments are limited to names that resolve to exactly one DingTalk department; a bare
// "运营部" matches three departments across companies and makes DingTalk sync fail.
export const REPLENISHMENT_DEPARTMENTS = [
  "志高项目组",
  "自品牌项目组",
  "佛山市亿用电器科技有限公司-运营部",
] as const;

export const DEFAULT_REPLENISHMENT_DEPARTMENT = REPLENISHMENT_DEPARTMENTS[0];

export const REPLENISHMENT_PLAN_TYPE_PRESETS = ["常规", "促销", "新品首单", "活动"] as const;

export const REPLENISHMENT_PLAN_STATUS_LABELS = ["草稿", "已确认"] as const;

export const REPLENISHMENT_INSPECTION_LABELS = ["是", "否"] as const;

// Same separators the DingTalk sync uses to split multiple operator names.
export const REPLENISHMENT_NAME_SEPARATOR_RE = /[,，;；/、]+/;
export const REPLENISHMENT_NAME_JOINER = "、";

export type ReplenishmentFieldOptions = {
  warehouses: string[];
  buyers: string[];
  operators: string[];
  planTypes: string[];
  departments: string[];
};

export function splitReplenishmentNames(value: string): string[] {
  return [...new Set(value.split(REPLENISHMENT_NAME_SEPARATOR_RE).map((name) => name.trim()).filter(Boolean))];
}

export function mergeReplenishmentChoices(presets: readonly string[], history: readonly string[]): string[] {
  return [...new Set([...presets, ...history].map((value) => value.trim()).filter(Boolean))];
}
