import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { AiDraftSummary } from "../app/ai-draft-summary";
import { confirmPartialText } from "../lib/ai/draft-confirm";

test("every summary line is its own block and indents what wraps", () => {
  const html = renderToStaticMarkup(createElement(AiDraftSummary, { text: "影响：改状态\n\n备注：很长的文字" }));
  assert.equal(html.match(/padding-left:2em;text-indent:-2em/g)?.length, 3);
  assert.match(html, />影响：改状态<\/div>/);
});

test("both confirmation cards render the summary this way", async () => {
  for (const file of ["../app/ai-pending-drafts-bar.tsx", "../app/ai-projects-panel.tsx"]) {
    const source = await readFile(new URL(file, import.meta.url), "utf8");
    assert.match(source, /<AiDraftSummary text=\{d\.summary/, file);
  }
});

test("a partly successful batch says which failed and why", () => {
  const failures = [{ planId: "p4", name: "P4 直饮机", outcome: "failed", error: "不能将cancelled状态的备货计划更新为completed" }];
  assert.equal(
    confirmPartialText({ item: { receipt: { result: { updatedCount: 4, failures } } } }),
    "只完成了一部分：已更新 4 条，失败 1 条。\nP4 直饮机：不能将cancelled状态的备货计划更新为completed",
  );
  assert.equal(confirmPartialText({ item: { receipt: { result: { updatedCount: 5, failures: [] } } } }), "");
  assert.equal(confirmPartialText(null), "");
});

test("any other shortfall the server found is reported too", () => {
  assert.equal(
    confirmPartialText({ item: { shortfall: "群通知没有发出", receipt: { result: { ok: true } } } }),
    "没有全部成功：群通知没有发出。请核对后再决定是否补做。",
  );
});

test("both cards report it instead of plain success", async () => {
  for (const file of ["../app/ai-pending-drafts-bar.tsx", "../app/ai-projects-panel.tsx"]) {
    assert.match(await readFile(new URL(file, import.meta.url), "utf8"), /partial \|\| confirmFailureText/, file);
  }
});
