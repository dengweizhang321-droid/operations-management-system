import {
  authorizationErrorResponse,
  requireAppPrincipal,
  requireUnrestrictedDataScope,
} from "@/lib/auth/authorization";
import { requestMarketBenchmarkGroups } from "@/lib/django/market-service";
import { PublicApiError, safeApiErrorResponse } from "@/lib/http/api-error";
import { readBoundedJsonObject } from "@/lib/http/bounded-json";

type JsonRecord = Record<string, unknown>;
const MAX_BODY_BYTES = 256 * 1024;

function decodeBase64(b64: string): Uint8Array<ArrayBuffer> {
  const binary = atob(b64);
  const buffer = new ArrayBuffer(binary.length);
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

export async function GET(request: Request) {
  try {
    const principal = await requireAppPrincipal(["viewer", "analyst", "operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组");
    const params = new URL(request.url).searchParams;
    const isExport = params.get("export")?.trim().toLowerCase() === "xlsx";
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "GET", query: params },
      { signal: request.signal },
    );
    if (isExport) {
      const base64 = typeof result.data.base64 === "string" ? result.data.base64 : "";
      const fileName = typeof result.data.fileName === "string" ? result.data.fileName : "benchmark-group.xlsx";
      if (!base64) {
        throw new PublicApiError(503, "service_unavailable", "对标组导出文件生成为空");
      }
      const bytes = decodeBase64(base64);
      const safeAsciiName = fileName.replace(/[^A-Za-z0-9._-]/g, "_");
      return new Response(bytes, {
        status: 200,
        headers: {
          "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          "content-disposition": `attachment; filename="${safeAsciiName}"; filename*=UTF-8''${encodeURIComponent(fileName)}`,
          "cache-control": "no-store",
          "x-market-data-revision": result.revision,
        },
      });
    }
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "读取市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function POST(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组写入");
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "POST", payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "创建市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function PATCH(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组更新");
    const payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "PATCH", payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "更新市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}

export async function DELETE(request: Request) {
  try {
    const principal = await requireAppPrincipal(["operator", "admin"]);
    requireUnrestrictedDataScope(principal, "市场对标组删除");
    const params = new URL(request.url).searchParams;
    let payload: JsonRecord | undefined;
    if (!params.get("groupId")) {
      payload = await readBoundedJsonObject(request, MAX_BODY_BYTES);
    }
    const result = await requestMarketBenchmarkGroups<JsonRecord>(
      principal,
      { method: "DELETE", query: params, payload },
      { signal: request.signal },
    );
    return Response.json(result.data, {
      status: result.status,
      headers: {
        "cache-control": "no-store",
        "x-market-data-revision": result.revision,
      },
    });
  } catch (error) {
    return authorizationErrorResponse(error) ?? safeApiErrorResponse(error, "删除市场对标组失败", {
      headers: { "cache-control": "no-store" },
    });
  }
}
