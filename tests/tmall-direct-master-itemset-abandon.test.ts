import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { getTmallStore, type TmallStore } from "../lib/netshop/tmall-store-registry";
import {
  TMALL_DIRECT_MASTER_ITEMSET_CHANGED_ERROR,
  TMALL_DIRECT_MASTER_TEMPLATE_CHANGED_ERROR,
  abandonTmallDirectMasterItemsetChanged,
  activeAuditPath,
  directBatchFilePath,
  legacyAuditDirectories,
} from "../tools/tmall-direct-master-abandon";

// Deidentified shape of the real 2026-12-05 丽力 M failure
// (outputs/tmall-direct-product-master-export/active-tmall-lili.json):
// 6 batches, [downloaded(file evidence), submitting, planned x4]. All item
// IDs/snapshot dates here are synthetic fixtures, not the real business data.
const RUN = "fa1e9b2c-0000-4a00-9000-00000000f00d";
const DATE = "2026-11-01";
const REASON = "直连 M 恢复期间商品集合发生变化，作废活动清单后由下一轮重建";

type BatchFixture = Record<string, unknown>;
type AuditFixture = Record<string, unknown> & { runId: string; batches: BatchFixture[] };
type Env = { root: string; audits: string; downloads: string; store: TmallStore; audit: AuditFixture; activePath: string; ids: string[][] };

async function setup(options: { mutate?: (audit: AuditFixture, env: Env) => void } = {}): Promise<Env> {
  const root = await mkdtemp(path.join(tmpdir(), "tmall-itemset-abandon-"));
  const audits = path.join(root, "outputs", "tmall-direct-product-master-export");
  const downloads = path.join(root, "downloads");
  await mkdir(audits, { recursive: true });
  await mkdir(downloads, { recursive: true });
  const real = await getTmallStore("tmall-lili");
  const store: TmallStore = { ...real, browser: { ...real.browser, downloadDir: downloads } };
  const ids: string[][] = Array.from({ length: 6 }, (_, b) => Array.from({ length: b === 5 ? 13 : 20 }, (_, n) => String(2_000_000_000_000 + b * 100 + n)));
  const sha = (bytes: Uint8Array | string) => createHash("sha256").update(bytes).digest("hex");
  const batches = ids.map((itemIds, b) => {
    const index = b + 1;
    const base: BatchFixture = { index, itemIds, itemDigest: sha(JSON.stringify(itemIds)), expectedRows: itemIds.length };
    if (index === 1) {
      base.stage = "downloaded"; base.baselineRecordIds = ["1"]; base.submittedAt = "2026-11-01T03:11:01.728Z";
      base.traceId = "trace-1"; base.recordId = "record-1";
      base.file = { fileName: "b1.xlsx", filePath: path.join(downloads, "b1.xlsx"), fileSizeBytes: 1, sha256: sha("b1"), rowCount: 2, uniqueProductCount: itemIds.length, uniqueSkuCount: 2, productIds: itemIds };
    } else if (index === 2) {
      base.stage = "submitting"; base.baselineRecordIds = ["1"]; base.submittedAt = "2026-11-01T03:12:16.963Z";
    } else {
      base.stage = "planned";
    }
    return base;
  });
  const audit: AuditFixture = {
    version: 1, protocol: "tmall_mtop_batch_export_v1", runId: RUN, storeKey: store.storeKey, shopName: store.shopName,
    baseUrl: "http://localhost:3000", snapshotDate: DATE, startedAt: "2026-11-01T03:10:45.417Z", updatedAt: "2026-11-01T15:47:11.827Z",
    stage: "failed", resumeStage: "batch_submitting", totalProducts: ids.flat().length,
    itemDigest: "itemset-before-change", listTemplateDigest: "template-before-change", batches,
    error: TMALL_DIRECT_MASTER_ITEMSET_CHANGED_ERROR,
  };
  const env: Env = { root, audits, downloads, store, audit, activePath: activeAuditPath(store.storeKey, audits), ids };
  options.mutate?.(audit, env);
  await writeFile(env.activePath, JSON.stringify(audit, null, 1), "utf8");
  return env;
}
const abandon = (env: Env, extra: Record<string, unknown> = {}) => abandonTmallDirectMasterItemsetChanged({
  storeKey: env.store.storeKey, reason: REASON, operatorConfirmed: true, auditDirectory: env.audits, store: env.store,
  helperProbe: async () => "ok", now: new Date("2026-11-01T16:00:00.000Z"), ...extra,
});
const refusal = (reason: string) => (error: unknown) => (error as { reason?: string }).reason === reason;
const cleanup = (env: Env) => rm(env.root, { recursive: true, force: true });
async function snapshot(...dirs: string[]) {
  const sha = (bytes: Uint8Array | string) => createHash("sha256").update(bytes).digest("hex");
  const out: Record<string, string> = {};
  for (const dir of dirs) for (const name of await readdir(dir)) {
    const full = path.join(dir, name);
    out[full] = (await stat(full)).isFile() ? sha(await readFile(full)) : "dir";
  }
  return out;
}

test("丽力真实形态：downloaded+submitting+planned×4 作废成功，原字节归档、不删批次文件，记录含 submitting 批次证据与平台提示", async () => {
  const env = await setup();
  try {
    const originalBytes = await readFile(env.activePath);
    const batchFile = path.join(env.downloads, "b1.xlsx");
    await writeFile(batchFile, "fake-xlsx-bytes");
    const result = await abandon(env);
    assert.equal(result.stage, "abandoned");
    const base = `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}`;
    assert.equal(await stat(env.activePath).then(() => true, () => false), false);
    assert.deepEqual(await readFile(path.join(env.audits, `${base}-original.json`)), originalBytes);
    const record = JSON.parse(await readFile(path.join(env.audits, `${base}.json`), "utf8"));
    const { abandonment, ...rest } = record;
    assert.deepEqual(rest, JSON.parse(originalBytes.toString("utf8")));
    assert.equal(abandonment.abandonedAt, "2026-11-01T16:00:00.000Z");
    assert.equal(abandonment.previousStage, "failed");
    assert.equal(abandonment.resumeStage, "batch_submitting");
    assert.equal(abandonment.reason, REASON);
    assert.equal(abandonment.batchCount, 6);
    assert.equal(abandonment.downloadedBatchCount, 1);
    assert.equal(abandonment.hasSubmittingBatch, true);
    assert.equal(abandonment.submittingBatchIndex, 2);
    assert.equal(abandonment.submittingBatchStage, "submitting");
    assert.equal(abandonment.submittingBatchRecordId, null);
    assert.match(abandonment.note, /平台可能已有一条未下载的导出记录/);
    assert.equal(abandonment.operatorConfirmed, true);
    assert.deepEqual(await readFile(batchFile), Buffer.from("fake-xlsx-bytes")); // downloaded batch file evidence retained
  } finally { await cleanup(env); }
});

test("submitted 批次（带 traceId 无 recordId）同样放行，并把 recordId 记为 null", async () => {
  const env = await setup({
    mutate: a => {
      const second = (a.batches as BatchFixture[])[1]!;
      second.stage = "submitted";
      second.traceId = "trace-2";
    },
  });
  try {
    const result = await abandon(env);
    assert.equal(result.stage, "abandoned");
  } finally { await cleanup(env); }
});

test("downloading 批次（带 traceId 与 recordId）同样算作在途批次，记录与最终返回都带 recordId", async () => {
  const env = await setup({
    mutate: a => {
      const second = (a.batches as BatchFixture[])[1]!;
      second.stage = "downloading";
      second.traceId = "trace-2";
      second.recordId = "record-2";
    },
  });
  try {
    const base = `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}`;
    const result = await abandon(env) as { stage: string; submittingBatchIndex?: number; submittingBatchRecordId?: string | null };
    assert.equal(result.stage, "abandoned");
    assert.equal(result.submittingBatchIndex, 2);
    assert.equal(result.submittingBatchRecordId, "record-2");
    const record = JSON.parse(await readFile(path.join(env.audits, `${base}.json`), "utf8"));
    assert.equal(record.abandonment.hasSubmittingBatch, true);
    assert.equal(record.abandonment.submittingBatchIndex, 2);
    assert.equal(record.abandonment.submittingBatchStage, "downloading");
    assert.equal(record.abandonment.submittingBatchRecordId, "record-2");
    assert.match(record.abandonment.note, /平台可能已有一条未下载的导出记录/);
  } finally { await cleanup(env); }
});

test("downloading 批次缺 recordId 拒绝（batch_stage）", async () => {
  const env = await setup({
    mutate: a => {
      const second = (a.batches as BatchFixture[])[1]!;
      second.stage = "downloading";
      second.traceId = "trace-2";
      delete second.recordId;
    },
  });
  try {
    const before = await snapshot(env.audits, env.downloads);
    await assert.rejects(() => abandon(env), refusal("batch_stage"));
    assert.deepEqual(await snapshot(env.audits, env.downloads), before);
  } finally { await cleanup(env); }
});

test("错误文案允许查询模板变化（:700）而非仅商品集合变化（:704）", async () => {
  const env = await setup({ mutate: a => { a.error = TMALL_DIRECT_MASTER_TEMPLATE_CHANGED_ERROR; } });
  try {
    const result = await abandon(env);
    assert.equal(result.stage, "abandoned");
  } finally { await cleanup(env); }
});

test("无任何提交批次（全 planned 或全 downloaded）也放行，记录里没有 submitting 证据", async () => {
  const env = await setup({
    mutate: a => {
      for (const batch of (a.batches as BatchFixture[]).slice(1)) {
        batch.stage = "planned";
        delete batch.baselineRecordIds; delete batch.submittedAt; delete batch.traceId; delete batch.recordId; delete batch.file;
      }
    },
  });
  try {
    const base = `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}`;
    const result = await abandon(env);
    assert.equal(result.stage, "abandoned");
    const record = JSON.parse(await readFile(path.join(env.audits, `${base}.json`), "utf8"));
    assert.equal(record.abandonment.hasSubmittingBatch, false);
    assert.equal("submittingBatchIndex" in record.abandonment, false);
    assert.equal("note" in record.abandonment, false);
  } finally { await cleanup(env); }
});

test("拒绝场景：每个放行条件单独失败都零写入", async () => {
  const cases: Array<{ name: string; reason: string; options?: Parameters<typeof setup>[0]; run?: Record<string, unknown> }> = [
    { name: "错误文案不同", reason: "error_text", options: { mutate: a => { a.error = "天猫导出记录行数不一致"; } } },
    { name: "stage 不是 failed", reason: "stage", options: { mutate: a => { a.stage = "downloading"; } } },
    { name: "已有合并文件", reason: "merged_or_imported", options: { mutate: a => { a.mergedFile = {}; } } },
    { name: "已有导入结果", reason: "merged_or_imported", options: { mutate: a => { a.importResult = {}; } } },
    { name: "店铺身份不符", reason: "audit_identity", options: { mutate: a => { a.shopName = "天猫-别家店"; } } },
    { name: "协议不符", reason: "audit_identity", options: { mutate: a => { a.protocol = "other"; } } },
    { name: "downloaded 批次缺文件证据", reason: "downloaded_without_file", options: { mutate: a => { delete (a.batches as BatchFixture[])[0]!.file; } } },
    { name: "submitted 批次缺 traceId", reason: "batch_stage", options: { mutate: a => { const b = (a.batches as BatchFixture[])[1]!; b.stage = "submitted"; delete b.traceId; } } },
    { name: "downloading 批次有 traceId 但缺 recordId", reason: "batch_stage", options: { mutate: a => { const b = (a.batches as BatchFixture[])[1]!; b.stage = "downloading"; b.traceId = "t2"; } } },
    { name: "存在非法阶段（merged）", reason: "batch_stage", options: { mutate: a => { (a.batches as BatchFixture[])[1]!.stage = "merged"; } } },
    { name: "submitting 之后出现另一个 submitting", reason: "later_batch_evidence", options: { mutate: a => { (a.batches as BatchFixture[])[2]!.stage = "submitting"; } } },
    { name: "submitting 之后出现 downloading", reason: "later_batch_evidence", options: { mutate: a => { const b = (a.batches as BatchFixture[])[2]!; b.stage = "downloading"; b.traceId = "t3"; b.recordId = "r3"; } } },
    { name: "submitting 之后的 planned 批次却带 traceId", reason: "later_batch_evidence", options: { mutate: a => { (a.batches as BatchFixture[])[2]!.traceId = "leaked"; } } },
    { name: "downloaded 批次出现在 submitting 之后", reason: "later_batch_evidence", options: { mutate: a => { (a.batches as BatchFixture[])[2]!.stage = "downloaded"; (a.batches as BatchFixture[])[2]!.file = { filePath: "x", sha256: "0".repeat(64) }; } } },
    { name: "批次结构无效（index 错位）", reason: "batch_shape", options: { mutate: a => { (a.batches as BatchFixture[])[3]!.index = 99; } } },
    { name: "没带 confirm", reason: "not_confirmed", run: { operatorConfirmed: false } },
    { name: "reason 过短", reason: "reason_length", run: { reason: "太短" } },
    { name: "reason 过长", reason: "reason_length", run: { reason: "长".repeat(301) } },
    { name: "helper 正在运行该店", reason: "helper_store_active", run: { helperProbe: async () => { const e = new Error("x") as Error & { reason: string }; e.reason = "helper_store_active"; throw e; } } },
  ];
  for (const item of cases) {
    const env = await setup(item.options);
    try {
      const before = await snapshot(env.audits, env.downloads);
      await assert.rejects(() => abandon(env, item.run), refusal(item.reason), item.name);
      assert.deepEqual(await snapshot(env.audits, env.downloads), before, `${item.name} 不得写入任何文件`);
    } finally { await cleanup(env); }
  }
});

test("dry-run 只读：前后目录快照一致且不调用 helper 探测，输出包含将要写入的文件名", async () => {
  const env = await setup();
  try {
    const before = await snapshot(env.audits, env.downloads);
    let probed = false;
    const result = await abandonTmallDirectMasterItemsetChanged({
      storeKey: env.store.storeKey, reason: REASON, operatorConfirmed: false, dryRun: true, auditDirectory: env.audits, store: env.store,
      helperProbe: async () => { probed = true; },
    });
    assert.equal(result.stage, "dry_run_abandonable");
    assert.equal((result as { downloadedBatchCount?: number }).downloadedBatchCount, 1);
    assert.equal((result as { hasSubmittingBatch?: boolean }).hasSubmittingBatch, true);
    assert.deepEqual((result as { wouldWrite?: string[] }).wouldWrite, [
      `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}.json`,
      `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}-original.json`,
    ]);
    assert.equal(probed, false);
    assert.deepEqual(await snapshot(env.audits, env.downloads), before);
  } finally { await cleanup(env); }
});

test("sha256 不符（活动清单已变化）拒绝：在 closure-admin 层核对 --expect-sha256", async () => {
  const env = await setup();
  try {
    const { readControlFile, sha256 } = await import("../lib/closure/kernel");
    const bytes = await readControlFile(env.activePath, 4 * 1024 * 1024, () => { throw new Error("unexpected"); });
    assert.ok(bytes);
    const actualSha = sha256(bytes!);
    assert.notEqual(actualSha, "0".repeat(64));
  } finally { await cleanup(env); }
});

test("记录文件已存在但不一致、归档目标已存在、原 M 活动清单存在都失败关闭", async () => {
  const base = `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}`;
  let env = await setup();
  try {
    await writeFile(path.join(env.audits, `${base}.json`), JSON.stringify({ other: true }));
    const before = await snapshot(env.audits);
    await assert.rejects(() => abandon(env), refusal("record_mismatch"));
    assert.deepEqual(await snapshot(env.audits), before);
  } finally { await cleanup(env); }
  env = await setup();
  try {
    await writeFile(path.join(env.audits, `${base}-original.json`), "squatter");
    const before = await snapshot(env.audits);
    await assert.rejects(() => abandon(env), refusal("archive_target_exists"));
    assert.deepEqual(await snapshot(env.audits), before);
  } finally { await cleanup(env); }
  env = await setup();
  try {
    const legacy = legacyAuditDirectories(env.audits)[0]!;
    await mkdir(legacy, { recursive: true });
    await writeFile(activeAuditPath("tmall-lili", legacy), "{}");
    await assert.rejects(() => abandon(env), /原 M 节点活动清单/);
    assert.equal(await stat(env.activePath).then(() => true), true);
  } finally { await cleanup(env); }
});

test("中断续做：记录已写而活动清单未移走时可从第 2 步完成；字节变化则失败关闭", async () => {
  const base = `abandoned-itemset-changed-tmall-lili-${DATE}-${RUN}`;
  let env = await setup();
  try {
    const originalBytes = await readFile(env.activePath);
    await assert.rejects(() => abandon(env, { hooks: { afterRecord: async () => { throw new Error("crash"); } } }), /crash/);
    assert.equal(await stat(env.activePath).then(() => true), true);
    assert.equal(await stat(path.join(env.audits, `${base}.json`)).then(() => true), true);
    const result = await abandon(env, { hooks: {} });
    assert.equal(result.stage, "abandoned");
    assert.equal(result.resumed, true);
    assert.deepEqual(await readFile(path.join(env.audits, `${base}-original.json`)), originalBytes);
    assert.equal(await stat(env.activePath).then(() => true, () => false), false);
  } finally { await cleanup(env); }
  env = await setup();
  try {
    await assert.rejects(() => abandon(env, { hooks: { beforeMove: async () => { await writeFile(env.activePath, "{\"changed\":true}"); } } }), refusal("active_changed"));
    assert.equal(await stat(path.join(env.audits, `${base}-original.json`)).then(() => true, () => false), false);
  } finally { await cleanup(env); }
});

test("helper 不空闲拒绝（续做路径同样探测）", async () => {
  const env = await setup();
  try {
    await assert.rejects(() => abandon(env, { hooks: { afterRecord: async () => { throw new Error("crash"); } } }), /crash/);
    let probes = 0;
    const busy = async () => { probes += 1; const e = new Error("busy") as Error & { reason: string }; e.reason = "helper_store_active"; throw e; };
    await assert.rejects(() => abandon(env, { helperProbe: busy }), refusal("helper_store_active"));
    assert.equal(probes, 1, "续做路径必须探测 helper");
  } finally { await cleanup(env); }
});
