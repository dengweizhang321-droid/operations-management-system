import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { writeJsonAtomic } from "../lib/jackyun/json-file";
import { jsonRequest, normalizeBaseUrl } from "../lib/market/jd-image-fill";
import { MARKET_MAINTENANCE_HEADER, MARKET_MAINTENANCE_PATH } from "../lib/market/maintenance-contract";

/**
 * One-off market maintenance through the administrator API. Without --apply it only previews.
 *   backfill --start 2026-09-01 --end 2026-12-31 [--apply]   fill blank subcategories from the SKU's confirmed value
 *   backfill --revert <auditId>                              undo one written page (ids are in the receipt)
 *   totals [--apply]                                       recalculate stored SKU totals of a replaced category
 *   dedupe --category <三级类目> [--category …] [--apply]     hide repeated pending reviews, keep one per SKU, month and image
 *   dedupe --category <三级类目> --restore <runId>            bring hidden reviews back
 *   prompts [--category …] [--apply]                         add missing subcategories, then save and activate the reviewed prompts
 *   prompts --rollback <promptId> --apply                    activate an earlier version again
 *   trial --category <三级类目> --model <模型 ID> [--apply]    recognize about 20 known images with the new prompt and compare; calls the model
 *         [--sku <SKU> …]                                  try only these SKUs instead
 *   rerecognize --category <三级类目> [--apply]               reject open results whose classification was never confirmed, so they run again
 * Every applied page is appended to a receipt under outputs/market-review-maintenance before the next one starts.
 */
type Result = Record<string, unknown>;
type ReviewedPrompt = { category: string; segments: string[]; changeNote: string; promptBody: string };
type Review = { id: string; version: number; skuCode: string; productName: string; brand: string; sourceImageUrl: string; imageContentSha256: string;
  status: string; reviewedBy: string; aiSegment: string; reviewedSegment: string; reviewedPriceType: string; reviewedImagePriceCents: number | null };
const promptFile = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "docs", "market-prompt-rules-20261220", "prompts.json");
const TRIAL_SIZE = 20;
const TRIAL_FAILURES_MAX = 3;
const REJECT_BATCH = 200;
const outputRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "outputs", "market-review-maintenance");

function options(argv: readonly string[]) {
  const values = new Map<string, string[]>();
  for (let index = 1; index < argv.length; index += 1) {
    const name = argv[index]!;
    if (!["--start", "--end", "--category", "--revert", "--restore", "--base-url", "--apply", "--model", "--rollback", "--sku"].includes(name)) throw new Error(`未知参数 ${name}`);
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
  const read = async <T>(route: string, params: Record<string, string>) =>
    jsonRequest<T>(`${baseUrl}/api/market/${route}?${new URLSearchParams(params)}`, undefined, request);
  /** Open reviews of one category, newest first, until `enough` says stop. */
  const openReviews = async (category: string, enough: (rows: Review[]) => boolean) => {
    const rows = new Map<string, Review>();
    for (let page = 1; ; page += 1) {
      const body = await read<{ review?: { items: Review[]; itemPagination: { pageCount: number } }; items?: Review[]; itemPagination?: { pageCount: number } }>("annotations", {
        view: "review", aggregateJobs: "1", itemPageSize: "200", itemPage: String(page), itemCategory: category,
        storageStatus: "pending", recognitionSource: "ai", deferSelectionCounts: "1",
      });
      const result = (body.review ?? body) as { items: Review[]; itemPagination: { pageCount: number } };
      for (const row of result.items) if (["review_pending", "approved"].includes(row.status) && row.imageContentSha256) rows.set(`${row.skuCode}|${row.imageContentSha256}`, rows.get(`${row.skuCode}|${row.imageContentSha256}`) ?? row);
      if (page >= result.itemPagination.pageCount || enough([...rows.values()])) return [...rows.values()];
    }
  };
  const reviewedPrompts = async () => {
    const saved = JSON.parse(await readFile(promptFile, "utf8")) as ReviewedPrompt[];
    const chosen = all("--category");
    const unknown = chosen.filter((category) => !saved.some((prompt) => prompt.category === category));
    if (unknown.length) throw new Error(`没有审定的提示词：${unknown.join("、")}`);
    return saved.filter((prompt) => !chosen.length || chosen.includes(prompt.category));
  };
  if (mode === "backfill" && one("--revert")) {
    await call({ action: "revert_subcategory_backfill", auditId: one("--revert") });
  } else if (mode === "backfill") {
    for (let afterId: unknown = 0; afterId !== null;) {
      afterId = (await call({ action: "backfill_ranking_subcategories", startDate: one("--start"), endDate: one("--end"), dryRun, afterId })).nextAfterId;
    }
  } else if (mode === "totals") {
    await call({ action: "refresh_superseded_sku_totals", dryRun });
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
  } else if (mode === "prompts" && one("--rollback")) {
    if (dryRun) throw new Error("--rollback 需要同时加 --apply");
    await call({ action: "rollback_prompt", promptId: one("--rollback"), reason: "恢复上一版提示词" });
  } else if (mode === "prompts") {
    const body = await read<{ prompts: Array<{ id: string; category: string; status: string; version: number; segments: string[]; promptBody: string }> }>("annotations", {
      view: "workspace", itemPageSize: "10", aggregateJobs: "1" });
    for (const prompt of await reviewedPrompts()) {
      const active = body.prompts.find((item) => item.category === prompt.category && item.status === "active");
      const added = prompt.segments.filter((segment) => !active?.segments.includes(segment));
      const removed = (active?.segments ?? []).filter((segment) => !prompt.segments.includes(segment));
      if (removed.length) throw new Error(`${prompt.category} 的现有品类不在审定稿中：${removed.join("、")}`);
      const same = active?.promptBody === prompt.promptBody;
      pages.push({ category: prompt.category, addSegments: added, replaces: active ? { id: active.id, version: active.version } : null, unchanged: same });
      if (dryRun || same) continue;
      // Adding a subcategory makes the active prompt stale at once, so its replacement follows immediately.
      if (added.length) await call({ action: "save_subcategory_settings", category: prompt.category, renames: [], additions: prompt.segments });
      const created = await call({ action: "create_prompt", category: prompt.category, segments: prompt.segments,
        promptBody: prompt.promptBody, parentId: active?.id ?? "", source: "manual", changeNote: prompt.changeNote });
      await call({ action: "activate_prompt", promptId: String(created.id),
        // Run only after the user has approved the trial; later versions go through the accuracy check instead.
        explicitOverride: true, reason: `用户确认启用：${prompt.changeNote}` });
    }
  } else if (mode === "trial" && all("--category").length && one("--model")) {
    let failures = 0;
    const skus = new Set(all("--sku"));
    for (const prompt of await reviewedPrompts()) {
      const wanted = (found: Review[]) => found.filter((row) => skus.has(row.skuCode));
      const open = await openReviews(prompt.category, (found) => skus.size ? new Set(wanted(found).map((row) => row.skuCode)).size === skus.size : found.length >= 2_000);
      // One image per named SKU: the newest, as listed.
      const rows = skus.size ? [...new Map(wanted(open).reverse().map((row) => [row.skuCode, row])).values()] : open;
      const groups = new Map<string, Review[]>();
      for (const row of rows) { const key = row.reviewedSegment || row.aiSegment; groups.set(key, [...groups.get(key) ?? [], row]); }
      const sample: Review[] = [];
      for (let round = 0; sample.length < Math.min(TRIAL_SIZE, rows.length); round += 1) for (const group of groups.values()) if (group[round] && sample.length < TRIAL_SIZE) sample.push(group[round]!);
      if (dryRun) { pages.push({ category: prompt.category, modelCalls: sample.length }); continue; }
      for (const row of sample) {
        const before = { segment: row.reviewedSegment || row.aiSegment, priceType: row.reviewedPriceType, imagePriceCents: row.reviewedImagePriceCents };
        const after = await call({ action: "trial_prompt", modelId: one("--model"), promptBody: prompt.promptBody, segments: prompt.segments,
          skuCode: row.skuCode, productName: row.productName, brand: row.brand, imageUrl: row.sourceImageUrl }).catch((error: unknown) => {
            const failed = { failure: error instanceof Error ? error.message : String(error) }; pages.push(failed); return failed as Result; });
        pages.splice(-1, 1, { category: prompt.category, skuCode: row.skuCode, productName: row.productName, imageUrl: row.sourceImageUrl, before, after,
          changed: !after.failure && (before.segment !== after.segment || before.priceType !== after.priceType) });
        failures = after.failure ? failures + 1 : 0;
        if (failures >= TRIAL_FAILURES_MAX) {
          await mkdir(directory, { recursive: true });
          await writeJsonAtomic(receipt, { argv, pages });
          throw new Error(`连续 ${failures} 次试跑失败，已停止：${String(after.failure)}（回执 ${receipt}）`);
        }
      }
      await mkdir(directory, { recursive: true });
      await writeJsonAtomic(receipt, { argv, pages });
    }
  } else if (mode === "rerecognize" && all("--category").length) {
    for (const category of all("--category")) {
      // Only results of a full recognition: a fixed classification carries another marker or a reviewer.
      const rows = (await openReviews(category, () => false)).filter((row) => ["", "model_same_image"].includes(row.reviewedBy));
      if (dryRun) { pages.push({ category, modelCalls: rows.length }); continue; }
      for (let index = 0; index < rows.length; index += REJECT_BATCH) {
        await call({ action: "reject_reviews", scope: "classification", items: rows.slice(index, index + REJECT_BATCH).map(({ id, version }) => ({ id, version })) });
      }
    }
  } else {
    throw new Error("用法见文件开头：backfill、dedupe、prompts、trial 或 rerecognize");
  }
  const sum = (key: string) => pages.reduce((total, page) => total + Number(page[key] ?? 0), 0);
  if (mode === "prompts" || mode === "trial" || mode === "rerecognize") {
    return { mode, dryRun, modelCalls: dryRun ? sum("modelCalls") : undefined, rejected: sum("rejected"), detail: mode === "trial" && !dryRun ? undefined : pages, ...(dryRun ? {} : { receipt }) };
  }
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
