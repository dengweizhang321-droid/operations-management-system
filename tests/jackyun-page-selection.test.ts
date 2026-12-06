import assert from "node:assert/strict";
import test from "node:test";
import { waitForUniqueJackyunLoginPage } from "../tools/jackyun-api-export";
import { classifyHourlyRetryFailure } from "../tools/n8n-hourly-retry-policy.mjs";

// J8kY2mQ5vR7sT4pN: the n8n workflow id for the (now retired) Jackyun five-
// dataset pipeline. Was exported as `jackyunWorkflowId` from the deleted
// lib/jackyun/preflight-recovery.ts; inlined here since this test only needs
// the literal id, not any of that module's removed recovery logic.
const jackyunWorkflowId = "J8kY2mQ5vR7sT4pN";

test("login page selection waits for two stable observations", async () => {
  const page = { url: () => "https://web.jackyun.com/home/mainframe_web_horizontal.html" };
  let calls = 0;
  const selected = await waitForUniqueJackyunLoginPage({ pages: () => calls++ === 0 ? [] : [page] }, { timeoutMs: 2_000, settleMs: 100 });
  assert.equal(selected, page);
  assert.ok(calls >= 3);
});

test("login page selection reports a bounded, observable ambiguity", async () => {
  const pages = [
    { url: () => "https://web.jackyun.com/home/mainframe_web_horizontal.html" },
    { url: () => "https://web.jackyun.com/home/mainframe_web_horizontal.html" },
  ];
  await assert.rejects(waitForUniqueJackyunLoginPage({ pages: () => pages }, { timeoutMs: 1_000, settleMs: 100 }), /API_LOGIN_PAGE_NOT_UNIQUE: eligible=2; total=2; blank=0; jackyun=2; other=0/);
});

test("page ambiguity and an unclosed prior run stop the hourly retry chain", () => {
  const result = classifyHourlyRetryFailure({ workflow: { id: jackyunWorkflowId }, execution: { mode: "webhook", error: "API_LOGIN_PAGE_NOT_UNIQUE" } });
  assert.deepEqual(result, { retry: false, reason: "manual_intervention_required" });
  const blocked = classifyHourlyRetryFailure({ workflow: { id: jackyunWorkflowId }, execution: { mode: "webhook", error: "原运行 n8n-export-first-4102 尚未闭合" } });
  assert.deepEqual(blocked, { retry: false, reason: "manual_intervention_required" });
});

test("login diagnostics exclude URLs, fragments, queries and foreign origins", async () => {
  const pages = [
    { url: () => "https://web.jackyun.com/?token=synthetic-secret#private" },
    { url: () => "about:blank" },
    { url: () => "https://private.invalid/customer" },
  ];
  await assert.rejects(waitForUniqueJackyunLoginPage({pages:()=>pages},{timeoutMs:1000,settleMs:100}), error => {
    assert.match(String(error), /eligible=2; total=3; blank=1; jackyun=1; other=1/);
    assert.doesNotMatch(String(error), /https|synthetic-secret|private|customer/);return true;
  });
});

test("zero or changing page identities cannot satisfy stable unique selection", async () => {
  for (const pages of [()=>[],()=>[{url:()=>"about:blank"}]]) {
    await assert.rejects(waitForUniqueJackyunLoginPage({pages},{timeoutMs:1000,settleMs:100}),/API_LOGIN_PAGE_NOT_UNIQUE/);
  }
});
