import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import test from "node:test";
import { validateToolArguments, validateToolRegistry } from "../lib/ai/tool-registry-contract";
import type { AppPrincipal } from "../lib/auth/authorization";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { url: "data:text/javascript,export const env={};", shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
});

const { aiToolRegistry, getAnthropicTools, getOpenAiTools, getVisibleToolCatalog } = await import(
  "../lib/ai/tool-registry"
);

const fullAutoTools = [
  "execute_inventory_plan_action",
  "execute_workflow_operation_action",
  "execute_auxiliary_config_action",
];

const admin: AppPrincipal = { email: "admin@example.com", displayName: "Admin", role: "admin", scope: null };
const scopedAdmin: AppPrincipal = {
  email: "scoped@example.com",
  displayName: "Scoped",
  role: "admin",
  scope: { warehouses: ["广东仓"], channels: [], platforms: [] },
};
const operator: AppPrincipal = { email: "op@example.com", displayName: "Op", role: "operator", scope: null };

test("full-auto governed write tools pass central registry validation and stay unscoped admin pi_business only", () => {
  validateToolRegistry(aiToolRegistry);
  for (const name of fullAutoTools) {
    const entry = aiToolRegistry.find(item => item.name === name);
    assert.ok(entry, `missing tool ${name}`);
    assert.equal(entry.risk, "write");
    assert.equal(entry.scopePolicy, "unscoped_only");
    assert.deepEqual(entry.allowedRoles, ["admin"]);
    assert.deepEqual(entry.execution.allowedSurfaces, ["pi_business"]);
    assert.equal(entry.execution.mode, "background_job");
    assert.ok(entry.shortDescription && Array.from(entry.shortDescription).length <= 120);
  }

  const adminPiBiz = getVisibleToolCatalog(admin, "pi_business").map(t => t.name);
  const adminOpenAi = getOpenAiTools(admin, "pi_business").map(t => t.function.name);
  const adminAnthropic = getAnthropicTools(admin, "pi_business").map(t => t.name);
  for (const name of fullAutoTools) {
    assert.ok(adminPiBiz.includes(name));
    assert.ok(adminOpenAi.includes(name));
    assert.ok(adminAnthropic.includes(name));
    assert.ok(!getVisibleToolCatalog(scopedAdmin, "pi_business").some(t => t.name === name));
    assert.ok(!getVisibleToolCatalog(operator, "pi_business").some(t => t.name === name));
    assert.ok(!getVisibleToolCatalog(admin, "ai_chat").some(t => t.name === name));
    assert.ok(!getVisibleToolCatalog(admin, "dingtalk_chat").some(t => t.name === name));
  }
});

test("execute_inventory_plan_action validates batch_create_plans arguments strictly", () => {
  const entry = aiToolRegistry.find(item => item.name === "execute_inventory_plan_action")!;
  validateToolArguments(
    {
      subAction: "batch_create_plans",
      title: "广东仓备货单",
      warehouse: "广东仓",
      buyer: "梁家明",
      status: "confirmed",
      items: [{ productCode: "ZG-NH-120", plannedQuantity: 10 }],
    },
    entry.inputSchema,
  );

  assert.throws(() =>
    validateToolArguments(
      {
        subAction: "batch_create_plans",
        title: "非法字段测试",
        unknownField: 123,
      },
      entry.inputSchema,
    ),
  );
  assert.throws(() =>
    validateToolArguments(
      {
        subAction: "delete_stock_snapshot",
        title: "篡改底表测试",
      },
      entry.inputSchema,
    ),
  );
});

test("submit_replenishment shares schema with DingTalk draft, allows 300 items, rejects 301, and documents cross-supplier merge", () => {
  const executeEntry = aiToolRegistry.find(item => item.name === "execute_inventory_plan_action")!;
  const draftEntry = aiToolRegistry.find(item => item.name === "prepare_inventory_plan_action_draft")!;
  assert.ok(executeEntry && draftEntry);
  assert.equal(draftEntry.inputSchema, executeEntry.inputSchema);

  const schema = executeEntry.inputSchema as {
    properties: {
      subAction: { description: string };
      items: { maxItems: number; description: string };
    };
  };
  assert.equal(schema.properties.items.maxItems, 300);
  assert.match(schema.properties.subAction.description, /一次1-300条/);
  assert.match(schema.properties.subAction.description, /跨多家供应商也自动合并/);
  assert.doesNotMatch(schema.properties.subAction.description, /一次1-20条/);
  assert.match(schema.properties.items.description, /batch_create_plans 为 1–200 条/);
  assert.match(schema.properties.items.description, /submit_replenishment 为 1–300 条/);
  assert.match(draftEntry.description, /submit_replenishment 一张草稿支持 1–300 个品项/);
  assert.match(draftEntry.description, /跨供应商自动合并/);
  assert.match(draftEntry.description, /其余备货动作.*维持一张草稿最多 20 个品项或计划、30 行清单/);

  const makeItems = (count: number) =>
    Array.from({ length: count }, (_, idx) => ({
      productCode: `ZG-TEST-${idx + 1}`,
      plannedQuantity: 10,
      buyer: "梁家明",
      expectedConsumptionDays: 30,
    }));

  validateToolArguments(
    {
      subAction: "submit_replenishment",
      title: "300项备货合单审批",
      buyer: "梁家明",
      expectedConsumptionDays: 30,
      items: makeItems(300),
    },
    draftEntry.inputSchema,
  );

  assert.throws(
    () =>
      validateToolArguments(
        {
          subAction: "submit_replenishment",
          title: "301项超限测试",
          buyer: "梁家明",
          expectedConsumptionDays: 30,
          items: makeItems(301),
        },
        draftEntry.inputSchema,
      ),
    /元素不能多于 300/,
  );
});
