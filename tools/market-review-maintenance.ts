import { mkdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { writeJsonAtomic } from "../lib/jackyun/json-file";
import { jsonRequest, normalizeBaseUrl } from "../lib/market/jd-image-fill";
import { MARKET_MAINTENANCE_HEADER, MARKET_MAINTENANCE_PATH } from "../lib/market/maintenance-contract";

/**
 * One-off market maintenance through the administrator API. Without --apply it only previews.
 *   backfill --start 2026-09-01 --end 2026-12-31 [--apply]   fill blank subcategories from the SKU's confirmed value
 *   backfill --revert <auditId>                              undo one written page (ids are in the receipt)
 *   dedupe --category <三级类目> [--category …] [--apply]     hide repeated pending reviews, keep one per SKU, month and image
 *   dedupe --category <三级类目> --restore <runId>            bring hidden reviews back
 * Every applied page is appended to a receipt under outputs/market-review-maintenance before the next one starts.
 */
type Result = Record<string, unknown>;
const outputRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "outputs", "market-review-maintenance");

function options(argv: readonly string[]) {
  const values = new Map<string, string[]>();
  for (let index = 1; index < argv.length; index += 1) {
    const name = argv[index]!;
    if (!["--start", "--end", "--category", "--revert", "--restore", "--base-url", "--apply"].includes(name)) throw new Error(`未知参数 ${name}`);
    const value = name === "--apply" ? "1" : argv[index += 1];
    if (!value || value.startsWith("--")) throw new Error(`${name} 缺少取值`);
    values.set(name, [...values.get(name) ?? [], value]);
  }
  return { mode: argv[0], one: (name: string) => values.get(name)?.[0] ?? "", all: (name: string) => values.get(name) ?? [] };
}

export async function runMarketReviewMaintenance(argv: readonly string[], request: typeof fetch = fetch, directory = outputRoot) {
  const { mode, one, all } = options(argv);
  const baseUrl = normalizeBaseUrl(one("--base-url") || "http://127.0.0.1:3000");
  const dryRun = !one("--apply");
  const pages: Result[] = [];
  const receipt = path.join(directory, `${mode}-${new Date().toISOString().replace(/[:.]/g, "-")}.json`);
  const call = async (command: Result) => {
    const body = await jsonRequest<{ result: Result }>(`${baseUrl}${MARKET_MAINTENANCE_PATH}`, {
      method: "POST", headers: { "content-type": "application/json", [MARKET_MAINTENANCE_HEADER]: "1" }, body: JSON.stringify(command),
    }, request);
    pages.push(body.result);
    if (command.dryRun !== true) {
      await mkdir(directory, { recursive: true });
      await writeJsonAtomic(receipt, { argv, pages });
    }
    return body.result;
  };
  if (mode === "backfill" && one("--revert")) {
    await call({ action: "revert_subcategory_backfill", auditId: one("--revert") });
  } else if (mode === "backfill") {
    for (let afterId: unknown = 0; afterId !== null;) {
      afterId = (await call({ action: "backfill_ranking_subcategories", startDate: one("--start"), endDate: one("--end"), dryRun, afterId })).nextAfterId;
    }
  } else if (mode === "dedupe" && all("--category").length) {
    for (const category of all("--category")) {
      let runId = one("--restore");
      for (;;) {
        const page = await call(one("--restore")
          ? { action: "restore_hidden_reviews", category, runId }
          : { action: "hide_duplicate_reviews", category, dryRun, ...(runId ? { runId } : {}) });
        runId = String(page.runId ?? "");
        const progressed = Number(page.hidden ?? 0) + Number(page.restored ?? 0);
        if (dryRun && !one("--restore") || !(Number(page.remaining) > 0) || !progressed) break;
      }
    }
  } else {
    throw new Error("用法见文件开头：backfill 或 dedupe");
  }
  const sum = (key: string) => pages.reduce((total, page) => total + Number(page[key] ?? 0), 0);
  return { mode, dryRun, pages: pages.length, scanned: sum("scanned"), fillable: sum("fillable"), filled: sum("filled"),
    reverted: sum("reverted"), duplicates: dryRun ? sum("duplicates") : undefined, hidden: sum("hidden"), restored: sum("restored"),
    ...(dryRun && mode !== undefined && !one("--revert") && !one("--restore") ? { detail: pages } : { receipt }) };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  runMarketReviewMaintenance(process.argv.slice(2)).then(
    (result) => console.log(JSON.stringify(result, null, 2)),
    (error) => { console.error(error instanceof Error ? error.message : String(error)); process.exitCode = 1; },
  );
}
