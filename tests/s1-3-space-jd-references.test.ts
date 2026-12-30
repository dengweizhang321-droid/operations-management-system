import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { register } from "node:module";
import test from "node:test";
import { deflateSync } from "node:zlib";

import type { AppPrincipal } from "../lib/auth/authorization";
import { NETSHOP_VERIFY_JD_PRODUCT_IMAGE_PATH } from "../lib/django/netshop-service";
import {
  normalizeAllowedJdProductImageUrl,
  sniffNetshopProductImage,
} from "../lib/netshop/product-image-assets";

type MockR2Object = {
  body: ReadableStream<Uint8Array>;
  size: number;
  httpEtag: string;
  httpMetadata?: { contentType?: string };
  customMetadata?: Record<string, string>;
  arrayBuffer(): Promise<ArrayBuffer>;
};

const r2Objects = new Map<string, { bytes: Uint8Array; mimeType: string; sha256: string }>();
const mockState = {
  email: "jd-op@example.test",
  user: {} as Record<string, unknown>,
  netshopHandler: null as null | ((url: URL, init?: RequestInit) => Response | Promise<Response>),
};

(globalThis as typeof globalThis & { __s13Mock?: unknown }).__s13Mock = {
  env: {
    TERUISI_RUNTIME_ENV: "production",
    SALES_IMPORT_FILES: {
      async get(key: string): Promise<MockR2Object | null> {
        const entry = r2Objects.get(key);
        if (!entry) return null;
        return {
          body: new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(entry.bytes);
              controller.close();
            },
          }),
          size: entry.bytes.byteLength,
          httpEtag: `"${entry.sha256.slice(0, 16)}"`,
          httpMetadata: { contentType: entry.mimeType },
          customMetadata: { sha256: entry.sha256 },
          async arrayBuffer() {
            return entry.bytes.slice().buffer;
          },
        };
      },
    },
  },
  state: mockState,
};

const stubs = {
  "cloudflare:workers": "data:text/javascript,export const env=globalThis.__s13Mock.env;",
  "next/headers":
    "data:text/javascript,export async function headers(){return new Headers({host:'localhost:3000','oai-authenticated-user-email':globalThis.__s13Mock.state.email});}export async function cookies(){return {get(){},getAll(){return []}};}",
};
register(
  `data:text/javascript,${encodeURIComponent(`
    const stubs = ${JSON.stringify(stubs)};
    export async function resolve(specifier, context, nextResolve) {
      return Object.hasOwn(stubs, specifier) ? { url: stubs[specifier], shortCircuit: true } : nextResolve(specifier, context);
    }
  `)}`,
);

const ACCESS_READER = "http://127.0.0.1:18201";
const NETSHOP_READER = "http://127.0.0.1:18203";
const NETSHOP_WRITER = "http://127.0.0.1:18204";
process.env.TERUISI_DJANGO_ACCESS_CONTROL_READER_BASE_URL = ACCESS_READER;
process.env.TERUISI_DJANGO_ACCESS_CONTROL_WRITER_BASE_URL = "http://127.0.0.1:18202";
process.env.TERUISI_DJANGO_NETSHOP_READER_BASE_URL = NETSHOP_READER;
process.env.TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL = NETSHOP_WRITER;
process.env.TERUISI_DJANGO_INTERNAL_SECRET = "s1-3-space-jd-references-test-secret-32-bytes!!";

globalThis.fetch = async (input: string | URL | Request, init?: RequestInit) => {
  const urlStr = String(input instanceof Request ? input.url : input);
  const url = new URL(urlStr);
  if (urlStr === `${ACCESS_READER}/api/access-control/principal/resolve`) {
    return Response.json(
      { user: mockState.user },
      { headers: { "x-access-control-revision": "1:aaaaaaaaaaaa" } },
    );
  }
  if (url.origin === NETSHOP_READER && mockState.netshopHandler) {
    return mockState.netshopHandler(url, init);
  }
  throw new Error(`Unexpected globalThis.fetch call to ${urlStr}`);
};

function makeValidPngBytes(width = 1, height = 1): Uint8Array<ArrayBuffer> {
  function chunk(type: string, data: Buffer) {
    const len = Buffer.alloc(4);
    len.writeUInt32BE(data.length, 0);
    return Buffer.concat([len, Buffer.from(type, "ascii"), data, Buffer.alloc(4)]);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8;
  ihdr[9] = 2;
  const idat = deflateSync(Buffer.from([0, 255, 0, 0]));
  return Uint8Array.from(
    Buffer.concat([
      Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
      chunk("IHDR", ihdr),
      chunk("IDAT", idat),
      chunk("IEND", Buffer.alloc(0)),
    ]),
  );
}

function makeMinimalValidJpegBytes(width = 2, height = 2): Uint8Array<ArrayBuffer> {
  return Uint8Array.from([
    0xff, 0xd8, // SOI
    0xff, 0xc0, 0x00, 0x0b, 0x08,
    (height >> 8) & 0xff, height & 0xff,
    (width >> 8) & 0xff, width & 0xff,
    0x01, 0x01, 0x11, 0x00, // SOF0
    0xff, 0xda, 0x00, 0x08, 0x01, 0x01, 0x00, 0x00, 0x3f, 0x00, // SOS
    0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, // scan padding (>=32 total bytes)
    0xff, 0xd9, // EOI
  ]);
}

function sha256Hex(bytes: Uint8Array): string {
  return createHash("sha256").update(bytes).digest("hex");
}

const ADMIN_PRINCIPAL: AppPrincipal = {
  email: "admin@example.test",
  displayName: "Admin",
  role: "admin",
  scope: null,
};

const JD_ONLY_PRINCIPAL: AppPrincipal = {
  email: "jd@example.test",
  displayName: "JD Operator",
  role: "operator",
  scope: { platforms: ["京东"], channels: [], warehouses: [] },
};

const TMALL_ONLY_PRINCIPAL: AppPrincipal = {
  email: "tmall@example.test",
  displayName: "Tmall Operator",
  role: "operator",
  scope: { platforms: ["天猫"], channels: [], warehouses: [] },
};

test("normalizeAllowedJdProductImageUrl upgrades safe JD CDN URLs and blocks SSRF/traversal vectors", () => {
  assert.equal(
    normalizeAllowedJdProductImageUrl("  http://img10.360buyimg.com/n0/jfs/t1/12345/a.jpg  "),
    "https://img10.360buyimg.com/n0/jfs/t1/12345/a.jpg",
  );
  assert.equal(
    normalizeAllowedJdProductImageUrl("//img1.360buyimg.com/n1/s800x800_jfs/t1/abc.png"),
    "https://img1.360buyimg.com/n1/s800x800_jfs/t1/abc.png",
  );
  assert.equal(
    normalizeAllowedJdProductImageUrl("HTTP://M.360BUYIMG.COM/mobilecms/s750x750_jfs/t1/xyz.webp?avif=0"),
    "https://m.360buyimg.com/mobilecms/s750x750_jfs/t1/xyz.webp?avif=0",
  );

  const blocked = [
    "",
    "   ",
    "ftp://img10.360buyimg.com/n0/a.jpg",
    "file:///etc/passwd",
    "http://127.0.0.1/n0/a.jpg",
    "https://169.254.169.254/latest/meta-data/",
    "https://[::1]/n0/a.jpg",
    "https://evil-360buyimg.com/n0/a.jpg",
    "https://360buyimg.com.evil.com/n0/a.jpg",
    "https://sub.img10.360buyimg.com/n0/a.jpg",
    "https://img100.360buyimg.com/n0/a.jpg",
    "https://img１0.360buyimg.com/n0/a.jpg",
    "https://img10.360buyimg.com:8080/n0/a.jpg",
    "https://img10.360buyimg.com:443/n0/a.jpg",
    "https://user:pass@img10.360buyimg.com/n0/a.jpg",
    "https://user@img10.360buyimg.com/n0/a.jpg",
    "https://img10.360buyimg.com/n0/a.jpg#fragment",
    "https://img10.360buyimg.com/n0/../secret.jpg",
    "https://img10.360buyimg.com/n0/%2e%2e/secret.jpg",
    "https://img10.360buyimg.com/n0/..%2fsecret.jpg",
    "https://img10.360buyimg.com/n0/./a.jpg",
    "https://img10.360buyimg.com/n0\\a.jpg",
    "https://img10.360buyimg.com/n0/%5ca.jpg",
    "https://img10.360buyimg.com/n0/a b.jpg",
    "https://img10.360buyimg.com/n0/a\nb.jpg",
    "https://img10.360buyimg.com/",
    "https://img10.360buyimg.com",
    `https://img10.360buyimg.com/n0/${"a".repeat(500)}.jpg`,
  ];
  for (const candidate of blocked) {
    assert.equal(normalizeAllowedJdProductImageUrl(candidate), null, `expected blocked: ${candidate}`);
  }
});

test("sniffNetshopProductImage accepts real PNG/JPEG and rejects disguised HTML/SVG or pixel bombs", () => {
  const png = makeValidPngBytes(4, 4);
  assert.deepEqual(sniffNetshopProductImage(png), { mimeType: "image/png", extension: "png" });

  const jpg = makeMinimalValidJpegBytes(8, 8);
  assert.deepEqual(sniffNetshopProductImage(jpg), { mimeType: "image/jpeg", extension: "jpg" });

  assert.throws(() => sniffNetshopProductImage(new TextEncoder().encode("<html><body>evil</body></html>")));
  assert.throws(() => sniffNetshopProductImage(new TextEncoder().encode("<svg xmlns='http://www.w3.org/2000/svg'/>")));
  assert.throws(() => sniffNetshopProductImage(makeValidPngBytes(20_000, 20_000)));
});

test("hydrateSpaceReferencePayloads enforces permissions, DB verification, redirect block, streaming 413, and binary sniffing", async () => {
  const { hydrateSpaceReferencePayloads } = await import("../lib/ai/space-reference-bytes");
  const pngBytes = makeValidPngBytes(10, 10);
  const pngHash = sha256Hex(pngBytes);
  const jpgBytes = makeMinimalValidJpegBytes(12, 12);
  const jpgHash = sha256Hex(jpgBytes);

  // 1. Tmall-only account cannot hydrate JD CDN reference (403)
  let verifyCalled = false;
  let cdnCalled = false;
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(
        TMALL_ONLY_PRINCIPAL,
        [{ source: "own_sku", imageUrl: "https://img10.360buyimg.com/n0/jfs/t1/1.png", label: "JD" }],
        undefined,
        {
          netshopService: {
            async request() {
              verifyCalled = true;
              throw new Error("should not call verify");
            },
          },
          fetchImpl: async () => {
            cdnCalled = true;
            throw new Error("should not fetch CDN");
          },
        },
      ),
    { status: 403, code: "access_denied" },
  );
  assert.equal(verifyCalled, false);
  assert.equal(cdnCalled, false);

  // 2. Unverified arbitrary 360buyimg.com URL returns 404 from DB check and never fetches CDN
  cdnCalled = false;
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(
        JD_ONLY_PRINCIPAL,
        [{ source: "own_sku", imageUrl: "https://img10.360buyimg.com/n0/evil.jpg", label: "Evil" }],
        undefined,
        {
          netshopService: {
            async request(_principal, input) {
              assert.equal(input.path, NETSHOP_VERIFY_JD_PRODUCT_IMAGE_PATH);
              assert.equal(input.query?.get("imageUrl"), "https://img10.360buyimg.com/n0/evil.jpg");
              return { status: 404, data: { item: null } as never, replayed: false, revision: null };
            },
          },
          fetchImpl: async () => {
            cdnCalled = true;
            return new Response(jpgBytes);
          },
        },
      ),
    { status: 404, code: "not_found" },
  );
  assert.equal(cdnCalled, false);

  // 3. Verified JD CDN URL returning 302 redirect is intercepted (redirect: "manual")
  const verifiedService = {
    async request(_principal: AppPrincipal, input: { path: string; query?: URLSearchParams }) {
      assert.equal(input.path, NETSHOP_VERIFY_JD_PRODUCT_IMAGE_PATH);
      return {
        status: 200,
        data: { item: { imageUrl: input.query?.get("imageUrl") ?? "" } } as never,
        replayed: false,
        revision: "1:aaaaaaaaaaaa",
      };
    },
  };
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(
        JD_ONLY_PRINCIPAL,
        [{ source: "own_sku", imageUrl: "http://img10.360buyimg.com/n0/redirect.jpg", label: "Redir" }],
        undefined,
        {
          netshopService: verifiedService,
          fetchImpl: async (_input, init) => {
            assert.equal(init?.redirect, "manual");
            return new Response(null, { status: 302, headers: { location: "http://127.0.0.1/admin" } });
          },
        },
      ),
    { status: 400, code: "invalid_request" },
  );

  // 4. Verified JD CDN URL streaming > 1.5 MB cancels stream and throws 413
  let streamCancelled = false;
  let chunksPulled = 0;
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(
        JD_ONLY_PRINCIPAL,
        [{ source: "own_sku", imageUrl: "https://img10.360buyimg.com/n0/huge.jpg", label: "Huge" }],
        undefined,
        {
          netshopService: verifiedService,
          fetchImpl: async () => {
            const hugeStream = new ReadableStream<Uint8Array>({
              pull(controller) {
                chunksPulled += 1;
                controller.enqueue(new Uint8Array(512 * 1024));
              },
              cancel() {
                streamCancelled = true;
              },
            });
            return new Response(hugeStream, { status: 200, headers: { "content-type": "image/jpeg" } });
          },
        },
      ),
    { status: 413, code: "payload_too_large" },
  );
  assert.equal(streamCancelled, true);
  assert.ok(chunksPulled <= 5, `expected early stream abort, got ${chunksPulled} chunks`);

  // 5. Verified JD CDN URL returning HTML disguised as image/jpeg is blocked with 400
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(
        JD_ONLY_PRINCIPAL,
        [{ source: "own_sku", imageUrl: "https://img10.360buyimg.com/n0/fake.jpg", label: "Fake" }],
        undefined,
        {
          netshopService: verifiedService,
          fetchImpl: async () =>
            new Response("<html><body>not a jpeg</body></html>", {
              status: 200,
              headers: { "content-type": "image/jpeg" },
            }),
        },
      ),
    { status: 400, code: "invalid_request" },
  );

  // 6. Verified JD CDN URL with real PNG & JPEG succeeds for JD-only principal and computes exact SHA-256
  const hydratedCdn = await hydrateSpaceReferencePayloads(
    JD_ONLY_PRINCIPAL,
    [
      { source: "own_sku", imageUrl: "//img14.360buyimg.com/n0/jfs/t1/valid.png", label: "主图PNG" },
      { source: "own_sku", imageUrl: "http://m.360buyimg.com/n0/jfs/t1/valid.jpg", label: "主图JPG" },
    ],
    undefined,
    {
      netshopService: verifiedService,
      fetchImpl: async (input, init) => {
        assert.equal(init?.redirect, "manual");
        const urlStr = String(input);
        if (urlStr.endsWith(".png")) {
          return new Response(pngBytes, { status: 200, headers: { "content-type": "application/octet-stream" } });
        }
        return new Response(jpgBytes, { status: 200, headers: { "content-type": "image/jpeg" } });
      },
    },
  );
  assert.equal(hydratedCdn.length, 2);
  assert.equal(hydratedCdn[0]?.imageUrl, "https://img14.360buyimg.com/n0/jfs/t1/valid.png");
  assert.equal(hydratedCdn[0]?.mimeType, "image/png");
  assert.equal(hydratedCdn[0]?.sha256, pngHash);
  assert.equal(hydratedCdn[0]?.byteSize, pngBytes.byteLength);
  assert.equal(hydratedCdn[1]?.imageUrl, "https://m.360buyimg.com/n0/jfs/t1/valid.jpg");
  assert.equal(hydratedCdn[1]?.mimeType, "image/jpeg");
  assert.equal(hydratedCdn[1]?.sha256, jpgHash);
  assert.equal(hydratedCdn[1]?.byteSize, jpgBytes.byteLength);

  // 7. JD-only principal can hydrate R2-cached JD product image (/api/netshop/product-images/<hash>)
  const objectKey = `netshop-product-images/v1/${pngHash}.png`;
  r2Objects.set(objectKey, { bytes: pngBytes, mimeType: "image/png", sha256: pngHash });
  const hydratedR2 = await hydrateSpaceReferencePayloads(
    JD_ONLY_PRINCIPAL,
    [{ source: "own_sku", imageUrl: `/api/netshop/product-images/${pngHash}`, label: "JD R2" }],
    undefined,
    {
      netshopService: {
        async request(_principal, input) {
          assert.equal(input.path, `/api/netshop/product-images/${pngHash}/metadata`);
          return {
            status: 200,
            data: {
              item: {
                contentHash: pngHash,
                objectKey,
                mimeType: "image/png",
                sizeBytes: pngBytes.byteLength,
              },
            } as never,
            replayed: false,
            revision: "1:aaaaaaaaaaaa",
          };
        },
      },
    },
  );
  assert.equal(hydratedR2.length, 1);
  assert.equal(hydratedR2[0]?.sha256, pngHash);
  assert.equal(hydratedR2[0]?.mimeType, "image/png");

  // 8. Pre-response fetch failure cleans up external AbortSignal listener and timer cleanly
  let removedListener = false;
  const externalController = new AbortController();
  const origRemove = externalController.signal.removeEventListener.bind(externalController.signal);
  externalController.signal.removeEventListener = ((...args: Parameters<typeof origRemove>) => {
    removedListener = true;
    return origRemove(...args);
  }) as typeof externalController.signal.removeEventListener;
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(
        JD_ONLY_PRINCIPAL,
        [{ source: "own_sku", imageUrl: "https://img10.360buyimg.com/n0/dns-fail.jpg", label: "DNSFail" }],
        externalController.signal,
        {
          netshopService: verifiedService,
          timeoutMs: 60_000,
          fetchImpl: async () => {
            throw new TypeError("ENOTFOUND");
          },
        },
      ),
    { status: 503, code: "service_unavailable" },
  );
  assert.equal(removedListener, true);

  // 9. Arbitrary external non-whitelisted URL is rejected with 400
  await assert.rejects(
    () =>
      hydrateSpaceReferencePayloads(ADMIN_PRINCIPAL, [
        { source: "own_sku", imageUrl: "https://evil.example/pic.jpg", label: "Evil" },
      ]),
    { status: 400, code: "invalid_request" },
  );
});

test("GET /api/netshop/product-images/[hash] allows JD-only principal and rejects empty/unsupported scopes", async () => {
  const { GET } = await import("../app/api/netshop/product-images/[hash]/route");
  const pngBytes = makeValidPngBytes(3, 3);
  const hash = sha256Hex(pngBytes);
  const objectKey = `netshop-product-images/v1/${hash}.png`;
  r2Objects.set(objectKey, { bytes: pngBytes, mimeType: "image/png", sha256: hash });

  mockState.netshopHandler = (url) => {
    if (url.pathname === `/api/netshop/product-images/${hash}/metadata`) {
      return Response.json(
        {
          item: {
            contentHash: hash,
            objectKey,
            mimeType: "image/png",
            sizeBytes: pngBytes.byteLength,
          },
        },
        { headers: { "x-netshop-data-revision": "2:bbbbbbbbbbbb" } },
      );
    }
    return Response.json({ error: "Not found", code: "not_found" }, { status: 404 });
  };

  // JD-only principal succeeds (no longer blocked by hardcoded ["天猫"])
  mockState.user = {
    email: mockState.email,
    displayName: "JD Op",
    role: "operator",
    status: "active",
    scope: { platforms: ["京东"], channels: [], warehouses: [] },
  };
  const okRes = await GET(new Request(`http://localhost:3000/api/netshop/product-images/${hash}`), {
    params: Promise.resolve({ hash }),
  });
  assert.equal(okRes.status, 200);
  assert.equal(okRes.headers.get("content-type"), "image/png");
  const okBody = new Uint8Array(await okRes.arrayBuffer());
  assert.equal(sha256Hex(okBody), hash);

  // Empty platform scope is denied with 403
  mockState.user = {
    email: mockState.email,
    displayName: "No Platform",
    role: "viewer",
    status: "active",
    scope: { platforms: [], channels: [], warehouses: [] },
  };
  const emptyRes = await GET(new Request(`http://localhost:3000/api/netshop/product-images/${hash}`), {
    params: Promise.resolve({ hash }),
  });
  assert.equal(emptyRes.status, 403);

  // Unsupported channel scope is denied with 403
  mockState.user = {
    email: mockState.email,
    displayName: "Channel Scoped",
    role: "viewer",
    status: "active",
    scope: { platforms: ["京东"], channels: ["渠道A"], warehouses: [] },
  };
  const channelRes = await GET(new Request(`http://localhost:3000/api/netshop/product-images/${hash}`), {
    params: Promise.resolve({ hash }),
  });
  assert.equal(channelRes.status, 403);
});

test("GET /api/ai/space/references lists Tmall R2, JD R2, and normalized JD CDN images while filtering dirty external URLs", async () => {
  const { GET } = await import("../app/api/ai/space/references/route");
  const tmallHash = "a".repeat(64);
  const jdR2Hash = "b".repeat(64);

  mockState.user = {
    email: mockState.email,
    displayName: "JD+Tmall Op",
    role: "operator",
    status: "active",
    scope: { platforms: ["京东", "天猫"], channels: [], warehouses: [] },
  };

  mockState.netshopHandler = (url) => {
    if (url.pathname === "/api/netshop/products") {
      return Response.json(
        {
          items: [
            {
              platform: "天猫",
              skuId: "TM-1",
              productName: "天猫直饮机",
              brand: "志高",
              imageUrl: `/api/netshop/product-images/${tmallHash}`,
            },
            {
              platform: "京东",
              skuId: "JD-R2-1",
              productName: "京东缓存主图款",
              brand: "志高",
              imageUrl: `/api/netshop/product-images/${jdR2Hash}`,
            },
            {
              platform: "京东",
              skuId: "JD-CDN-1",
              productName: "京东官方CDN主图款",
              brand: "志高",
              imageUrl: "http://img10.360buyimg.com/n0/jfs/t1/1001.jpg",
            },
            {
              platform: "京东",
              skuId: "JD-CDN-DUP",
              productName: "同图不同协议去重",
              brand: "志高",
              imageUrl: "//img10.360buyimg.com/n0/jfs/t1/1001.jpg",
            },
            {
              platform: "京东",
              skuId: "JD-DIRTY-1",
              productName: "非白名单外链应过滤",
              brand: "志高",
              imageUrl: "https://evil.example/a.jpg",
            },
            {
              platform: "京东",
              skuId: "JD-DIRTY-2",
              productName: "内网IP应过滤",
              brand: "志高",
              imageUrl: "http://127.0.0.1/secret.jpg",
            },
            {
              platform: "天猫",
              skuId: "TM-EXT-1",
              productName: "天猫未缓存外链应过滤",
              brand: "志高",
              imageUrl: "https://img10.360buyimg.com/n0/jfs/t1/tmall-spoof.jpg",
            },
          ],
        },
        { headers: { "x-netshop-data-revision": "3:cccccccccccc" } },
      );
    }
    return Response.json({ error: "Not found", code: "not_found" }, { status: 404 });
  };

  const res = await GET(new Request("http://localhost:3000/api/ai/space/references?kind=own_sku&limit=12"));
  assert.equal(res.status, 200);
  const payload = (await res.json()) as {
    items: Array<{ sku: string; imageUrl: string; cached: boolean; source: string }>;
    warnings: string[];
  };
  assert.deepEqual(payload.warnings, []);
  assert.deepEqual(
    payload.items.map((item) => ({ sku: item.sku, imageUrl: item.imageUrl, cached: item.cached })),
    [
      { sku: "TM-1", imageUrl: `/api/netshop/product-images/${tmallHash}`, cached: true },
      { sku: "JD-R2-1", imageUrl: `/api/netshop/product-images/${jdR2Hash}`, cached: true },
      { sku: "JD-CDN-1", imageUrl: "https://img10.360buyimg.com/n0/jfs/t1/1001.jpg", cached: true },
    ],
  );
});
