export const MARKET_MAINTENANCE_PATH = "/api/market/maintenance";
export const MARKET_MAINTENANCE_HEADER = "x-teruisi-market-maintenance";

/** A browser always adds one of the two refused headers to a cross-site POST; the tool in Node adds neither. */
export function isMarketMaintenanceRequest(headers: Headers) {
  return headers.get(MARKET_MAINTENANCE_HEADER) === "1" && !headers.has("origin") && !headers.has("sec-fetch-site");
}

/** The only commands the maintenance path accepts. "trial" runs one recognition in the route; the rest go to that Django command domain. */
const domains: Readonly<Record<string, "master" | "annotations" | "trial">> = {
  backfill_ranking_subcategories: "master",
  revert_subcategory_backfill: "master",
  refresh_superseded_sku_totals: "master",
  hide_duplicate_reviews: "annotations",
  restore_hidden_reviews: "annotations",
  save_subcategory_settings: "master",
  create_prompt: "annotations",
  activate_prompt: "annotations",
  rollback_prompt: "annotations",
  reject_reviews: "annotations",
  trial_prompt: "trial",
};

export function marketMaintenanceDomain(command: Record<string, unknown>) {
  const { action } = command;
  if (typeof action !== "string" || !Object.hasOwn(domains, action)) return undefined;
  // The tool only adds subcategories; renaming one rewrites history and stays in the settings page.
  if (action === "save_subcategory_settings" && !(Array.isArray(command.renames) && command.renames.length === 0)) return undefined;
  return domains[action];
}
