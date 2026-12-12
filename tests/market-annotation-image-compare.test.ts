import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import sharp from "sharp";
import { decodePng, IMAGE_COMPARE_SIZE, IMAGE_SAME_MAX_BLOCK_DIFFERENCE, imagesShowTheSame, maxBlockDifference } from "../lib/market/annotation-image-compare";

/** Behaves like the local Images binding: sharp, "contain", PNG output. */
const binding = {
  input: (stream: ReadableStream) => ({
    transform: ({ width, height }: { width: number; height: number }) => ({
      output: async () => {
        const bytes = new Uint8Array(await new Response(stream).arrayBuffer());
        const png = await sharp(bytes).resize(width, height, { fit: "contain" }).png().toBuffer();
        return { response: () => new Response(new Uint8Array(png)) };
      },
    }),
  }),
};
const image = (bytes: Uint8Array) => ({ kind: "image" as const, source: "n5" as const, url: "x", mimeType: "image/jpeg", bytes, base64: "" });

async function product(price: string, { quality = 92, color = "#8a8f98", size = 48, width = 800 } = {}) {
  const svg = `<svg width="800" height="800"><rect width="800" height="800" fill="#e9e4da"/><circle cx="430" cy="330" r="210" fill="${color}"/>`
    + `<rect x="0" y="690" width="800" height="110" fill="#e02020"/><text x="24" y="760" font-family="Arial" font-weight="bold" font-size="${size}" fill="#fff">${price}</text></svg>`;
  return image(new Uint8Array(await sharp(Buffer.from(svg)).resize(width, 800, { fit: "fill" }).jpeg({ quality }).toBuffer()));
}

test("a re-encoded picture is the same; one changed digit, another product or another shape is not", async () => {
  const original = await product("468");
  assert.equal(await imagesShowTheSame(await product("468", { quality: 70 }), original, binding), true);
  assert.equal(await imagesShowTheSame(await product("466"), original, binding), false);
  assert.equal(await imagesShowTheSame(await product("468", { size: 28 }), await product("466", { size: 28 }), binding), false);
  assert.equal(await imagesShowTheSame(await product("468", { color: "#b03a2e" }), original, binding), false);
  assert.equal(await imagesShowTheSame(await product("468", { width: 600 }), original, binding), false);
});

test("the PNG decoder matches sharp for RGB, RGBA and greyscale, and rejects everything else", async () => {
  const source = sharp(Buffer.from(`<svg width="60" height="40"><rect width="60" height="40" fill="#123456"/><circle cx="30" cy="20" r="15" fill="#fedcba"/></svg>`));
  for (const variant of [source.clone().removeAlpha(), source.clone().ensureAlpha(), source.clone().removeAlpha().greyscale()]) {
    const png = await variant.clone().png().toBuffer();
    const decoded = await decodePng(new Uint8Array(png));
    const expected = await sharp(png).flatten({ background: "#fff" }).toColourspace("srgb").removeAlpha().raw().toBuffer();
    assert.ok(decoded);
    assert.deepEqual([decoded.width, decoded.height], [60, 40]);
    assert.equal(decoded.rgb.length, expected.length);
    assert.ok(decoded.rgb.every((value, index) => Math.abs(value - expected[index]!) <= 1));
  }
  assert.equal(await decodePng(new Uint8Array(await source.clone().png({ palette: true }).toBuffer())), null);
  assert.equal(await decodePng(new Uint8Array([1, 2, 3])), null);
});

test("a comparison that cannot be made never reuses a result", async () => {
  const original = await product("468");
  assert.equal(await imagesShowTheSame(original, original, undefined), false);
  const failing = { input: () => ({ transform: () => ({ output: async () => ({ response: () => new Response("no", { status: 503 }) }) }) }) };
  assert.equal(await imagesShowTheSame(original, original, failing), false);
  const flat = (value: number, side = IMAGE_COMPARE_SIZE) => ({ width: side, height: side, rgb: new Uint8Array(side * side * 3).fill(value) });
  assert.equal(maxBlockDifference(flat(10), flat(10, 200)), 255);
  assert.equal(maxBlockDifference(flat(10), flat(10 + IMAGE_SAME_MAX_BLOCK_DIFFERENCE)), IMAGE_SAME_MAX_BLOCK_DIFFERENCE);
});

test("the runner compares before it resolves a model and reports only the reused item", async () => {
  const runner = await readFile(new URL("../lib/market/django-annotation-runner.ts", import.meta.url), "utf8");
  const infer = runner.slice(runner.indexOf("infer: async ()"), runner.indexOf("complete: async (prediction)"));
  assert.ok(infer.indexOf("previousImageStillMatches") > 0 && infer.indexOf("previousImageStillMatches") < infer.indexOf("runVisionAnnotation({"));
  assert.match(infer, /reusedItemId: task\.previousImage\.itemId[\s\S]*modelCallMs: 0/);
});
