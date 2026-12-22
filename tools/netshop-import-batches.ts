export type NetshopImportBatchSummary = { status?: string; dateMin?: string | null; dateMax?: string | null; rowCount?: number };

export type NetshopImportBatchPage = {
  items?: NetshopImportBatchSummary[];
  batches?: NetshopImportBatchSummary[];
  pagination?: { truncated?: boolean };
};

const MAX_BATCH_PAGES = 50;

/** GET /api/netshop/import serves at most 100 batches a page, newest completed first. One batch
 * per day outgrows one page within a long window, and covered days would then be downloaded again
 * for ever, so every page is read; a list still truncated at the bound fails instead of being cut. */
export async function readNetshopImportBatches(
  readPage: (page: number) => Promise<NetshopImportBatchPage>,
  truncatedCode: string,
): Promise<NetshopImportBatchSummary[]> {
  const batches: NetshopImportBatchSummary[] = [];
  for (let page = 1; page <= MAX_BATCH_PAGES; page += 1) {
    const body = await readPage(page);
    batches.push(...(body.items ?? body.batches ?? []));
    if (!body.pagination?.truncated) return batches;
  }
  throw new Error(truncatedCode);
}
