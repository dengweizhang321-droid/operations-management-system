from __future__ import annotations

import hashlib
import json
import uuid
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from products.consumers import execute_consumer_query, validate_consumer_request
from products.errors import ProductsApiError
from products.models import ProductShippingRateImportBatch, ProductWriteAuthority
from sales.auth import Principal
from sales.tests.factories import TEST_SECRET, signed_headers


def _hex(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class CompletedShippingRateHashesConsumerTests(TestCase):
    def setUp(self) -> None:
        ProductWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.UUID("33333333-3333-4333-8333-333333333333"),
            cutover_id="products-s2-3-cutover",
            migration_verify_run_id="products-s2-3-verify",
            activated_at=timezone.now(),
        )

    def _create_batch(
        self,
        batch_id: str,
        *,
        status: str,
        raw_file_hash: str,
        created_at: str,
    ) -> ProductShippingRateImportBatch:
        return ProductShippingRateImportBatch.objects.create(
            id=batch_id,
            source="sku_cumulative",
            file_name=f"{batch_id}.xlsx",
            file_size_bytes=1024,
            file_hash=_hex(f"file-{batch_id}"),
            raw_file_hash=raw_file_hash,
            content_hash=_hex(f"content-{batch_id}"),
            scope_key="global",
            published_state_token="0" * 64,
            sheet_name="SKU累计",
            actor_email="admin@example.test",
            status=status,
            source_row_count=10,
            row_count=10,
            created_at=created_at,
            completed_at=created_at if status == "completed" else None,
        )

    def _post_consumer(
        self,
        payload: dict[str, object],
        *,
        role: str = "admin",
        scope: dict[str, list[str]] | None = None,
        request_id: str = "prod-consumer-req",
    ):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self.client.post(
            "/api/products/consumers/query",
            data=body,
            content_type="application/json; charset=utf-8",
            headers=signed_headers(
                "/api/products/consumers/query",
                method="POST",
                body=body,
                role=role,
                scope=scope,
                request_id=request_id,
            ),
        )

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_completed_hashes_filter_status_and_paginate_accurately(self) -> None:
        h1 = _hex("completed-1")
        h2 = _hex("completed-2").upper()  # uppercase must be normalized to lowercase
        h3 = _hex("completed-3")
        h4 = _hex("completed-4")
        h5 = _hex("completed-5")
        h_proc = _hex("processing-1")
        h_fail = _hex("failed-1")

        self._create_batch("b-1", status="completed", raw_file_hash=h1, created_at="2026-08-01T01:00:00Z")
        self._create_batch("b-2", status="completed", raw_file_hash=h2, created_at="2026-08-02T01:00:00Z")
        self._create_batch("b-3", status="completed", raw_file_hash=h3, created_at="2026-08-03T01:00:00Z")
        self._create_batch("b-4", status="completed", raw_file_hash=h4, created_at="2026-08-04T01:00:00Z")
        self._create_batch("b-5", status="completed", raw_file_hash=h5, created_at="2026-08-05T01:00:00Z")
        self._create_batch("b-empty", status="completed", raw_file_hash="", created_at="2026-08-06T01:00:00Z")
        self._create_batch("b-proc", status="processing", raw_file_hash=h_proc, created_at="2026-08-07T01:00:00Z")
        self._create_batch("b-fail", status="failed", raw_file_hash=h_fail, created_at="2026-08-08T01:00:00Z")

        # Page 1: offset=0, limit=2
        r1 = self._post_consumer(
            {"operation": "completed_shipping_rate_hashes", "offset": 0, "limit": 2},
            role="operator",
            request_id="ship-hashes-p1",
        )
        self.assertEqual(r1.status_code, 200, r1.content)
        d1 = r1.json()["data"]
        self.assertEqual(d1["hashes"], [h1, h2.lower()])
        self.assertEqual(d1["total"], 5)
        self.assertEqual(d1["returned"], 2)
        self.assertTrue(d1["truncated"])

        # Page 2: offset=2, limit=2
        r2 = self._post_consumer(
            {"operation": "completed_shipping_rate_hashes", "offset": 2, "limit": 2},
            role="admin",
            request_id="ship-hashes-p2",
        )
        self.assertEqual(r2.status_code, 200, r2.content)
        d2 = r2.json()["data"]
        self.assertEqual(d2["hashes"], [h3, h4])
        self.assertEqual(d2["total"], 5)
        self.assertEqual(d2["returned"], 2)
        self.assertTrue(d2["truncated"])

        # Page 3: offset=4, limit=2
        r3 = self._post_consumer(
            {"operation": "completed_shipping_rate_hashes", "offset": 4, "limit": 2},
            role="admin",
            request_id="ship-hashes-p3",
        )
        self.assertEqual(r3.status_code, 200, r3.content)
        d3 = r3.json()["data"]
        self.assertEqual(d3["hashes"], [h5])
        self.assertEqual(d3["total"], 5)
        self.assertEqual(d3["returned"], 1)
        self.assertFalse(d3["truncated"])

        all_returned = set(d1["hashes"] + d2["hashes"] + d3["hashes"])
        self.assertNotIn(h_proc, all_returned)
        self.assertNotIn(h_fail, all_returned)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_access_control_and_strict_validation(self) -> None:
        valid_payload: dict[str, object] = {
            "operation": "completed_shipping_rate_hashes",
            "offset": 0,
            "limit": 100,
        }
        # viewer and analyst denied with 403 access_denied
        for role in ("viewer", "analyst"):
            resp = self._post_consumer(valid_payload, role=role, request_id=f"deny-{role}")
            self.assertEqual(resp.status_code, 403, resp.content)
            self.assertEqual(resp.json()["code"], "access_denied")

        # scoped operator denied at both HTTP endpoint and consumer layer
        scoped = {"warehouses": [], "channels": [], "platforms": ["京东"]}
        resp_scoped = self._post_consumer(valid_payload, role="operator", scope=scoped, request_id="deny-scoped")
        self.assertEqual(resp_scoped.status_code, 403, resp_scoped.content)
        self.assertEqual(resp_scoped.json()["code"], "access_denied")

        with self.assertRaises(ProductsApiError) as direct_err:
            execute_consumer_query(
                Principal(email="op@example.test", display_name="op", role="operator", scope=scoped),
                validate_consumer_request(valid_payload),
            )
        self.assertEqual(direct_err.exception.status, 403)
        self.assertEqual(direct_err.exception.code, "access_denied")

        # Invalid field sets and out-of-bounds integer parameters -> 400 invalid_request
        bad_payloads: list[dict[str, object]] = [
            {"operation": "completed_shipping_rate_hashes", "offset": 0},
            {"operation": "completed_shipping_rate_hashes", "limit": 10},
            {"operation": "completed_shipping_rate_hashes", "offset": 0, "limit": 10, "extra": 1},
            {"operation": "completed_shipping_rate_hashes", "offset": -1, "limit": 10},
            {"operation": "completed_shipping_rate_hashes", "offset": 100_001, "limit": 10},
            {"operation": "completed_shipping_rate_hashes", "offset": 0, "limit": 0},
            {"operation": "completed_shipping_rate_hashes", "offset": 0, "limit": 1001},
            {"operation": "completed_shipping_rate_hashes", "offset": False, "limit": 10},
            {"operation": "completed_shipping_rate_hashes", "offset": 0, "limit": True},
        ]
        for idx, bad in enumerate(bad_payloads):
            resp = self._post_consumer(bad, role="admin", request_id=f"bad-req-{idx}")
            self.assertEqual(resp.status_code, 400, (bad, resp.content))
            self.assertEqual(resp.json()["code"], "invalid_request")
