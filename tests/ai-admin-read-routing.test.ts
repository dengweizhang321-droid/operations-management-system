import assert from "node:assert/strict";
import test from "node:test";
import { build } from "esbuild";

// Production splits AI HTTP across ai_reader and ai_writer Django processes.
// The reader database role cannot read chat receipts or Pi dispatches, so the
// admin model list and the cost summary must both be requested from the writer.
test("admin model list and cost summary GETs are sent to the writer service", async () => {
  const bundle = await build({
    entryPoints: ["lib/ai/django-route.ts"], bundle: true, write: false, platform: "node", format: "esm",
    plugins: [{ name: "admin-read-boundaries", setup(builder) {
      builder.onResolve({ filter: /^@\/(?:lib\/(?:auth\/authorization|django\/(?:ai-service|ai-stream)|ai\/page-context)|app\/api\/ai\/route-helpers)$/ }, args => ({ path: args.path, namespace: "boundary" }));
      builder.onLoad({ filter: /.*/, namespace: "boundary" }, args => {
        let contents: string;
        if (args.path.includes("authorization")) contents = `
          export const requireAppPrincipal = async () => ({email:'fixture@example.invalid',role:'admin',scope:null});
          export const requireUnrestrictedDataScope = () => {};`;
        else if (args.path.includes("ai-service")) contents = `
          export const isPublicAiPath = () => true;
          export const requestDjangoAi = async (_, input) => { globalThis.__aiServiceCalls.push({path: input.path, service: input.service}); return {status:200, revision:'1', data:{items:[]}}; };
          export const aiEnvironment = async () => ({});
          export const aiSha256 = async () => "0".repeat(64);`;
        else if (args.path.includes("ai-stream")) contents = `export const requestDjangoAiStream = () => {throw Error('unexpected stream')};`;
        else if (args.path.includes("page-context")) contents = `export const normalizeAiPageContext = value => value;`;
        else contents = `
          export const aiJsonResponse = (data, init) => Response.json(data, init);
          export const aiRouteErrorResponse = error => Response.json({error:String(error)}, {status:500});
          export const readAiJsonObject = request => request.json();
          export const requireAiSameOriginWrite = () => {};`;
        return { contents, loader: "js" };
      });
    } }],
  });
  const calls: Array<{ path: string; service?: string }> = [];
  (globalThis as unknown as { __aiServiceCalls: typeof calls }).__aiServiceCalls = calls;
  const route = await import(`data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString("base64")}`) as { forwardAiRequest(request: Request): Promise<Response> };
  for (const path of ["/api/ai/models", "/api/ai/model-costs", "/api/ai/network-settings", "/api/ai/customer-service-auto-analysis-settings"]) {
    const response = await route.forwardAiRequest(new Request("https://fixture.invalid" + path));
    assert.equal(response.status, 200, path);
  }
  assert.deepEqual(calls, [
    { path: "/api/ai/models", service: "writer" },
    { path: "/api/ai/model-costs", service: "writer" },
    { path: "/api/ai/network-settings", service: "writer" },
    { path: "/api/ai/customer-service-auto-analysis-settings", service: "writer" },
  ]);
});
