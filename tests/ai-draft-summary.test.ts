import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { AiDraftSummary } from "../app/ai-draft-summary";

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
