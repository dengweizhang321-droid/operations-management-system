import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import { executeToolCallWithRegistry, getToolsForPrincipal, type AiToolEntry } from "../lib/ai/tool-registry-contract";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { url: "data:text/javascript,export const env={};", shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const { aiToolRegistry } = await import("../lib/ai/tool-registry");

test("DingTalk opt-in explicitly covers all business modules with read-only tools", () => {
  const admin = { email: "fixture@example.invalid", displayName: "Fixture", role: "admin" as const, scope: null };
  const analyst = { email: "analyst@example.invalid", displayName: "Analyst", role: "analyst" as const, scope: null };
  const admitted = getToolsForPrincipal(admin, "dingtalk_chat", aiToolRegistry);
  const names = admitted.map((entry) => entry.name).sort();
  assert.deepEqual(names, [
    "describe_system_datasets",
    "generate_business_file",
    "get_automation_run_status",
    "get_bi_cockpit",
    "get_customer_service_conversations",
    "get_daily_work_traces",
    "get_data_freshness",
    "get_finance_page_data",
    "get_import_status",
    "get_inventory_health",
    "get_inventory_page_data",
    "get_jd_cs_manager",
    "get_jd_hot_keywords",
    "get_jd_self_operated_reconciliation",
    "get_jd_sku_keyword_ranks",
    "get_market_benchmark_groups",
    "get_market_brand_analysis",
    "get_market_filter_options",
    "get_market_overview",
    "get_market_pending_review_summary",
    "get_market_price_band_analysis",
    "get_market_sku_trend",
    "get_market_top_ranking_items",
    "get_market_workspace_data",
    "get_netshop_erp_comparison",
    "get_netshop_insights_context",
    "get_netshop_page_data",
    "get_netshop_performance",
    "get_netshop_product_detail",
    "get_netshop_product_insights",
    "get_netshop_promotion_insights",
    "get_netshop_promotion_object_detail",
    "get_operating_settings_summary",
    "get_product_performance",
    "get_sales_category_analysis",
    "get_sales_shop_detail",
    "get_sales_summary",
    "get_system_autoimport_status",
    "get_system_dataset_records",
    "get_workflow_page_data",
    "list_my_agent_jobs",
    "list_my_agent_workflows",
    "list_replenishment_plans",
    "lookup_erp_goods_by_jd_sku",
    "lookup_erp_product_master",
    "prepare_auxiliary_config_action_draft",
    "prepare_dingtalk_action_draft",
    "prepare_inventory_plan_action_draft",
    "prepare_workflow_operation_action_draft",
    "query_dingtalk_workspace",
    "query_system_dataset",
    "read_skill_reference",
    "run_pandas_analysis",
    "search_system_data",
  ].sort());
  const analystNames = getToolsForPrincipal(analyst, "dingtalk_chat", aiToolRegistry).map((entry) => entry.name).sort();
  for (const required of ["get_jd_cs_manager", "get_jd_hot_keywords", "get_jd_sku_keyword_ranks", "read_skill_reference"]) {
    assert.ok(analystNames.includes(required), `analyst must see ${required} on dingtalk_chat`);
  }
  for (const adminOnly of [
    "generate_business_file",
    "get_daily_work_traces",
    "get_system_autoimport_status",
    "prepare_auxiliary_config_action_draft",
    "prepare_dingtalk_action_draft",
    "prepare_inventory_plan_action_draft",
    "prepare_workflow_operation_action_draft",
    "query_dingtalk_workspace",
  ]) {
    assert.equal(analystNames.includes(adminOnly), false, `analyst must not see admin-only ${adminOnly} on dingtalk_chat`);
  }
  for (const entry of admitted) {
    assert.equal(entry.risk, "read_only", `${entry.name} must be read_only on dingtalk_chat`);
  }
  for (const forbidden of ["search_personal_memory", "search_system_knowledge", "web_search", "web_fetch", "prepare_pi_work_plan"]) {
    assert.equal(names.includes(forbidden), false, `${forbidden} must never be exposed on dingtalk_chat`);
  }
});

test("a model cannot execute a web-only tool from the DingTalk surface", async () => {
  let executed = false;
  const entry: AiToolEntry = {
    name: "search_personal_memory", title: "Private", description: "Private",
    risk: "read_only", annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    allowedRoles: ["admin"], scopePolicy: "unscoped_only",
    inputSchema: { type: "object", properties: {}, additionalProperties: false },
    execution: { environment: "worker_inline", mode: "direct", allowedSurfaces: ["ai_chat"], timeoutMs: 1000, maxResultCharacters: 1000, maxCallsPerRequest: 1 },
    handler: async () => { executed = true; return {}; },
  };
  const result = await executeToolCallWithRegistry(entry.name, {}, {
    principal: { email: "fixture@example.invalid", displayName: "Fixture", role: "admin", scope: null },
    surface: "dingtalk_chat", requestId: "ding-fixture",
  }, { entries: [entry], audit: async () => {} });
  assert.equal(result.ok, false);
  assert.equal(executed, false);
});
