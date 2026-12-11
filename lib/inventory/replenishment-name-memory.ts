// Browser-local memory of the buyer/operator names last used when creating a replenishment plan,
// so the create dialog can prefill them. Kept per signed-in user; the buyer is also remembered per
// supplier because one supplier is normally handled by the same buyer. Nothing here is authoritative:
// the saved plan still goes through the normal Django validation.
import { REPLENISHMENT_NAME_JOINER, splitReplenishmentNames } from "./replenishment-field-options";

const STORAGE_PREFIX = "inventory-plan-names:v1:";
const MAX_SUPPLIERS = 200;
const MAX_BUYER_LENGTH = 200;
const MAX_OPERATORS = 10;

export type ReplenishmentNameMemory = {
  buyer: string;
  operatorName: string;
  buyersBySupplier: Record<string, string>;
};

export type RecalledReplenishmentNames = { buyer: string; operatorName: string };

const EMPTY_MEMORY: ReplenishmentNameMemory = { buyer: "", operatorName: "", buyersBySupplier: {} };

function storageKey(identity: string) {
  return `${STORAGE_PREFIX}${identity}`;
}

function cleanBuyer(value: unknown) {
  return typeof value === "string" ? value.trim().slice(0, MAX_BUYER_LENGTH) : "";
}

function cleanOperators(value: unknown) {
  return typeof value === "string" ? splitReplenishmentNames(value).slice(0, MAX_OPERATORS).join(REPLENISHMENT_NAME_JOINER) : "";
}

export function readReplenishmentNameMemory(identity: string | null | undefined): ReplenishmentNameMemory {
  if (!identity) return EMPTY_MEMORY;
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(storageKey(identity)) || "null");
    if (!parsed || typeof parsed !== "object") return EMPTY_MEMORY;
    const record = parsed as Record<string, unknown>;
    const buyersBySupplier: Record<string, string> = {};
    if (record.buyersBySupplier && typeof record.buyersBySupplier === "object") {
      for (const [supplier, buyer] of Object.entries(record.buyersBySupplier as Record<string, unknown>)) {
        const cleaned = cleanBuyer(buyer);
        if (supplier.trim() && cleaned) buyersBySupplier[supplier] = cleaned;
      }
    }
    return { buyer: cleanBuyer(record.buyer), operatorName: cleanOperators(record.operatorName), buyersBySupplier };
  } catch {
    return EMPTY_MEMORY;
  }
}

/** Names to prefill for a supplier. `current` (already typed in the dialog) wins over the generic last-used value. */
export function recallReplenishmentNames(
  memory: ReplenishmentNameMemory,
  supplier: string,
  current?: Partial<RecalledReplenishmentNames>,
): RecalledReplenishmentNames {
  const supplierBuyer = supplier.trim() ? memory.buyersBySupplier[supplier.trim()] ?? "" : "";
  return {
    buyer: supplierBuyer || current?.buyer || memory.buyer,
    operatorName: current?.operatorName || memory.operatorName,
  };
}

/** Called after a plan is saved. Empty values never erase what was remembered. */
export function rememberReplenishmentNames(
  identity: string | null | undefined,
  names: { supplier: string; buyer: string; operatorName: string },
) {
  if (!identity) return;
  const memory = readReplenishmentNameMemory(identity);
  const buyer = cleanBuyer(names.buyer);
  const operatorName = cleanOperators(names.operatorName);
  const supplier = names.supplier.trim();
  const buyersBySupplier = { ...memory.buyersBySupplier };
  if (buyer && supplier) {
    delete buyersBySupplier[supplier];
    buyersBySupplier[supplier] = buyer;
    const suppliers = Object.keys(buyersBySupplier);
    for (const stale of suppliers.slice(0, Math.max(0, suppliers.length - MAX_SUPPLIERS))) delete buyersBySupplier[stale];
  }
  const next: ReplenishmentNameMemory = {
    buyer: buyer || memory.buyer,
    operatorName: operatorName || memory.operatorName,
    buyersBySupplier,
  };
  try {
    localStorage.setItem(storageKey(identity), JSON.stringify(next));
  } catch {
    /* Storage full or disabled: prefill is a convenience only. */
  }
}
