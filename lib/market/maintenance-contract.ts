export const MARKET_MAINTENANCE_PATH = "/api/market/maintenance";
export const MARKET_MAINTENANCE_HEADER = "x-teruisi-market-maintenance";

/** A browser always adds one of the two refused headers to a cross-site POST; the tool in Node adds neither. */
export function isMarketMaintenanceRequest(headers: Headers) {
  return headers.get(MARKET_MAINTENANCE_HEADER) === "1" && !headers.has("origin") && !headers.has("sec-fetch-site");
}

/** The only commands the maintenance path forwards, with the Django command domain of each. */
const domains: Readonly<Record<string, "master" | "annotations">> = {
  backfill_ranking_subcategories: "master",
  revert_subcategory_backfill: "master",
  hide_duplicate_reviews: "annotations",
  restore_hidden_reviews: "annotations",
};

export function marketMaintenanceDomain(action: unknown) {
  return typeof action === "string" && Object.hasOwn(domains, action) ? domains[action] : undefined;
}
