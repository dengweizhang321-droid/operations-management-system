#!/usr/bin/env node
/**
 * Pure-Mac Jackyun 5-table export + strict dry-run validation runner.
 *
 * Uses `workflow-vault` (macOS Keychain + isolated Chrome on port 9401) to establish
 * a Jackyun Direct API session, exports all 5 workbooks in canonical order
 * (`inventory`, `combos`, `sales`, `inventory_age`, `products`), and runs the full
 * official workbook/schema/row-count/sales-cost validation (`dryRun: true`) with
 * ZERO writes to PostgreSQL / Django.
 */

import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { workflowLocalDate } from "../lib/imports/local-time";
import { readJsonFile } from "../lib/jackyun/json-file";
import { jackyunModuleOrder } from "../lib/jackyun/post-download";
import {
  jackyunExportFirstPolicyVersion,
  jackyunExportOrder,
  newJackyunDateContext,
} from "../lib/jackyun/run-contract";
import { withJackyunRunLock } from "../lib/jackyun/run-lock";
import { requireJackyunCredentialReadiness } from "../lib/jackyun/windows-dpapi";
import { runApiExports } from "./jackyun-api-export";
import { readBoundHandoff, runImports, type JackyunExportFirstPlan } from "./jackyun-export-first-pipeline";

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

type Policy = {
  browser: {
    downloadDirectory: string;
    allowedDownloadHosts: string[];
  };
};

function parseRunIdArg(argv: string[]) {
  const idx = argv.indexOf("--run-id");
  if (idx >= 0 && argv[idx + 1]) return argv[idx + 1];
  const now = new Date();
  const stamp = now.toISOString().replace(/[-:]/g, "").replace(/\..+$/, "").replace("T", "-");
  return `mac-dryrun-${stamp}`;
}

async function main() {
  const args = process.argv.slice(2);
  const runId = parseRunIdArg(args);
  const validateOnly = args.includes("--validate-only");
  const today = workflowLocalDate(new Date());
  const yesterday = new Date(Date.parse(`${today}T00:00:00Z`) - 86_400_000).toISOString().slice(0, 10);
  const dateCtx = newJackyunDateContext();
  let planCreatedAt = new Date().toISOString();

  console.error(`[1/4] 核验 macOS 钥匙串凭据状态（jackyun）...`);
  await requireJackyunCredentialReadiness(projectRoot);

  const policy = await readJsonFile<Policy>(path.join(projectRoot, "config", "jackyun-export-first-policy.json"));
  const downloadDirectory = policy.browser.downloadDirectory;
  await mkdir(downloadDirectory, { recursive: true });

  const outputRoot = path.join(projectRoot, "outputs", "jackyun-api-exports");
  const eventRoot = path.join(projectRoot, "outputs", "jackyun-browser-events");
  const lockDir = path.join(projectRoot, ".runtime", "jackyun-mac-lock");

  await withJackyunRunLock({ lockDirectory: lockDir, runId, purpose: "mac_export_dryrun_verify" }, async (lock) => {
    if (!validateOnly) {
      console.error(`[2/4] 启动吉客云独立 Chrome（9401）建立直连会话并按序导出五表（runId=${runId}, 采集日=${today}, 销售截止=${yesterday}）...`);
      await runApiExports({
        ...dateCtx,
        runId,
        runDate: today,
        asOfDate: yesterday,
        outputRoot,
        eventRoot,
        downloadDirectory,
        assertOwned: lock.assertOwned,
        controllerVersion: 2,
        beforeModule: async (mod) => {
          console.error(`  -> 开始导出模块：${mod}`);
        },
        afterModule: async (mod) => {
          console.error(`  <- 模块导出与签收完成：${mod}`);
        },
      });
    } else {
      console.error(`[2/4] 复用已有导出文件（--validate-only, runId=${runId}）...`);
      const controllerState = await readJsonFile<{ modules?: Record<string, { preflightStartedAt?: string }> }>(
        path.join(outputRoot, runId, "api-controller-state.json"),
      );
      const timestamps = Object.values(controllerState.modules ?? {})
        .map((m) => m?.preflightStartedAt)
        .filter((t): t is string => typeof t === "string")
        .sort();
      if (timestamps[0]) {
        planCreatedAt = new Date(Date.parse(timestamps[0]) - 1_000).toISOString();
      }
    }

    const plan: JackyunExportFirstPlan = {
      ...dateCtx,
      version: 1,
      protocol: jackyunExportFirstPolicyVersion,
      executionId: `mac-verify-${runId}`,
      runId,
      runDate: today,
      asOfDate: yesterday,
      baseUrl: "http://127.0.0.1:3000",
      dryRun: true,
      stage: "exported",
      createdAt: planCreatedAt,
      updatedAt: new Date().toISOString(),
      exports: {},
    };

    console.error(`[3/4] 执行五表完整下载后校验（dryRun=true，零数据库写入）...`);
    await runImports(projectRoot, plan, policy as Parameters<typeof runImports>[2], true, { assertOwned: lock.assertOwned });

    console.error(`[4/4] 汇总五表文件与校验回执...`);
    const summary: Record<string, unknown> = {};
    for (const mod of jackyunModuleOrder) {
      const { handoff, receipt } = await readBoundHandoff(projectRoot, plan, policy as Parameters<typeof readBoundHandoff>[2], mod);
      const valAuditPath = path.join(
        projectRoot,
        "outputs",
        "jackyun-export-first-validation",
        runId,
        "audit",
        `${mod}.json`,
      );
      const audit = JSON.parse(await readFile(valAuditPath, "utf8")) as {
        status?: string;
        validation?: Record<string, unknown>;
      };
      summary[mod] = {
        filePath: handoff.filePath,
        bytes: receipt.bytes,
        sha256: receipt.fileSha256,
        expectedSourceRows: handoff.expectedSourceRows,
        validationStatus: audit.status ?? "unknown",
        validation: audit.validation ?? null,
      };
    }

    console.log(
      JSON.stringify(
        {
          ok: true,
          mode: "mac_export_and_dryrun_validation_only",
          databaseWritten: false,
          runId,
          runDate: today,
          asOfDate: yesterday,
          exportOrder: jackyunExportOrder,
          validationOrder: jackyunModuleOrder,
          modules: summary,
        },
        null,
        2,
      ),
    );
  });
}

main().catch((error: unknown) => {
  const message = error instanceof Error ? error.message : String(error);
  console.error(JSON.stringify({ ok: false, error: message }));
  process.exitCode = 1;
});
