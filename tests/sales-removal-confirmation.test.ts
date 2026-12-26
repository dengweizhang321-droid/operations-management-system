import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";

import { importExecutionHttpStatus } from "../lib/http/api-error";

const source = (file: string) => readFile(path.resolve(file), "utf8");

test("an unconfirmed sales removal is a 409", () => {
  assert.equal(importExecutionHttpStatus({ ok: false, status: "rejected", code: "sales_scope_removal_unconfirmed" }), 409);
});

test("both sales routes forward the removal check only when the page sets it", async () => {
  const [direct, chunks, service] = await Promise.all([
    source("app/api/imports/sales/route.ts"),
    source("app/api/imports/sales/chunks/route.ts"),
    source("lib/sales/import-service.ts"),
  ]);
  assert.match(direct, /formData\?\.get\("checkRemoval"\) === "1"/);
  assert.match(direct, /\.\.\.\(checkRemoval \? \{ checkRemoval \} : \{\}\)/);
  assert.match(direct, /\.\.\.\(confirmRemovalToken \? \{ confirmRemovalToken \} : \{\}\)/);
  assert.match(chunks, /\.\.\.\(body\.checkRemoval === true \? \{ checkRemoval: true \} : \{\}\)/);
  assert.match(chunks, /typeof body\.confirmRemovalToken === "string"/);
  // Both when the session starts and when it completes.
  assert.equal(service.match(/\.\.\.\(input\.checkRemoval \? \{ checkRemoval: true \} : \{\}\)/g)?.length, 2);
  assert.match(service, /\.\.\.\(input\.confirmRemovalToken \? \{ confirmRemovalToken: input\.confirmRemovalToken \} : \{\}\)/);
  assert.match(service, /removedLines: payload\.removedLines/);
});

test("automatic sales imports never ask for the removal check", async () => {
  for (const file of ["tools/sales-import-runner.ts", "tools/erp-sales-automation.ts", "tools/jackyun-n8n-pipeline.ts"]) {
    assert.doesNotMatch(await source(file), /checkRemoval|confirmRemovalToken/, file);
  }
});

test("the import page confirms a sales removal and drops it when the range changes", async () => {
  const view = await source("app/import-module-view.tsx");
  assert.match(view, /formData\.append\("checkRemoval", "1"\)/);
  assert.match(view, /selectedSource === "sales" \? \{ checkRemoval: true/);
  assert.match(view, /importChunkedFile\(selectedFile, confirmRemovalToken\)/);
  assert.match(view, /这份文件比系统里已有的数据少，尚未导入/);
  assert.match(view, /pendingRemoval\?\.range === `\$\{dailyStartDate\}~\$\{dailyEndDate\}`/);
  assert.equal(view.match(/dropRemovalConfirmation\(\); \}\}/g)?.length, 2);
});
