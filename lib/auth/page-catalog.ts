/**
 * Pages that may be granted to a store-bound account. Granting a page opens
 * nothing until its route declares `storeScoped` for it.
 * Keep in step with backend/access_control/page_catalog.py.
 */
export const STORE_PAGES = ["store-panorama", "cs-manager", "product-performance", "promotion", "sales-category"] as const;

export type PageId = (typeof STORE_PAGES)[number];

export function isPageId(value: unknown): value is PageId {
  return STORE_PAGES.includes(value as PageId);
}
