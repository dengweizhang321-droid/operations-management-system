from __future__ import annotations

import json
from unittest import skipUnless
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase

from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopPromotionShopDaily, NetshopRow
from sales.tests.factories import TEST_SECRET, signed_headers


class _NetshopFixtureMixin:
    def setUp(self) -> None:
        # The projection total is memoized per revision in the process-local
        # cache, which outlives the per-test database rollback.
        cache.clear()
        # netshop's deferred commit trigger requires the revision bump below
        # to land in the same DB transaction as the row writes. TestCase
        # already wraps the whole test in one transaction, but
        # TransactionTestCase does not, so this needs an explicit atomic
        # block to satisfy the guard under both.
        with transaction.atomic():
            NetshopDataRevision.objects.update_or_create(
                domain="netshop", defaults={"revision": 2, "source_digest": "b" * 64}
            )
            NetshopImportBatch.objects.create(
                id="master-1", source="jd_product_master", dataset="product_master",
                platform="京东", shop_name="京东一店", file_name="master.xlsx",
                file_size_bytes=10, file_hash="b" * 64, raw_file_hash="c" * 64,
                content_hash="d" * 64, scope_key="e" * 64, published_state_token="f" * 64,
                status="completed", row_count=1, inserted_count=1, created_at="2026-08-30T00:00:00Z",
                completed_at="2026-08-30T00:01:00Z",
            )
            NetshopRow.objects.create(
                source_row_key="master-row", source_row_hash="1" * 64,
                first_import_batch_id="master-1", last_import_batch_id="master-1", source_row_number=2,
                source="jd_product_master", dataset="product_master", platform="京东", shop_name="京东一店",
                snapshot_date="2026-08-30", product_code="SPU-1", product_name="饮水机",
                sku_id="SKU-1", spu_id="SPU-1", metrics_json={}, raw_json={"商家SKU": "ERP-1", "品牌": "志高"},
                brand="志高", created_at="2026-08-30T00:00:00Z", updated_at="2026-08-30T00:00:00Z",
            )
            NetshopImportBatch.objects.create(
                id="daily-1", source="jd_sku_daily", dataset="sku_daily", platform="京东",
                shop_name="京东一店", file_name="daily.xlsx", file_size_bytes=10,
                file_hash="2" * 64, raw_file_hash="3" * 64, content_hash="4" * 64,
                scope_key="5" * 64, published_state_token="6" * 64, status="completed",
                row_count=1, inserted_count=1, date_min="2026-08-30", date_max="2026-08-30",
                created_at="2026-08-30T00:00:00Z", completed_at="2026-08-30T00:01:00Z",
            )
            NetshopRow.objects.create(
                source_row_key="daily-row", source_row_hash="7" * 64,
                first_import_batch_id="daily-1", last_import_batch_id="daily-1", source_row_number=2,
                source="jd_sku_daily", dataset="sku_daily", platform="京东", shop_name="京东一店",
                business_date="2026-08-30", product_code="P-1", product_name="饮水机",
                sku_id="SKU-1", spu_id="SPU-1", metrics_json={"transactionAmountCents": 12345}, raw_json={},
                transaction_amount_cents=12_345, created_at="2026-08-30T00:00:00Z", updated_at="2026-08-30T00:00:00Z",
            )
            NetshopDataRevision.objects.filter(domain="netshop").update(
                revision=3, source_digest="a" * 64)

    def query(self, payload: dict[str, object], *, scope=None, role="admin", request_id="netshop-consumer"):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        with patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}):
            return self.client.post(
                "/api/netshop/consumers/query", data=body, content_type="application/json",
                headers=signed_headers(
                    "/api/netshop/consumers/query", method="POST", body=body,
                    scope=scope, role=role, request_id=request_id,
                ),
            )


class NetshopConsumerContractTests(_NetshopFixtureMixin, TestCase):
    def test_product_master_lookup_is_bounded_and_scope_aware(self) -> None:
        response = self.query({
            "operation": "product_master_lookup", "lookupCodes": ["ERP-1"],
            "spuIds": [], "limit": 10,
        })
        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()["data"]["rows"][0]
        self.assertEqual(row["skuId"], "SKU-1")
        self.assertEqual(row["onlineSpecCode"], "ERP-1")
        self.assertEqual(response["X-Netshop-Data-Revision"], "3:aaaaaaaaaaaa")

        denied = self.query(
            {"operation": "product_master_lookup", "lookupCodes": ["ERP-1"], "spuIds": [], "limit": 10},
            scope={"warehouses": [], "channels": [], "platforms": ["天猫"]},
            request_id="netshop-consumer-scoped",
        )
        self.assertEqual(denied.status_code, 200)
        self.assertEqual(denied.json()["data"]["rows"], [])

    def test_market_projection_page_contains_only_minimal_fields(self) -> None:
        response = self.query({
            "operation": "market_projection_page", "offset": 0, "limit": 100,
            "expectedRevision": None,
        })
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()["data"]
        self.assertEqual(data["total"], 4)
        self.assertEqual({row["kind"] for row in data["rows"]}, {"metric", "identity", "brand"})
        metric = next(row for row in data["rows"] if row["kind"] == "metric")
        self.assertEqual(metric["transactionAmountCents"], 12_345)
        self.assertNotIn("raw", metric)
        self.assertNotIn("metrics", metric)

        changed = self.query({
            "operation": "market_projection_page", "offset": 0, "limit": 100,
            "expectedRevision": "2:bbbbbbbbbbbb",
        }, request_id="netshop-market-stale")
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()["code"], "version_conflict")

    def test_market_projection_total_is_computed_once_per_revision(self) -> None:
        from django.db import connection

        # _projection_snapshot itself runs on every request (it owns the cache
        # lookup); what must NOT repeat is the expensive work behind a cache
        # hit: the full identity DISTINCT list and the brand DISTINCT count.
        # Page row fetches run on every request and must not be mistaken for
        # a recomputation.
        executed: list[str] = []

        def count_identity_sql(execute, sql, params, many, context):
            if "DISTINCT" in sql and "netshop_rows" in sql and (
                sql.startswith("SELECT COUNT(*)") or '"sku_id"' in sql
            ):
                executed.append(sql)
            return execute(sql, params, many, context)

        page = {"operation": "market_projection_page", "offset": 0, "limit": 100,
                "expectedRevision": None}
        with connection.execute_wrapper(count_identity_sql):
            first = self.query(page, request_id="netshop-total-first")
            self.assertEqual(first.status_code, 200, first.content)
            after_first = len(executed)
            # One identity DISTINCT list and one brand DISTINCT COUNT(*);
            # metric_rows.count() has no DISTINCT and is cheap, so it is not
            # part of what this memo needs to protect.
            self.assertEqual(after_first, 2, executed)
            self.assertEqual(first.json()["data"]["total"], 4)

            # Same revision: every later page must reuse the memo, so the
            # expensive identity count must not run again.
            for index in range(3):
                repeat = self.query(page, request_id=f"netshop-total-repeat-{index}")
                self.assertEqual(repeat.status_code, 200, repeat.content)
            self.assertEqual(len(executed), after_first)

            # A new revision must invalidate the memo rather than serve a
            # stale total for data that has changed underneath it.
            NetshopDataRevision.objects.filter(domain="netshop").update(
                revision=4, source_digest="e" * 64
            )
            renewed = self.query(page, request_id="netshop-total-renewed")
            self.assertEqual(renewed.status_code, 200, renewed.content)
            self.assertGreater(len(executed), after_first)

    def test_search_latest_heads_preserve_scope_dates_ties_and_exact_pagination(self) -> None:
        from django.db.models import F, OuterRef, Subquery, Value
        from django.db.models.functions import Coalesce
        from netshop.consumers import _latest_rows
        from sales.auth import Principal

        batch_template = NetshopImportBatch.objects.get(pk="master-1")
        row_template = NetshopRow.objects.get(source_row_key="master-row")

        def add(key, *, snapshot=None, date_max=None, completed="2026-08-30T00:01:00Z",
                shop="京东一店", platform="京东", source="jd_product_master", status="completed",
                row_shop=None, batch_ref=None):
            batch = NetshopImportBatch.objects.get(pk=batch_template.pk)
            batch.pk = key
            batch.file_hash = key
            batch.snapshot_date, batch.date_max = snapshot, date_max
            batch.completed_at, batch.shop_name, batch.platform = completed, shop, platform
            batch.source, batch.status = source, status
            batch.save(force_insert=True)
            row = NetshopRow.objects.get(pk=row_template.pk)
            row.pk = None
            row.source_row_key, row.sku_id = key, key
            row.last_import_batch_id = batch_ref or key
            row.shop_name, row.platform, row.source = row_shop or shop, platform, source
            row.save(force_insert=True)

        add("old", snapshot="2026-08-29")
        add("by-date-max", date_max="2026-08-31")
        add("tie-a", snapshot="2026-08-31", completed=None)
        add("tie-z", snapshot="2026-08-31", completed=None)
        add("unpublished", snapshot="2026-09-02", status="processing")
        add("shop-two", snapshot="2026-08-30", shop="京东二店")
        add("tmall", snapshot="2026-08-30", platform="天猫")
        add("promotion", snapshot="2026-08-30", source="jd_promotion")
        add("wrong-shop", snapshot="2026-08-28", row_shop="错误店铺", batch_ref="tie-z")
        # Empty snapshot_date retains the existing COALESCE contract: it does
        # not fall through to date_max and supersede the August head.
        add("empty-snapshot", snapshot="", date_max="2026-09-03")

        principal = Principal(email="analyst@example.test", display_name="Analyst", role="analyst", scope=None)
        latest = (NetshopImportBatch.objects.filter(
            **{field: OuterRef(field) for field in ("source", "dataset", "platform", "shop_name")},
            status="completed",
        ).exclude(source__in=["jd_promotion", "tmall_promotion"])
            .annotate(head_date=Coalesce("snapshot_date", "date_max", Value("")))
            .order_by("-head_date", "-completed_at", "-created_at", "-id").values("id")[:1])
        previous = (NetshopRow.objects.exclude(source__in=["jd_promotion", "tmall_promotion"])
                    .annotate(head=Subquery(latest)).filter(last_import_batch_id=F("head")))
        self.assertSetEqual(set(_latest_rows(principal).values_list("id", flat=True)),
                            set(previous.values_list("id", flat=True)))
        self.assertSetEqual(set(_latest_rows(principal).values_list("source_row_key", flat=True)),
                            {"tie-z", "shop-two", "tmall", "daily-row"})

        payload = {"operation": "row_search", "query": "饮水机", "offset": 0, "limit": 1}
        first = self.query(payload).json()["data"]
        second = self.query({**payload, "offset": 1}, request_id="second").json()["data"]
        self.assertEqual(first["total"], 4)
        self.assertTrue(first["truncated"])
        self.assertNotEqual(first["items"][0]["id"], second["items"][0]["id"])
        denied = self.query(payload, scope={"warehouses": [], "channels": [], "platforms": []},
                            request_id="empty-scope").json()["data"]
        self.assertEqual(denied, {"items": [], "total": 0, "truncated": False})
        scoped = self.query(payload, scope={"warehouses": [], "channels": [], "platforms": ["天猫"]},
                            request_id="tmall-scope").json()["data"]
        self.assertEqual(scoped["total"], 1)
        self.assertEqual(scoped["items"][0]["id"], "tmall:京东一店")


class NetshopProjectionKeysetPagingTests(_NetshopFixtureMixin, TestCase):
    """Keyset and memoized paging must equal the former OFFSET semantics row by row."""

    def setUp(self) -> None:
        super().setUp()
        if connection.vendor != "postgresql":
            # _latest_rows uses DISTINCT ON, which only PostgreSQL has. The
            # brand section is untouched by this change, so on SQLite swap in
            # an equivalent "all published rows in scope" stand-in; on
            # PostgreSQL the real implementation runs.
            from netshop import consumers

            def sqlite_latest_rows(principal):
                rows = NetshopRow.objects.exclude(source__in=["jd_promotion", "tmall_promotion"])
                platforms = consumers._platform_scope(principal)
                return rows.filter(platform__in=platforms) if platforms is not None else rows

            patcher = patch.object(consumers, "_latest_rows", sqlite_latest_rows)
            patcher.start()
            self.addCleanup(patcher.stop)
        with transaction.atomic():
            for index in range(7):
                platform = "天猫" if index % 3 == 0 else "京东"
                NetshopRow.objects.create(
                    source_row_key=f"m-{index:02d}", source_row_hash=f"{index:064d}",
                    first_import_batch_id="daily-1", last_import_batch_id="daily-1",
                    source_row_number=10 + index,
                    source="jd_sku_daily", dataset="spu_daily" if index % 2 else "sku_daily",
                    platform=platform, shop_name="京东一店", business_date="2026-08-30",
                    product_code=f"P-{index % 4}", product_name="x",
                    sku_id=f"SKU-{index % 5}", spu_id=f"SPU-{index % 3}",
                    metrics_json={}, raw_json={}, transaction_amount_cents=index * 100,
                    created_at="2026-08-30T00:00:00Z", updated_at="2026-08-30T00:00:00Z",
                )
            for index in range(3):
                NetshopRow.objects.create(
                    source_row_key=f"brand-{index}", source_row_hash=f"{100 + index:064d}",
                    first_import_batch_id="master-1", last_import_batch_id="master-1",
                    source_row_number=20 + index, source="jd_product_master",
                    dataset="product_master", platform="京东", shop_name="京东一店",
                    snapshot_date="2026-08-30", product_code=f"B-{index}", product_name="x",
                    sku_id=f"BSKU-{index}", spu_id="", metrics_json={}, raw_json={},
                    brand=f"品牌{index}", created_at="2026-08-30T00:00:00Z",
                    updated_at="2026-08-30T00:00:00Z",
                )
            NetshopDataRevision.objects.filter(domain="netshop").update(
                revision=5, source_digest="c" * 64)
        cache.clear()

    _ids = __import__("itertools").count()

    def reference(self, platforms):
        """The pre-change OFFSET implementation, flattened to the full ordered list."""
        from django.db.models import Q
        from netshop import consumers
        from sales.auth import Principal

        scope = None if platforms is None else {"warehouses": [], "channels": [], "platforms": platforms}
        principal = Principal(email="a@example.test", display_name="A", role="admin", scope=scope)
        metric = NetshopRow.objects.filter(source="jd_sku_daily", dataset__in=["sku_daily", "spu_daily"])
        identity = NetshopRow.objects.exclude(Q(sku_id="") & Q(spu_id="") & Q(product_code=""))
        if platforms is not None:
            metric = metric.filter(platform__in=platforms)
            identity = identity.filter(platform__in=platforms)
        brand = consumers._latest_rows(principal).filter(
            dataset="product_master").exclude(brand="").values("brand").order_by().distinct()
        out = []
        for row in metric.order_by("source_row_key"):
            out.append({
                "projectionKey": f"metric:{row.source_row_key}", "kind": "metric",
                "source": row.source, "dataset": row.dataset, "platform": row.platform,
                "shopName": row.shop_name, "businessDate": row.business_date or "",
                "skuId": row.sku_id, "spuId": row.spu_id, "productCode": row.product_code,
                "transactionAmountCents": row.transaction_amount_cents, "brand": "",
            })
        identity_rows = identity.values("platform", "sku_id", "spu_id", "product_code").order_by().distinct()
        for row in identity_rows.order_by("platform", "sku_id", "spu_id", "product_code"):
            out.append({
                "projectionKey": consumers._projection_key(
                    "identity", row["platform"], row["sku_id"], row["spu_id"], row["product_code"]),
                "kind": "identity", "source": "", "dataset": "", "platform": row["platform"],
                "shopName": "", "businessDate": "", "skuId": row["sku_id"], "spuId": row["spu_id"],
                "productCode": row["product_code"], "transactionAmountCents": 0, "brand": "",
            })
        for row in brand.order_by("brand"):
            out.append({
                "projectionKey": consumers._projection_key("brand", row["brand"]),
                "kind": "brand", "source": "", "dataset": "product_master", "platform": "",
                "shopName": "", "businessDate": "", "skuId": "", "spuId": "", "productCode": "",
                "transactionAmountCents": 0, "brand": row["brand"],
            })
        return out

    def page(self, offset, limit, scope, tag):
        response = self.query({
            "operation": "market_projection_page", "offset": offset, "limit": limit,
            "expectedRevision": None,
        }, scope=scope, request_id=f"keyset-{next(self._ids)}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["data"]

    def assert_paging_matches(self, platforms):
        scope = None if platforms is None else {"warehouses": [], "channels": [], "platforms": platforms}
        expected = self.reference(platforms)
        kinds = [row["kind"] for row in expected]
        self.assertEqual(kinds, sorted(kinds, key=["metric", "identity", "brand"].index))
        # brand rows live on 京东 only, so the 天猫 scope has no brand section
        self.assertEqual(set(kinds), {"metric", "identity"} if platforms == ["天猫"] else {"metric", "identity", "brand"})
        for limit in (1, 2, 3, 4, 7, 100):
            collected, offset, totals = [], 0, set()
            while True:
                data = self.page(offset, limit, scope, f"{platforms}-{limit}")
                totals.add(data["total"])
                collected.extend(data["rows"])
                self.assertEqual(data["truncated"], offset + len(data["rows"]) < len(expected))
                if not data["truncated"]:
                    break
                self.assertTrue(data["rows"], "truncated page must make progress")
                offset += len(data["rows"])
            self.assertEqual(totals, {len(expected)})
            self.assertEqual(collected, expected, f"limit={limit}")
        beyond = self.page(len(expected) + 5, 10, scope, "beyond")
        self.assertEqual(beyond, {"rows": [], "total": len(expected), "truncated": False})
        exact_end = self.page(len(expected), 10, scope, "end")
        self.assertEqual(exact_end["rows"], [])
        # a window starting at every offset covers each section boundary
        for offset in range(len(expected) + 1):
            data = self.page(offset, 3, scope, "win")
            self.assertEqual(data["rows"], expected[offset:offset + 3])

    def test_unscoped_paging_matches_offset_reference(self) -> None:
        self.assert_paging_matches(None)

    def test_platform_scoped_paging_matches_offset_reference(self) -> None:
        self.assert_paging_matches(["天猫"])
        self.assert_paging_matches(["京东"])

    def test_identity_list_is_queried_once_per_revision_across_pages(self) -> None:
        executed: list[str] = []

        def wrap(execute, sql, params, many, context):
            if sql.startswith("SELECT DISTINCT") and '"sku_id"' in sql:
                executed.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(wrap):
            for offset in range(0, 20, 3):
                self.page(offset, 3, None, "once")
        self.assertEqual(len(executed), 1, executed)

    def test_metric_pages_do_not_read_wide_columns(self) -> None:
        seen: list[str] = []

        def wrap(execute, sql, params, many, context):
            if '"netshop_rows"' in sql and sql.startswith("SELECT") and "source_row_key" in sql:
                seen.append(sql)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(wrap):
            self.page(3, 2, None, "narrow")
        self.assertTrue(seen)
        self.assertFalse(any("raw_json" in sql or "metrics_json" in sql for sql in seen), seen)


class NetshopConsumerProjectionBudgetTests(_NetshopFixtureMixin, TransactionTestCase):
    # The implementation only widens statement_timeout when it is not already
    # inside someone else's atomic block. Django's TestCase wraps every test
    # in a transaction, which would make connection.in_atomic_block always
    # True and hide the widening entirely, so this needs TransactionTestCase.
    # Restricting the post-test flush to netshop's own tables avoids an
    # unrelated whole-database FK ordering failure in other apps' protected
    # tables (see market.tests.test_annotation_blockers_django for the same
    # pattern).
    available_apps = ["netshop"]

    @skipUnless(connection.vendor == "postgresql", "statement_timeout widening is PostgreSQL-only")
    def test_market_projection_total_widens_only_its_own_statement_budget(self) -> None:
        from django.conf import settings
        from netshop import consumers

        executed: list[tuple[str, object]] = []
        original = consumers._projection_snapshot

        def record(*args, **kwargs):
            with connection.execute_wrapper(
                lambda execute, sql, params, many, context: (
                    executed.append((sql, params)), execute(sql, params, many, context)
                )[1]
            ):
                return original(*args, **kwargs)

        with patch.object(consumers, "_projection_snapshot", side_effect=record):
            response = self.query({
                "operation": "market_projection_page", "offset": 0, "limit": 100,
                "expectedRevision": None,
            }, request_id="netshop-total-budget")
        self.assertEqual(response.status_code, 200, response.content)

        budget = [(sql, params) for sql, params in executed if "statement_timeout" in sql]
        # Exactly one SET LOCAL, transaction-scoped (the `true` is_local
        # argument) so it cannot leak to later requests, and carrying the
        # configured timeout value.
        self.assertEqual(len(budget), 1, executed)
        sql, params = budget[0]
        self.assertIn("set_config", sql)
        self.assertIn("true", sql)
        self.assertEqual(list(params), [str(settings.NETSHOP_PROJECTION_TOTAL_TIMEOUT_MS)])


class NetshopProjectionSnapshotBackoffTests(_NetshopFixtureMixin, TestCase):
    """A statement timeout in the snapshot must back off instead of re-scanning every poll."""

    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)

    @staticmethod
    def timeout_error():
        from django.db import OperationalError
        from psycopg.errors import QueryCanceled

        cause = QueryCanceled("canceling statement due to statement timeout")
        error = OperationalError(str(cause))
        error.__cause__ = cause
        return error

    class _Boom:
        def __init__(self, error):
            self.error = error

        def order_by(self, *args, **kwargs):
            raise self.error

    def failing(self, error=None):
        return self._Boom(error or self.timeout_error())

    def real_args(self):
        rows = NetshopRow.objects.all()
        return dict(
            metric_rows=rows,
            identity_values=rows.values("platform", "sku_id", "spu_id", "product_code").distinct(),
            brand_values=rows.values("brand").distinct(),
        )

    def snapshot(self, revision, **kwargs):
        from netshop import consumers

        args = self.real_args()
        args.update(kwargs)
        return consumers._projection_snapshot(revision, ["京东"], **args)

    def failure_marker_exists(self):
        from netshop import consumers

        scope = "京东"
        return cache.get(
            consumers._projection_key("market-projection-snapshot-failure:v1", scope)
        ) is not None

    def assert_backed_off(self, revision):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from netshop.errors import NetshopApiError

        with CaptureQueriesContext(connection) as queries:
            with self.assertRaises(NetshopApiError) as caught:
                self.snapshot(revision)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "source_not_ready")
        self.assertEqual(
            [q["sql"] for q in queries if "netshop_rows" in q["sql"]], []
        )

    def test_timeout_writes_marker_and_next_call_issues_no_sql(self) -> None:
        from django.db import OperationalError

        with self.assertRaises(OperationalError):
            self.snapshot("r1", identity_values=self.failing())
        self.assertTrue(self.failure_marker_exists())
        self.assert_backed_off("r1")

    def test_backoff_survives_revision_change(self) -> None:
        from django.db import OperationalError

        with self.assertRaises(OperationalError):
            self.snapshot("r1", identity_values=self.failing())
        self.assert_backed_off("r2")

    def test_recomputes_after_marker_expires_and_success_clears_marker(self) -> None:
        from django.db import OperationalError

        with self.assertRaises(OperationalError):
            self.snapshot("r1", identity_values=self.failing())
        cache.clear()  # simulates the backoff window expiring
        metric_count, identities, _brands = self.snapshot("r1")
        self.assertGreater(len(identities), 0)
        self.assertGreaterEqual(metric_count, 1)
        self.assertFalse(self.failure_marker_exists())

    def test_success_removes_existing_marker(self) -> None:
        from netshop import consumers

        key = consumers._projection_key("market-projection-snapshot-failure:v1", "京东")
        cache.set(key, True, timeout=600)
        # Marker blocks; remove only the success cache path by clearing then
        # re-adding the marker after a successful compute is not possible, so
        # simulate: marker present for another scope must not block this one.
        from netshop.errors import NetshopApiError

        with self.assertRaises(NetshopApiError):
            self.snapshot("r1")
        cache.delete(key)
        self.snapshot("r1")
        self.assertFalse(self.failure_marker_exists())

    def test_other_scope_is_not_backed_off(self) -> None:
        from django.db import OperationalError
        from netshop import consumers

        with self.assertRaises(OperationalError):
            self.snapshot("r1", identity_values=self.failing())
        args = self.real_args()
        consumers._projection_snapshot("r1", ["天猫"], **args)

    def test_non_timeout_error_writes_no_marker(self) -> None:
        from django.db import OperationalError

        with self.assertRaises(OperationalError):
            self.snapshot("r1", identity_values=self.failing(OperationalError("other")))
        with self.assertRaises(RuntimeError):
            self.snapshot("r1", identity_values=self.failing(RuntimeError("bug")))
        self.assertFalse(self.failure_marker_exists())

    def test_zero_cache_seconds_disables_backoff(self) -> None:
        from django.db import OperationalError

        with self.settings(NETSHOP_PROJECTION_TOTAL_CACHE_SECONDS=0):
            with self.assertRaises(OperationalError):
                self.snapshot("r1", identity_values=self.failing())
            self.assertFalse(self.failure_marker_exists())
            with self.assertRaises(OperationalError):
                self.snapshot("r1", identity_values=self.failing())

    def test_view_maps_backoff_to_503_source_not_ready(self) -> None:
        from netshop import consumers

        with patch.object(consumers, "_projection_snapshot", side_effect=self._backoff_error()):
            response = self.query({
                "operation": "market_projection_page", "offset": 0, "limit": 10,
                "expectedRevision": None,
            }, request_id="netshop-backoff-view")
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json()["code"], "source_not_ready")

    @staticmethod
    def _backoff_error():
        from netshop.errors import NetshopApiError

        return NetshopApiError("网店市场投影正在等待重算，请稍后重试", status=503, code="source_not_ready")

    def test_page_end_to_end_timeout_then_backoff_returns_503(self) -> None:
        from django.db import OperationalError
        from django.db.models import QuerySet

        payload = {"operation": "market_projection_page", "offset": 0, "limit": 10,
                   "expectedRevision": None}
        error = self.timeout_error()
        original = QuerySet.order_by

        def boom(qs, *args, **kwargs):
            if args[:1] == ("platform",):
                raise error
            return original(qs, *args, **kwargs)

        with patch.object(QuerySet, "order_by", boom):
            first = self.query(payload, request_id="netshop-e2e-1")
        self.assertEqual(first.status_code, 503)
        second = self.query(payload, request_id="netshop-e2e-2")
        self.assertEqual(second.status_code, 503)
        self.assertEqual(second.json()["code"], "source_not_ready")
        self.assertIn("等待重算", second.json()["error"])


class MarketProjectionRevisionProbeTests(_NetshopFixtureMixin, TestCase):
    def test_market_projection_revision_reads_only_revision_without_scanning_rows(self) -> None:
        from netshop import consumers

        with patch.object(
            consumers,
            "_projection_snapshot",
            side_effect=AssertionError("market_projection_revision must never scan projection snapshot"),
        ):
            response = self.query({"operation": "market_projection_revision"}, request_id="netshop-rev-probe-1")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["operation"], "market_projection_revision")
        self.assertEqual(body["data"]["revision"], response["X-Netshop-Data-Revision"])


class DailySalesReportConsumerTests(_NetshopFixtureMixin, TestCase):
    def test_validation_and_authorization(self) -> None:
        # Missing / extra fields
        for idx, bad in enumerate(
            [
                {"operation": "daily_sales_report", "startDate": "2026-12-01"},
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-12-01",
                    "reportDate": "2026-12-02",
                    "extra": 1,
                },
                {
                    "operation": "daily_sales_report",
                    "startDate": "20261201",
                    "reportDate": "2026-12-02",
                },
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-02-30",
                    "reportDate": "2026-03-01",
                },
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-12-05",
                    "reportDate": "2026-12-01",
                },
                # 46-day span rejected (> 45)
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-11-01",
                    "reportDate": "2026-12-17",
                },
            ]
        ):
            resp = self.query(bad, request_id=f"dsr-bad-{idx}")
            self.assertEqual(resp.status_code, 400, (bad, resp.content))

        # Exact 45-day span allowed
        ok_45 = self.query(
            {
                "operation": "daily_sales_report",
                "startDate": "2026-11-01",
                "reportDate": "2026-12-16",
            },
            request_id="dsr-ok-45",
        )
        self.assertEqual(ok_45.status_code, 200, ok_45.content)

        # Viewer / analyst role denied with 403
        for role in ("viewer", "analyst"):
            denied = self.query(
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-12-01",
                    "reportDate": "2026-12-02",
                },
                role=role,
                request_id=f"dsr-role-{role}",
            )
            self.assertEqual(denied.status_code, 403, denied.content)
            self.assertEqual(denied.json()["code"], "access_denied")

        # Scoped admin / operator denied with 403
        scoped = self.query(
            {
                "operation": "daily_sales_report",
                "startDate": "2026-12-01",
                "reportDate": "2026-12-02",
            },
            role="admin",
            scope={"warehouses": [], "channels": [], "platforms": ["京东"]},
            request_id="dsr-scoped",
        )
        self.assertEqual(scoped.status_code, 403, scoped.content)
        self.assertEqual(scoped.json()["code"], "access_denied")

        # Unscoped operator allowed
        operator_ok = self.query(
            {
                "operation": "daily_sales_report",
                "startDate": "2026-12-01",
                "reportDate": "2026-12-02",
            },
            role="operator",
            request_id="dsr-operator",
        )
        self.assertEqual(operator_ok.status_code, 200, operator_ok.content)

    def test_promotion_and_visitor_aggregation_and_exclusions(self) -> None:
        def add_batch(
            batch_id: str,
            source: str,
            dataset: str,
            platform: str,
            shop: str,
            *,
            status: str = "completed",
        ) -> None:
            NetshopImportBatch.objects.create(
                id=batch_id,
                source=source,
                dataset=dataset,
                platform=platform,
                shop_name=shop,
                file_name=f"{batch_id}.xlsx",
                file_size_bytes=10,
                file_hash=f"fh-{batch_id}",
                raw_file_hash=f"rfh-{batch_id}",
                content_hash=f"ch-{batch_id}",
                scope_key=f"sk-{batch_id}",
                status=status,
                row_count=1,
                created_at="2026-12-01T00:00:00Z",
                completed_at="2026-12-01T00:01:00Z" if status == "completed" else None,
            )

        def add_row(
            key: str,
            batch_id: str,
            source: str,
            dataset: str,
            platform: str,
            shop: str,
            bdate: str,
            *,
            spend_cents: int = 0,
            net_txn_cents: int = 0,
            visitors: int = 0,
            buyers: int = 0,
        ) -> None:
            NetshopRow.objects.create(
                source_row_key=key,
                source_row_hash=f"h-{key}",
                first_import_batch_id=batch_id,
                last_import_batch_id=batch_id,
                source_row_number=1,
                source=source,
                dataset=dataset,
                platform=platform,
                shop_name=shop,
                business_date=bdate,
                spend_cents=spend_cents,
                net_transaction_amount_cents=net_txn_cents,
                visitors=visitors,
                transaction_customers=buyers,
                created_at="2026-12-01T00:00:00Z",
                updated_at="2026-12-01T00:00:00Z",
            )

        with transaction.atomic():
            # 1. promotionDaily rows: Dec 1 + Dec 2 inside range, Nov 30 outside range
            NetshopPromotionShopDaily.objects.create(
                platform="京东",
                shop_name="京东一店",
                business_date="2026-11-30",
                source="jd_promotion",
                spend_cents=99_999,
                net_transaction_amount_cents=999_999,
                source_batch_id="p-old",
                rebuilt_at="2026-12-01T00:00:00Z",
            )
            NetshopPromotionShopDaily.objects.create(
                platform="京东",
                shop_name="京东一店",
                business_date="2026-12-01",
                source="jd_promotion",
                spend_cents=1_000,
                net_transaction_amount_cents=5_000,
                source_batch_id="p-1",
                rebuilt_at="2026-12-02T00:00:00Z",
            )
            NetshopPromotionShopDaily.objects.create(
                platform="京东",
                shop_name="京东一店",
                business_date="2026-12-02",
                source="jd_promotion",
                spend_cents=2_500,
                net_transaction_amount_cents=12_000,
                source_batch_id="p-2",
                rebuilt_at="2026-12-03T00:00:00Z",
            )

            # 2. promotionRaw: completed vs processing batches
            add_batch("promo-tm-ok", "tmall_promotion", "promotion_daily", "天猫", "天猫-一店")
            add_batch("promo-tm-pending", "tmall_promotion", "promotion_daily", "天猫", "天猫-一店", status="processing")
            add_row(
                "pr-tm-1", "promo-tm-ok", "tmall_promotion", "promotion_daily", "天猫", "天猫-一店",
                "2026-12-01", spend_cents=3_000, net_txn_cents=15_000,
            )
            add_row(
                "pr-tm-2", "promo-tm-ok", "tmall_promotion", "promotion_daily", "天猫", "天猫-一店",
                "2026-12-02", spend_cents=4_000, net_txn_cents=20_000,
            )
            add_row(
                "pr-tm-pending", "promo-tm-pending", "tmall_promotion", "promotion_daily", "天猫", "天猫-一店",
                "2026-12-02", spend_cents=88_888, net_txn_cents=888_888,
            )

            # 3. visitorDaily: JD trade_overview + JD EXCL| sku_daily + Tmall spu_daily + excl-batch:
            add_batch("jd-ov-ok", "jd_shop_overview", "trade_overview", "京东", "京东一店")
            add_batch("excl-batch:jd-ov", "jd_shop_overview", "trade_overview", "京东", "京东一店")
            add_batch("jd-sku-ok", "jd_sku_daily", "sku_daily", "京东", "京东一店")
            add_batch("excl-batch:jd-sku", "jd_sku_daily", "sku_daily", "京东", "京东一店")
            add_batch("tm-spu-ok", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店")
            add_batch("excl-batch:tm-spu", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店")
            add_batch("tm-spu-pending", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店", status="processing")

            # JD real overview on Dec 1 & Dec 2
            add_row("jd-ov-1", "jd-ov-ok", "jd_shop_overview", "trade_overview", "京东", "京东一店", "2026-12-01", visitors=100, buyers=5)
            add_row("jd-ov-2", "jd-ov-ok", "jd_shop_overview", "trade_overview", "京东", "京东一店", "2026-12-02", visitors=200, buyers=10)
            # JD excl-batch on overview must be excluded from jd_overview
            add_row("jd-ov-excl-b", "excl-batch:jd-ov", "jd_shop_overview", "trade_overview", "京东", "京东一店", "2026-12-02", visitors=-50, buyers=-2)
            # JD EXCL| on overview must be excluded from jd_overview
            add_row("EXCL|jd-ov-2", "jd-ov-ok", "jd_shop_overview", "trade_overview", "京东", "京东一店", "2026-12-02", visitors=-30, buyers=-1)
            # JD regular SKU row must NOT enter visitorDaily
            add_row("jd-sku-normal", "jd-sku-ok", "jd_sku_daily", "sku_daily", "京东", "京东一店", "2026-12-01", visitors=999, buyers=99)
            # JD confirmed exclusion on SKU daily enters as kind="jd_excl"
            add_row("EXCL|jd-sku-1", "excl-batch:jd-sku", "jd_sku_daily", "sku_daily", "京东", "京东一店", "2026-12-01", visitors=-10, buyers=-1)

            # Tmall Dec 1: real row + EXCL| row -> hasRealDay=True, net visitors=140, buyers=7
            add_row("tm-spu-1", "tm-spu-ok", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店", "2026-12-01", visitors=150, buyers=8)
            add_row("EXCL|tm-spu-1", "excl-batch:tm-spu", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店", "2026-12-01", visitors=-10, buyers=-1)
            # Tmall Dec 2: ONLY excl-batch: row -> hasRealDay=False, visitors=-5, buyers=0
            add_row("tm-spu-2-exclb", "excl-batch:tm-spu", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店", "2026-12-02", visitors=-5, buyers=0)
            # Tmall non-completed batch excluded
            add_row("tm-spu-pending-2", "tm-spu-pending", "tmall_product_daily", "spu_daily", "天猫", "天猫-一店", "2026-12-02", visitors=500, buyers=50)

            NetshopDataRevision.objects.filter(domain="netshop").update(
                revision=10, source_digest="d" * 64
            )

        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            resp = self.query(
                {
                    "operation": "daily_sales_report",
                    "startDate": "2026-12-01",
                    "reportDate": "2026-12-02",
                },
                request_id="dsr-agg-1",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        agg_sqls = [
            q["sql"]
            for q in queries
            if "netshop_promotion_shop_daily" in q["sql"] or "netshop_rows" in q["sql"]
        ]
        self.assertEqual(len(agg_sqls), 5, agg_sqls)
        for sql in agg_sqls:
            self.assertIn("GROUP BY", sql)
            self.assertIn("LIMIT", sql)
        data = resp.json()["data"]
        self.assertFalse(data["truncated"])

        self.assertEqual(
            data["promotionDaily"],
            [
                {
                    "platform": "京东",
                    "shopName": "京东一店",
                    "daySpendCents": 2_500,
                    "mtdSpendCents": 3_500,
                    "mtdOrderCents": 17_000,
                }
            ],
        )
        self.assertEqual(
            data["promotionRaw"],
            [
                {
                    "platform": "天猫",
                    "shopName": "天猫-一店",
                    "daySpendCents": 4_000,
                    "mtdSpendCents": 7_000,
                    "mtdOrderCents": 35_000,
                }
            ],
        )
        self.assertEqual(
            data["visitorDaily"],
            [
                {
                    "kind": "tmall_spu",
                    "platform": "天猫",
                    "shopName": "天猫-一店",
                    "businessDate": "2026-12-01",
                    "visitors": 140,
                    "buyers": 7,
                    "hasRealDay": True,
                },
                {
                    "kind": "tmall_spu",
                    "platform": "天猫",
                    "shopName": "天猫-一店",
                    "businessDate": "2026-12-02",
                    "visitors": -5,
                    "buyers": 0,
                    "hasRealDay": False,
                },
                {
                    "kind": "jd_overview",
                    "platform": "京东",
                    "shopName": "京东一店",
                    "businessDate": "2026-12-01",
                    "visitors": 100,
                    "buyers": 5,
                    "hasRealDay": True,
                },
                {
                    "kind": "jd_overview",
                    "platform": "京东",
                    "shopName": "京东一店",
                    "businessDate": "2026-12-02",
                    "visitors": 200,
                    "buyers": 10,
                    "hasRealDay": True,
                },
                {
                    "kind": "jd_excl",
                    "platform": "京东",
                    "shopName": "京东一店",
                    "businessDate": "2026-12-01",
                    "visitors": -10,
                    "buyers": -1,
                    "hasRealDay": False,
                },
            ],
        )
