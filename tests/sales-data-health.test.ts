import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import type { AppPrincipal } from "../lib/auth/authorization";
import { getSalesDataHealth } from "../lib/sales/data-health";
import { PublicApiError } from "../lib/http/api-error";

const root = fileURLToPath(new URL("..", import.meta.url));
const principal: AppPrincipal = {
  email: "operator@example.com",
  displayName: "运营员",
  role: "operator",
  scope: null,
};

test("sales data health reports Django single-write coverage without changing a UI template", async () => {
  const requests: unknown[] = [];
  const health = await getSalesDataHealth(principal, {
    now: new Date("2026-08-30T03:00:00.000Z"),
    read: async (actor, request) => {
      assert.equal(actor, principal);
      requests.push(request);
      return {
        revision: "8:5",
        data: {
          dataStartDate: "2025-01-01",
          dataCutoffDate: "2026-08-29",
          latestBatch: {
            id: "batch-88",
            fileName: "sales-202608.xlsx",
            completedAt: "2026-08-30T01:02:03+08:00",
            rowCount: 572_015,
          },
        },
      };
    },
  });
  assert.deepEqual(requests, [{ operation: "freshness" }]);
  assert.equal(health.status, "available");
  assert.equal(health.source, "django_postgresql");
  assert.equal(health.authority, "sales_single_write");
  assert.equal(health.revision, "8:5");
  assert.equal(health.timeZone, "Asia/Shanghai");
  assert.equal(health.currentBusinessDate, "2026-08-30");
  assert.equal(health.expectedThroughDate, "2026-08-29");
  assert.deepEqual(health.coverage, {
    startDate: "2025-01-01",
    cutoffDate: "2026-08-29",
    coveredDayCount: 606,
    spanDayCount: 606,
    actualCoveredDayCount: null,
    missingDayCount: null,
    hasInternalGaps: null,
    shopCoverage: [],
    shopCoverageTruncated: false,
    lagDaysToCurrentBusinessDate: 1,
    throughYesterday: true,
  });
  assert.equal(health.latestBatch?.rowCount, 572_015);
});

test("sales data health distinguishes span days, actual covered days, internal gaps, and per-shop coverage", async () => {
  const health = await getSalesDataHealth(principal, {
    now: new Date("2026-08-30T03:00:00.000Z"),
    read: async () => ({
      revision: "9:5",
      data: {
        dataStartDate: "2026-08-20",
        dataCutoffDate: "2026-08-29",
        latestBatch: null,
        spanDayCount: 10,
        actualCoveredDayCount: 7,
        missingDayCount: 3,
        shopCoverage: [
          {
            platform: "京东",
            shop: "志高商用设备旗舰店",
            startDate: "2026-08-20",
            cutoffDate: "2026-08-29",
            spanDayCount: 10,
            actualCoveredDayCount: 7,
            missingDayCount: 3,
          },
          {
            platform: "天猫",
            shop: "天猫-志高亿玖专卖店",
            startDate: "2026-08-25",
            cutoffDate: "2026-08-29",
            spanDayCount: 5,
            actualCoveredDayCount: 5,
            missingDayCount: 0,
          },
        ],
        shopCoverageTruncated: false,
      },
    }),
  });
  assert.equal(health.status, "available");
  assert.deepEqual(health.coverage, {
    startDate: "2026-08-20",
    cutoffDate: "2026-08-29",
    coveredDayCount: 7,
    spanDayCount: 10,
    actualCoveredDayCount: 7,
    missingDayCount: 3,
    hasInternalGaps: true,
    shopCoverage: [
      {
        platform: "京东",
        shop: "志高商用设备旗舰店",
        startDate: "2026-08-20",
        cutoffDate: "2026-08-29",
        spanDayCount: 10,
        actualCoveredDayCount: 7,
        missingDayCount: 3,
      },
      {
        platform: "天猫",
        shop: "天猫-志高亿玖专卖店",
        startDate: "2026-08-25",
        cutoffDate: "2026-08-29",
        spanDayCount: 5,
        actualCoveredDayCount: 5,
        missingDayCount: 0,
      },
    ],
    shopCoverageTruncated: false,
    lagDaysToCurrentBusinessDate: 1,
    throughYesterday: true,
  });
});

test("sales data health accepts honest shopCoverageTruncated=true for 1..200 shops and 100-code-point non-BMP labels", async () => {
  const twoHundredShops = Array.from({ length: 200 }, (_, idx) => ({
    platform: "京东",
    shop: `店${String(idx + 1).padStart(3, "0")}`,
    startDate: "2026-08-20",
    cutoffDate: "2026-08-29",
    spanDayCount: 10,
    actualCoveredDayCount: 7,
    missingDayCount: 3,
  }));
  const fullTruncated = await getSalesDataHealth(principal, {
    now: new Date("2026-08-30T03:00:00.000Z"),
    read: async () => ({
      revision: "9:6",
      data: {
        dataStartDate: "2026-08-20",
        dataCutoffDate: "2026-08-29",
        latestBatch: null,
        spanDayCount: 10,
        actualCoveredDayCount: 7,
        missingDayCount: 3,
        shopCoverage: twoHundredShops,
        shopCoverageTruncated: true,
      },
    }),
  });
  assert.equal(fullTruncated.coverage.shopCoverage.length, 200);
  assert.equal(fullTruncated.coverage.shopCoverageTruncated, true);

  // Raw-limit truncation collapsing to < 200 buckets + 100 Unicode code points (200 UTF-16 code units)
  const emojiLabel100 = "🏪".repeat(100);
  assert.equal(emojiLabel100.length, 200);
  assert.equal(Array.from(emojiLabel100).length, 100);
  const rawTruncated = await getSalesDataHealth(principal, {
    now: new Date("2026-08-30T03:00:00.000Z"),
    read: async () => ({
      revision: "9:7",
      data: {
        dataStartDate: "2026-08-20",
        dataCutoffDate: "2026-08-29",
        latestBatch: null,
        spanDayCount: 10,
        actualCoveredDayCount: 7,
        missingDayCount: 3,
        shopCoverage: [
          {
            platform: "京东",
            shop: emojiLabel100,
            startDate: "2026-08-20",
            cutoffDate: "2026-08-29",
            spanDayCount: 10,
            actualCoveredDayCount: 7,
            missingDayCount: 3,
          },
        ],
        shopCoverageTruncated: true,
      },
    }),
  });
  assert.equal(rawTruncated.coverage.shopCoverage.length, 1);
  assert.equal(rawTruncated.coverage.shopCoverage[0].shop, emojiLabel100);
  assert.equal(rawTruncated.coverage.shopCoverageTruncated, true);
});

test("sales data health represents an empty authority without inventing freshness", async () => {
  const health = await getSalesDataHealth(principal, {
    now: new Date("2026-08-30T15:59:59.000Z"),
    read: async () => ({
      revision: "1:1",
      data: { dataStartDate: null, dataCutoffDate: null, latestBatch: null },
    }),
  });
  assert.equal(health.currentBusinessDate, "2026-08-30");
  assert.equal(health.status, "empty");
  assert.deepEqual(health.coverage, {
    startDate: null,
    cutoffDate: null,
    coveredDayCount: 0,
    spanDayCount: 0,
    actualCoveredDayCount: 0,
    missingDayCount: 0,
    hasInternalGaps: false,
    shopCoverage: [],
    shopCoverageTruncated: false,
    lagDaysToCurrentBusinessDate: null,
    throughYesterday: false,
  });
  assert.equal(health.latestBatch, null);
});

test("sales data health fails closed on malformed, future, partial, or unrevisioned evidence", async () => {
  const fixtures = [
    { revision: "", data: { dataStartDate: null, dataCutoffDate: null, latestBatch: null } },
    { revision: "8:5", data: { dataStartDate: "2026-08-01", dataCutoffDate: null, latestBatch: null } },
    { revision: "8:5", data: { dataStartDate: "2026-08-01", dataCutoffDate: "2026-08-31", latestBatch: null } },
    { revision: "8:5", data: { dataStartDate: "2026-08-01", dataCutoffDate: "2026-08-29", latestBatch: null, extra: true } },
    { revision: "8:5", data: { dataStartDate: "2026-08-01", dataCutoffDate: "2026-08-29", latestBatch: {
      id: "batch", fileName: "bad\nname.xlsx", completedAt: null, rowCount: 1,
    } } },
    // Mismatched spanDayCount
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, spanDayCount: 9 } },
    // actual + missing != span
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, spanDayCount: 10, actualCoveredDayCount: 7, missingDayCount: 2 } },
    // actual > span
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, spanDayCount: 10, actualCoveredDayCount: 11, missingDayCount: 0 } },
    // empty authority with non-zero actual or non-empty shopCoverage
    { revision: "8:5", data: { dataStartDate: null, dataCutoffDate: null, latestBatch: null, actualCoveredDayCount: 1, missingDayCount: 0 } },
    { revision: "8:5", data: { dataStartDate: null, dataCutoffDate: null, latestBatch: null, shopCoverage: [{
      platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-20",
      spanDayCount: 1, actualCoveredDayCount: 1, missingDayCount: 0,
    }] } },
    // malformed shopCoverage item (extra key, bad math, or future cutoff)
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [{
      platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-29",
      spanDayCount: 10, actualCoveredDayCount: 8, missingDayCount: 2, extra: true,
    }] } },
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [{
      platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-29",
      spanDayCount: 10, actualCoveredDayCount: 8, missingDayCount: 1,
    }] } },
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [{
      platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-31",
      spanDayCount: 12, actualCoveredDayCount: 12, missingDayCount: 0,
    }] } },
    // shopCoverage exceeds 200 cap
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-20", latestBatch: null, shopCoverage: Array.from({ length: 201 }, (_, idx) => ({
      platform: "京东", shop: `店${idx}`, startDate: "2026-08-20", cutoffDate: "2026-08-20",
      spanDayCount: 1, actualCoveredDayCount: 1, missingDayCount: 0,
    })) } },
    // non-empty authority explicitly returning empty shopCoverage: []
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [] } },
    // shopCoverageTruncated: true on empty authority, without shopCoverage, or with empty shopCoverage: []
    { revision: "8:5", data: { dataStartDate: null, dataCutoffDate: null, latestBatch: null, shopCoverage: [], shopCoverageTruncated: true } },
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverageTruncated: true } },
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [], shopCoverageTruncated: true } },
    // label exceeding 100 Unicode code points fails closed
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [{
      platform: "京东", shop: "🏪".repeat(101), startDate: "2026-08-20", cutoffDate: "2026-08-29",
      spanDayCount: 10, actualCoveredDayCount: 10, missingDayCount: 0,
    }] } },
    // duplicate (platform, shop) keys in shopCoverage
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, shopCoverage: [
      {
        platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-29",
        spanDayCount: 10, actualCoveredDayCount: 8, missingDayCount: 2,
      },
      {
        platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-29",
        spanDayCount: 10, actualCoveredDayCount: 8, missingDayCount: 2,
      },
    ] } },
    // single shop actualCoveredDayCount exceeds global actualCoveredDayCount
    { revision: "8:5", data: { dataStartDate: "2026-08-20", dataCutoffDate: "2026-08-29", latestBatch: null, spanDayCount: 10, actualCoveredDayCount: 5, missingDayCount: 5, shopCoverage: [{
      platform: "京东", shop: "测试店", startDate: "2026-08-20", cutoffDate: "2026-08-29",
      spanDayCount: 10, actualCoveredDayCount: 6, missingDayCount: 4,
    }] } },
  ];
  for (const fixture of fixtures) {
    await assert.rejects(
      getSalesDataHealth(principal, {
        now: new Date("2026-08-30T03:00:00.000Z"),
        read: async () => fixture as never,
      }),
      (error: unknown) => error instanceof PublicApiError
        && error.status === 503
        && error.code === "service_unavailable",
    );
  }
});

test("sales data-health route is operator-only, unscoped, no-store, and safely redacted", async () => {
  const route = await readFile(path.join(root, "app", "api", "sales", "data-health", "route.ts"), "utf8");
  const page = await readFile(path.join(root, "app", "page.tsx"), "utf8");
  assert.match(route, /requireAppPrincipal\(\["operator", "admin"\]\)/);
  assert.match(route, /requireUnrestrictedDataScope\(principal, "销售数据健康状态"\)/);
  assert.match(route, /getSalesDataHealth\(principal\)/);
  assert.match(route, /cache-control": "no-store"/);
  assert.match(route, /authorizationErrorResponse/);
  assert.match(route, /safeApiErrorResponse/);
  assert.doesNotMatch(route, /DATABASE_URL|DINGTALK|monitoring\\|postgres-daily/);
  assert.doesNotMatch(page, /api\/sales\/data-health/);
});
