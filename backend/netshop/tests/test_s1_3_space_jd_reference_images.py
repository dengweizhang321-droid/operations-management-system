from __future__ import annotations

import hashlib
import os
from unittest.mock import patch
from urllib.parse import urlencode

from django.test import TestCase

from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow
from netshop.query import (
    normalize_allowed_jd_product_image_url,
    product_image_metadata,
    verify_jd_product_image_reference,
)
from sales.tests.factories import TEST_SECRET, signed_headers


class S13SpaceJdReferenceImagesTests(TestCase):
    def setUp(self) -> None:
        self.env_patch = patch.dict(
            os.environ,
            {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET},
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        NetshopDataRevision.objects.update_or_create(
            domain="netshop",
            defaults={"revision": 7, "source_digest": "a" * 64},
        )

        self.tmall_hash = "1" * 64
        self.jd_shop_a_hash = "2" * 64
        self.jd_shop_b_hash = "3" * 64
        self.jd_pending_hash = "4" * 64

        self.tmall_batch = self._create_batch(
            batch_id="batch-tmall-assets-1",
            source="tmall_product_assets",
            dataset="spu_assets",
            platform="天猫",
            shop_name="天猫旗舰店A",
            status="completed",
            snapshot_date="2026-12-20",
        )
        self.jd_a_yimei_batch = self._create_batch(
            batch_id="batch-jd-yimei-a",
            source="jd_yimei_sku",
            dataset="yimei_sku",
            platform="京东",
            shop_name="京东一店",
            status="completed",
            snapshot_date="2026-12-20",
        )
        self.jd_b_master_batch = self._create_batch(
            batch_id="batch-jd-master-b",
            source="jd_product_master",
            dataset="product_master",
            platform="京东",
            shop_name="京东二店",
            status="completed",
            snapshot_date="2026-12-20",
        )
        self.jd_pending_batch = self._create_batch(
            batch_id="batch-jd-pending",
            source="jd_yimei_sku",
            dataset="yimei_sku",
            platform="京东",
            shop_name="京东一店",
            status="pending",
            snapshot_date="2026-12-21",
        )

        # Tmall R2 image
        self._create_row(
            key="row-tmall-r2",
            batch=self.tmall_batch,
            sku_id="",
            spu_id="TM-SPU-1",
            image_content_sha256=self.tmall_hash,
            image_object_key=f"netshop-product-images/v1/{self.tmall_hash}.jpg",
            image_mime_type="image/jpeg",
            image_size_bytes=2048,
        )
        # JD Shop A R2 + http:// CDN image (jd_yimei_sku)
        self._create_row(
            key="row-jd-a-yimei",
            batch=self.jd_a_yimei_batch,
            sku_id="10001001",
            spu_id="SPU-JD-A",
            image_url="http://img10.360buyimg.com/n0/jfs/t1/shop-a-http.jpg",
            image_content_sha256=self.jd_shop_a_hash,
            image_object_key=f"netshop-product-images/v1/{self.jd_shop_a_hash}.png",
            image_mime_type="image/png",
            image_size_bytes=4096,
        )
        # JD Shop A schemeless // CDN image
        self._create_row(
            key="row-jd-a-schemeless",
            batch=self.jd_a_yimei_batch,
            sku_id="10001002",
            spu_id="SPU-JD-A2",
            image_url="//m.360buyimg.com/mobilecms/s750x750_jfs/t1/shop-a-proto-rel.jpg",
        )
        # JD Shop A legacy uppercase scheme & host CDN image with mixed-case path
        self._create_row(
            key="row-jd-a-upper-host",
            batch=self.jd_a_yimei_batch,
            sku_id="10001003",
            spu_id="SPU-JD-A3",
            image_url="HTTP://IMG10.360BUYIMG.COM/n1/CasePath.jpg",
        )
        # JD Shop B https:// CDN + R2 image (jd_product_master)
        self._create_row(
            key="row-jd-b-master",
            batch=self.jd_b_master_batch,
            sku_id="20002001",
            spu_id="SPU-JD-B",
            image_url="https://img14.360buyimg.com/n1/jfs/t1/shop-b-https.jpg",
            image_content_sha256=self.jd_shop_b_hash,
            image_object_key=f"netshop-product-images/v1/{self.jd_shop_b_hash}.webp",
            image_mime_type="image/webp",
            image_size_bytes=3072,
        )
        # Pending batch row (must never be verified or returned)
        self._create_row(
            key="row-jd-pending",
            batch=self.jd_pending_batch,
            sku_id="30003001",
            spu_id="SPU-PENDING",
            image_url="https://img10.360buyimg.com/n0/jfs/t1/pending-only.jpg",
            image_content_sha256=self.jd_pending_hash,
            image_object_key=f"netshop-product-images/v1/{self.jd_pending_hash}.jpg",
            image_mime_type="image/jpeg",
            image_size_bytes=1024,
        )

    def _create_batch(
        self,
        *,
        batch_id: str,
        source: str,
        dataset: str,
        platform: str,
        shop_name: str,
        status: str,
        snapshot_date: str,
    ) -> NetshopImportBatch:
        digest = hashlib.sha256(batch_id.encode()).hexdigest()
        return NetshopImportBatch.objects.create(
            id=batch_id,
            source=source,
            dataset=dataset,
            platform=platform,
            shop_name=shop_name,
            file_name=f"{batch_id}.xlsx",
            file_size_bytes=1024,
            file_hash=digest,
            raw_file_hash=digest,
            content_hash=digest,
            scope_key=digest,
            status=status,
            row_count=1,
            snapshot_date=snapshot_date,
            created_at="2026-12-20T00:00:00Z",
            completed_at="2026-12-20T00:01:00Z" if status == "completed" else None,
        )

    def _create_row(
        self,
        *,
        key: str,
        batch: NetshopImportBatch,
        sku_id: str,
        spu_id: str,
        image_url: str = "",
        image_content_sha256: str = "",
        image_object_key: str = "",
        image_mime_type: str = "",
        image_size_bytes: int | None = None,
    ) -> NetshopRow:
        return NetshopRow.objects.create(
            source_row_key=key,
            source_row_hash=hashlib.sha256(key.encode()).hexdigest(),
            first_import_batch_id=batch.id,
            last_import_batch_id=batch.id,
            source_row_number=2,
            source=batch.source,
            dataset=batch.dataset,
            platform=batch.platform,
            shop_name=batch.shop_name,
            snapshot_date=batch.snapshot_date,
            sku_id=sku_id,
            spu_id=spu_id,
            image_url=image_url,
            image_content_sha256=image_content_sha256,
            image_object_key=image_object_key,
            image_mime_type=image_mime_type,
            image_size_bytes=image_size_bytes,
            created_at="2026-12-20T00:00:00Z",
            updated_at="2026-12-20T00:00:00Z",
        )

    def _get(self, url: str, *, scope=None, role: str = "operator", request_id: str = "s1-3-req"):
        return self.client.get(
            url,
            headers=signed_headers(url, scope=scope, role=role, request_id=request_id),
        )

    def test_normalize_allowed_jd_product_image_url_strict_whitelist(self) -> None:
        self.assertEqual(
            normalize_allowed_jd_product_image_url("http://img10.360buyimg.com/n0/jfs/t1/1.jpg"),
            "https://img10.360buyimg.com/n0/jfs/t1/1.jpg",
        )
        self.assertEqual(
            normalize_allowed_jd_product_image_url("//IMG1.360buyimg.com/n1/a.png?avif=0"),
            "https://img1.360buyimg.com/n1/a.png?avif=0",
        )
        self.assertEqual(
            normalize_allowed_jd_product_image_url("https://m.360buyimg.com/n0/a.webp"),
            "https://m.360buyimg.com/n0/a.webp",
        )
        for bad in [
            "",
            "http://127.0.0.1/n0/a.jpg",
            "https://169.254.169.254/latest/meta-data/",
            "https://evil-360buyimg.com/n0/a.jpg",
            "https://360buyimg.com.evil.com/n0/a.jpg",
            "https://img10.360buyimg.com:8080/n0/a.jpg",
            "https://user@img10.360buyimg.com/n0/a.jpg",
            "https://img10.360buyimg.com/n0/a.jpg#frag",
            "https://img10.360buyimg.com/n0/../secret.jpg",
            "https://img10.360buyimg.com/n0/%2e%2e/secret.jpg",
            "https://img10.360buyimg.com/n0/..%2fsecret.jpg",
            "https://img10.360buyimg.com/n0\\a.jpg",
            "https://img１0.360buyimg.com/n0/a.jpg",
            "https://img10.360buyimg.com/",
        ]:
            self.assertIsNone(normalize_allowed_jd_product_image_url(bad), bad)

    def test_product_image_metadata_supports_jd_and_enforces_platform_and_outlet_isolation(self) -> None:
        jd_scope = {"platforms": ["京东"], "channels": [], "warehouses": []}
        tmall_scope = {"platforms": ["天猫"], "channels": [], "warehouses": []}
        channel_scope = {"platforms": ["京东"], "channels": ["渠道A"], "warehouses": []}

        # Unrestricted admin can read both Tmall and JD R2 images
        res_admin_tmall = self._get(f"/api/netshop/product-images/{self.tmall_hash}/metadata", scope=None, role="admin")
        self.assertEqual(res_admin_tmall.status_code, 200)
        self.assertEqual(res_admin_tmall.json()["item"]["contentHash"], self.tmall_hash)

        res_admin_jd = self._get(f"/api/netshop/product-images/{self.jd_shop_a_hash}/metadata", scope=None, role="admin")
        self.assertEqual(res_admin_jd.status_code, 200)
        self.assertEqual(res_admin_jd.json()["item"]["contentHash"], self.jd_shop_a_hash)

        # JD-only principal can read JD R2 image (no longer hardcoded to ["天猫"]) and cannot read Tmall R2 image
        res_jd_own = self._get(f"/api/netshop/product-images/{self.jd_shop_a_hash}/metadata", scope=jd_scope)
        self.assertEqual(res_jd_own.status_code, 200)
        self.assertEqual(res_jd_own.json()["item"]["mimeType"], "image/png")

        res_jd_tmall = self._get(f"/api/netshop/product-images/{self.tmall_hash}/metadata", scope=jd_scope)
        self.assertEqual(res_jd_tmall.status_code, 404)

        # Tmall-only principal can read Tmall image, cannot read JD image
        res_tmall_jd = self._get(f"/api/netshop/product-images/{self.jd_shop_a_hash}/metadata", scope=tmall_scope)
        self.assertEqual(res_tmall_jd.status_code, 404)

        # Unsupported channel scope is rejected with 403
        res_channel = self._get(f"/api/netshop/product-images/{self.jd_shop_a_hash}/metadata", scope=channel_scope)
        self.assertEqual(res_channel.status_code, 403)

        # Outlet isolation: Shop A outlet can read Shop A hash, cannot read Shop B hash
        outlet_a = urlencode({"outlet": "京东\x1f京东一店"})
        res_shop_a_ok = self._get(f"/api/netshop/product-images/{self.jd_shop_a_hash}/metadata?{outlet_a}", scope=jd_scope)
        self.assertEqual(res_shop_a_ok.status_code, 200)

        res_shop_a_cross = self._get(f"/api/netshop/product-images/{self.jd_shop_b_hash}/metadata?{outlet_a}", scope=jd_scope)
        self.assertEqual(res_shop_a_cross.status_code, 404)

        # Direct query isolation check
        self.assertIsNone(
            product_image_metadata(
                self.jd_shop_b_hash,
                ["京东"],
                outlets=[{"platform": "京东", "shopName": "京东一店"}],
            )
        )

        # Uncompleted batch is never returned
        res_pending = self._get(f"/api/netshop/product-images/{self.jd_pending_hash}/metadata", scope=None, role="admin")
        self.assertEqual(res_pending.status_code, 404)

    def test_verify_jd_product_image_reference_permissions_ownership_and_outlet_isolation(self) -> None:
        jd_scope = {"platforms": ["京东"], "channels": [], "warehouses": []}
        tmall_scope = {"platforms": ["天猫"], "channels": [], "warehouses": []}
        channel_scope = {"platforms": ["京东"], "channels": ["渠道A"], "warehouses": []}

        # Matches http:// stored row when queried as https://
        q_http = urlencode({"imageUrl": "https://img10.360buyimg.com/n0/jfs/t1/shop-a-http.jpg"})
        res_ok = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_http}", scope=jd_scope)
        self.assertEqual(res_ok.status_code, 200, res_ok.content)
        self.assertTrue(res_ok["X-Netshop-Data-Revision"].startswith("7:"))
        self.assertEqual(
            res_ok.json()["item"],
            {
                "imageUrl": "https://img10.360buyimg.com/n0/jfs/t1/shop-a-http.jpg",
                "platform": "京东",
                "shopName": "京东一店",
                "skuId": "10001001",
                "spuId": "SPU-JD-A",
            },
        )

        # Matches // schemeless stored row when queried as // or https://
        q_rel = urlencode({"imageUrl": "//m.360buyimg.com/mobilecms/s750x750_jfs/t1/shop-a-proto-rel.jpg"})
        res_rel = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_rel}", scope=jd_scope)
        self.assertEqual(res_rel.status_code, 200, res_rel.content)
        self.assertEqual(
            res_rel.json()["item"]["imageUrl"],
            "https://m.360buyimg.com/mobilecms/s750x750_jfs/t1/shop-a-proto-rel.jpg",
        )

        # Matches legacy uppercase scheme/host stored row when normalized, but rejects wrong path case
        q_upper_ok = urlencode({"imageUrl": "https://img10.360buyimg.com/n1/CasePath.jpg"})
        res_upper_ok = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_upper_ok}", scope=jd_scope)
        self.assertEqual(res_upper_ok.status_code, 200, res_upper_ok.content)
        self.assertEqual(res_upper_ok.json()["item"]["skuId"], "10001003")
        self.assertEqual(
            res_upper_ok.json()["item"]["imageUrl"],
            "https://img10.360buyimg.com/n1/CasePath.jpg",
        )

        q_upper_wrong_case = urlencode({"imageUrl": "https://img10.360buyimg.com/n1/casepath.jpg"})
        res_upper_wrong_case = self._get(
            f"/api/netshop/product-images/verify-jd-reference?{q_upper_wrong_case}",
            scope=jd_scope,
        )
        self.assertEqual(res_upper_wrong_case.status_code, 404)

        # Tmall-only principal is blocked with 403
        res_tmall = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_http}", scope=tmall_scope)
        self.assertEqual(res_tmall.status_code, 403)

        # Channel-scoped principal is blocked with 403
        res_channel = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_http}", scope=channel_scope)
        self.assertEqual(res_channel.status_code, 403)

        # Outlet isolation: Shop A cannot verify Shop B's JD image (404)
        q_shop_b_with_outlet_a = urlencode(
            {
                "imageUrl": "https://img14.360buyimg.com/n1/jfs/t1/shop-b-https.jpg",
                "outlet": "京东\x1f京东一店",
            }
        )
        res_cross = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_shop_b_with_outlet_a}", scope=jd_scope)
        self.assertEqual(res_cross.status_code, 404)
        self.assertIsNone(
            verify_jd_product_image_reference(
                "https://img14.360buyimg.com/n1/jfs/t1/shop-b-https.jpg",
                outlets=[{"platform": "京东", "shopName": "京东一店"}],
            )
        )

        # Arbitrary 360buyimg.com URL not in DB -> 404
        q_evil = urlencode({"imageUrl": "https://img10.360buyimg.com/n0/evil.jpg"})
        res_evil = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_evil}", scope=jd_scope)
        self.assertEqual(res_evil.status_code, 404)

        # Pending batch row -> 404
        q_pending = urlencode({"imageUrl": "https://img10.360buyimg.com/n0/jfs/t1/pending-only.jpg"})
        res_pending = self._get(f"/api/netshop/product-images/verify-jd-reference?{q_pending}", scope=jd_scope)
        self.assertEqual(res_pending.status_code, 404)

        # Invalid URL / SSRF / duplicate imageUrl / unknown query parameter -> 400
        for bad_query in [
            urlencode({"imageUrl": "http://127.0.0.1/n0/a.jpg"}),
            urlencode({"imageUrl": "https://evil.example/a.jpg"}),
            urlencode({"imageUrl": "https://img10.360buyimg.com/n0/../secret.jpg"}),
            "imageUrl=https%3A%2F%2Fimg10.360buyimg.com%2Fn0%2Fa.jpg&imageUrl=https%3A%2F%2Fimg10.360buyimg.com%2Fn0%2Fb.jpg",
            urlencode({"imageUrl": "https://img10.360buyimg.com/n0/jfs/t1/shop-a-http.jpg", "extra": "1"}),
            "",
        ]:
            res_bad = self._get(f"/api/netshop/product-images/verify-jd-reference?{bad_query}", scope=jd_scope)
            self.assertEqual(res_bad.status_code, 400, f"expected 400 for query={bad_query!r}, got {res_bad.status_code}")
