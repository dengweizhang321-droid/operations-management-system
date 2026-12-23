import { RegistryToolError, type AiToolExecutionContext } from "@/lib/ai/tool-registry-contract";

/**
 * Thin, never-actually-reached handler for the tool-registry's own schema
 * declaration. The real execution path never calls this: a Pi session's
 * model tool calls are dispatched entirely inside Django
 * (backend/ai_assistant/pi_gateway.py's `_tool()` dispatches
 * name in pi_network.TOOLS directly to pi_network.run_command (and the browser_*
 * tools in pi_browser.TOOLS to pi_browser.run_command), the same way
 * pi_native.TOOLS and pi_business.TOOLS already bypass this handler), and a
 * Codex session's MCP tools/call goes through pi_codex.mcp() the same way.
 * This exists only so lib/ai/tool-registry.ts stays the single declared
 * source of each tool's name/schema/risk/roles; the `forbidden` guard below
 * matches callPiNativeTool's own guard so a stray direct call (outside the
 * signed internal Pi gateway) is refused rather than silently a no-op.
 */
export async function callPiNetworkTool(name: string, _args: Record<string, unknown>, context: AiToolExecutionContext): Promise<Record<string, unknown>> {
  void _args;
  if (context.surface !== "pi_business" || !context.persistentPiGateway || !context.providerCallId) {
    throw new RegistryToolError("forbidden", `${name} 只能通过当前 Pi 持久任务入口调用。`);
  }
  throw new RegistryToolError("forbidden", `${name} 由 Django 网关直接派发，不经过此注册表 handler。`);
}
