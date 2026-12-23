import { requireAppPrincipal, requireUnrestrictedDataScope, authorizationErrorResponse } from "@/lib/auth/authorization";
import { createDjangoInventoryService, INVENTORY_JD_SELF_OPERATED_PATH } from "@/lib/django/inventory-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { JD_SELF_OPERATED_MAX_FILE_BYTES, parseJdSelfOperatedWorkbook } from "@/lib/inventory/jd-self-operated-workbook";

const MAX_UPLOAD_BYTES = JD_SELF_OPERATED_MAX_FILE_BYTES + 1024 * 1024;
const MAX_PAYLOAD_BYTES = 30 * 1024 * 1024;
const operations = new Set([
  "monitor",
  "trend",
  "batches",
  "purchase_orders",
  "reconciliation",
  "logistics_bills",
  "logistics_reconciliation",
  "product_master",
]);
const queryKeys = new Set([
  "operation", "departmentId", "shopName", "warehouseName", "category", "networkType",
  "q", "goodsCode", "batchId", "view", "sort", "healthState", "page", "pageSize",
  "orderStatus", "dcName", "diffOnly", "rootType", "settlementState", "confirmStatus", "verifyStatus",
  "billType", "feeType", "billNo", "poNo",
]);
function fail(message: string): never { throw new PublicApiError(400, "invalid_request", message); }
const tooLarge = () => new PublicApiError(413, "payload_too_large", "请求超过安全上限");

async function boundedBody(request: Request) {
  if (Number(request.headers.get("content-length")) > MAX_UPLOAD_BYTES) throw tooLarge();
  const reader = request.body?.getReader();
  if (!reader) return fail("请求体不能为空");
  const chunks: Uint8Array[] = []; let length = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read(); if (done) break;
      length += value.byteLength;
      if (length > MAX_UPLOAD_BYTES) { await reader.cancel(); throw tooLarge(); }
      chunks.push(value);
    }
  } finally { reader.releaseLock(); }
  const bytes = new Uint8Array(length); let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  return bytes;
}
async function importPayload(request: Request, bytes: Uint8Array<ArrayBuffer>, contentType: string) {
  const form = await new Request(request.url, { method: "POST", headers: { "content-type": contentType }, body: bytes }).formData();
  if ([...form.keys()].some(key => key !== "file" && key !== "collectedAt") || form.getAll("file").length !== 1 || form.getAll("collectedAt").length > 1) fail("导入表单字段无效或重复");
  const file = form.get("file"), collectedAt = form.get("collectedAt");
  if (!(file instanceof File) || !/\.xlsx$/i.test(file.name)) return fail("请选择商智导出的原始XLSX文件");
  const source = await file.arrayBuffer();
  let parsed;
  try { parsed = parseJdSelfOperatedWorkbook(source, file.name); } catch (error) { return fail(error instanceof Error ? error.message : "报表解析失败"); }
  const rawFileHash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", source))].map(value => value.toString(16).padStart(2, "0")).join("");
  return { operation: "import", ...parsed, rawFileHash, fileName: file.name, ...(typeof collectedAt === "string" && collectedAt ? { collectedAt } : {}) };
}
async function handle(request: Request) {
  try {
    const method = request.method as "GET" | "POST" | "PATCH";
    const principal = await requireAppPrincipal(method === "GET" ? ["viewer", "analyst", "operator", "admin"] : ["admin"]);
    requireUnrestrictedDataScope(principal, "京东自营入仓监控");
    const params = new URL(request.url).searchParams;
    if ([...params.keys()].some(key => !queryKeys.has(key) || params.getAll(key).length > 1)) fail("查询参数未知或重复");
    if (method === "GET" ? !operations.has(params.get("operation") ?? "") : params.size > 0) fail("请选择有效的京东自营查询操作");
    let payload: Record<string, unknown> | undefined;
    if (method !== "GET") {
      const contentType = request.headers.get("content-type") ?? "", bytes = await boundedBody(request);
      if (method === "POST") {
        if (contentType.startsWith("multipart/form-data;")) {
          payload = await importPayload(request, bytes, contentType);
        } else if (contentType.includes("application/json")) {
          try { payload = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { fail("JSON请求格式无效"); }
          if (!payload || typeof payload !== "object" || Array.isArray(payload)) fail("请求体须为JSON对象");
          if (
            payload.operation !== "import_purchase_orders"
            && payload.operation !== "import_reconciliation"
            && payload.operation !== "import_logistics_bills"
            && payload.operation !== "import_product_master"
          ) {
            fail("不支持的京东自营 JSON 导入操作");
          }
        } else {
          throw new PublicApiError(415, "unsupported_media_type", "导入须使用文件表单或自营明细 JSON");
        }
      } else {
        try { payload = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); } catch { fail("JSON请求格式无效"); }
        if (!payload || typeof payload !== "object" || Array.isArray(payload)) fail("请求体须为JSON对象");
        payload = { ...payload, operation: "settings" };
      }
      if (new TextEncoder().encode(JSON.stringify(payload)).byteLength > MAX_PAYLOAD_BYTES) throw tooLarge();
    }
    const result = await createDjangoInventoryService().requestJson<Record<string, unknown>>(principal, {
      method, path: INVENTORY_JD_SELF_OPERATED_PATH, service: method === "GET" ? "reader" : "writer", rawQuery: params.toString(), payload,
    }, { signal: request.signal });
    return Response.json(result.data, { status: result.status, headers: { "cache-control": "no-store", "x-inventory-data-revision": result.revision } });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "京东自营入仓请求失败", { headers: { "cache-control": "no-store" } });
  }
}
export { handle as GET, handle as POST, handle as PATCH };
