from __future__ import annotations

import json
import uuid
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from inventory import jd_logistics as pop_service
from inventory import jd_self_operated as selfop_service
from inventory.errors import InventoryApiError
from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsFact, JdLogisticsScope
from inventory.models import InventoryWriteAuthority
from sales.tests.factories import TEST_SECRET, signed_headers


ACTOR = "selfop-test@example.invalid"
URL = "/api/inventory/jd-self-operated"


def _bill_row(
    bill_type: str,
    *,
    bill_no: str = "BILL-001",
    fee_id: str = "",
    po_no: str = "",
    doc_no: str = "",
    settle_cents: int = 12500,
    orig_cents: int = 13000,
    discount_cents: int = 500,
    adjust_cents: int = 0,
    biz_date: str = "2026-12-20",
):
    return {
        "billType": bill_type,
        "billNo": bill_no,
        "feeId": fee_id,
        "poNo": po_no,
        "docNo": doc_no,
        "bizDate": biz_date,
        "feeType": "基础费用",
        "warehouse": "广州仓",
        "productCode": "SKU-100",
        "productName": "商用直饮机",
        "qty": 2,
        "originalAmountCents": orig_cents,
        "discountAmountCents": discount_cents,
        "adjustAmountCents": adjust_cents,
        "settleAmountCents": settle_cents,
    }


def _import_bills_payload(rows, **extra):
    payload = {
        "operation": "import_logistics_bills",
        "supplierCode": "fssmst",
        "supplierName": "佛山市马思图电器科技有限公司",
        "rangeStart": "2026-12-01",
        "rangeEnd": "2026-12-20",
        "fileName": "jdl-bills.xlsx",
        "rawFileHash": "a" * 64,
        "rows": rows,
    }
    payload.update(extra)
    return payload


class SelfOperatedLogisticsBillTests(TestCase):
    def setUp(self):
        InventoryWriteAuthority.objects.filter(id=1).update(
            status="postgres",
            authority_epoch=uuid.uuid4(),
            cutover_id="selfop-bill-test",
            migration_verify_run_id="selfop-bill-test",
            activated_at=timezone.now(),
        )

    def test_strict_isolation_outside_pop_source_kinds(self):
        self.assertNotIn(selfop_service.LOGISTICS_BILL_KIND, pop_service.SOURCE_KINDS)
        self.assertNotIn(selfop_service.PRODUCT_MASTER_KIND, pop_service.SOURCE_KINDS)

        rows = [
            _bill_row(code, bill_no=f"B-{idx}", fee_id=f"FEE-{idx}", settle_cents=1000 * idx)
            for idx, (code, _label) in enumerate(selfop_service.LOGISTICS_BILL_TYPES, 1)
        ]
        res = selfop_service.import_payload(_import_bills_payload(rows), ACTOR)
        self.assertEqual(res["status"], "imported")
        self.assertEqual(res["rowCount"], 7)

        pop_opts = pop_service.options()
        self.assertEqual(pop_opts["scopeRevisions"], [])
        self.assertFalse(
            any(d["id"].startswith(selfop_service.PREFIX) for d in pop_opts["departments"])
        )
        self.assertTrue(
            JdLogisticsScope.objects.filter(source_kind=selfop_service.LOGISTICS_BILL_KIND).exists()
        )

    def test_all_7_bill_types_normalization_and_signed_amount_preservation(self):
        # Mix canonical codes, Chinese labels, aliases, yuan strings, and negative credit bills.
        rows = [
            _bill_row("运输转运费-中小件", bill_no="B1", fee_id="F1", settle_cents=15000),
            _bill_row("运输转运费（大件）", bill_no="B2", fee_id="F2", settle_cents=25000),
            _bill_row("TC增值-中小件", bill_no="B3", fee_id="F3", settle_cents=-4200, orig_cents=-4200, discount_cents=0),
            _bill_row("transport_delivery_large", bill_no="B4", fee_id="F4", settle_cents=31000),
            _bill_row("运输费-备件", bill_no="B5", fee_id="F5", settle_cents=1800),
            _bill_row("仓储服务费-备件", bill_no="B6", fee_id="F6", settle_cents=6400),
            _bill_row("收派服务费", bill_no="B7", fee_id="F7", settle_cents=-950, orig_cents=-950, discount_cents=0),
        ]
        res = selfop_service.import_payload(_import_bills_payload(rows), ACTOR)
        self.assertEqual(res["status"], "imported")
        # 15000 + 25000 - 4200 + 31000 + 1800 + 6400 - 950 = 74050
        self.assertEqual(res["netSettleAmountCents"], 74050)

        view = selfop_service.read("logistics_bills", {"departmentId": "jd-selfop-fssmst", "page": 1, "pageSize": 50})
        self.assertTrue(view["hasData"])
        self.assertEqual(view["summary"]["billCount"], 7)
        self.assertEqual(view["summary"]["netSettleAmountCents"], 74050)
        self.assertEqual(view["summary"]["positiveCount"], 5)
        self.assertEqual(view["summary"]["negativeCount"], 2)
        self.assertEqual(view["summary"]["positiveAmountCents"], 79200)
        self.assertEqual(view["summary"]["negativeAmountCents"], -5150)

        with self.assertRaises(InventoryApiError):
            selfop_service.import_payload(
                _import_bills_payload([_bill_row("未知账单类型", bill_no="BX", fee_id="FX")]),
                ACTOR,
            )

    def test_billing_number_dedup_inline_and_across_batches(self):
        # Exact identical duplicate row inside same upload collapses cleanly;
        # conflicting amount on same feeId rejects with duplicate_row_identity.
        row1 = _bill_row("tc_value_added_small", bill_no="B100", fee_id="FEE-100", settle_cents=5000)
        row2 = _bill_row("transport_transfer_small", bill_no="B101", fee_id="FEE-101", settle_cents=8000)
        res1 = selfop_service.import_payload(_import_bills_payload([row1, dict(row1), row2]), ACTOR)
        self.assertEqual(res1["status"], "imported")
        self.assertEqual(res1["rowCount"], 2)
        self.assertEqual(res1["dedupedCount"], 1)

        # Re-importing exact same authoritative set returns duplicate
        res_dup = selfop_service.import_payload(_import_bills_payload([row1, row2], rawFileHash="b" * 64), ACTOR)
        self.assertEqual(res_dup["status"], "duplicate")

        # Incremental upload containing overlapping FEE-101 + new FEE-102 merges without double counting FEE-101
        row3 = _bill_row("pickup_delivery", bill_no="B102", fee_id="FEE-102", settle_cents=2200)
        res2 = selfop_service.import_payload(_import_bills_payload([row2, row3], rawFileHash="c" * 64), ACTOR)
        self.assertEqual(res2["status"], "imported")
        self.assertEqual(res2["rowCount"], 3)
        self.assertEqual(res2["dedupedCount"], 1)
        self.assertEqual(res2["netSettleAmountCents"], 15200)

        # Conflicting amount for same feeId within batch fails closed
        bad_conflict = _bill_row("tc_value_added_small", bill_no="B100", fee_id="FEE-100", settle_cents=9999)
        with self.assertRaises(InventoryApiError) as ctx:
            selfop_service.import_payload(_import_bills_payload([row1, bad_conflict], rawFileHash="d" * 64), ACTOR)
        self.assertEqual(ctx.exception.code, "duplicate_row_identity")

    def test_reconciliation_crosscheck_against_self_operated_recon(self):
        # Import VC AP reconciliation rows (with PO-1001 and an unmatched expense doc with empty purchaseNumber)
        selfop_service.import_payload(
            {
                "operation": "import_reconciliation",
                "supplierCode": "fssmst",
                "supplierName": "佛山市马思图电器科技有限公司",
                "rangeStart": "2026-12-01",
                "rangeEnd": "2026-12-20",
                "fileName": "recon.json",
                "rawFileHash": "e" * 64,
                "rows": [
                    {
                        "docId": "EXP-1",
                        "docCode": "TC-2026-01",
                        "rootType": "TC运费",
                        "subType": "TC转运费",
                        "purchaseNumber": "PO-1001",
                        "bizDate": "2026-12-10",
                        "amountCents": -15000,
                    },
                    {
                        "docId": "EXP-2",
                        "docCode": "WH-2026-02",
                        "rootType": "供应商仓储服务费",
                        "subType": "备件仓储",
                        "purchaseNumber": "",
                        "bizDate": "2026-12-12",
                        "amountCents": -6000,
                    },
                ],
            },
            ACTOR,
        )
        # Import logistics bills: one matches PO-1001, one has empty poNo (must NOT false-match EXP-2!)
        selfop_service.import_payload(
            _import_bills_payload(
                [
                    _bill_row("tc_value_added_small", bill_no="B-TC1", fee_id="F-TC1", po_no="PO-1001", settle_cents=15000),
                    _bill_row("storage_spare", bill_no="B-WH1", fee_id="F-WH1", po_no="", settle_cents=6400),
                ]
            ),
            ACTOR,
        )
        cross = selfop_service.read("logistics_reconciliation", {"departmentId": "jd-selfop-fssmst", "page": 1, "pageSize": 20})
        recon = cross["reconciliation"]
        self.assertEqual(recon["matchedCount"], 1)
        self.assertEqual(recon["unmatchedBillCount"], 1)
        self.assertEqual(recon["unmatchedReconCount"], 1)
        self.assertEqual(recon["matchedPairs"][0]["poNo"], "PO-1001")
        self.assertEqual(recon["matchedPairs"][0]["offsetSumCents"], 0)
        self.assertEqual(recon["billNetSettleAmountCents"], 21400)
        self.assertEqual(recon["reconNetAmountCents"], -21000)
        self.assertEqual(recon["offsetSumCents"], 400)

    @override_settings(DJANGO_PROCESS_ROLE="development")
    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_http_endpoints_and_vc_product_master_import(self):
        bill_body = json.dumps(
            _import_bills_payload([_bill_row("transport_spare", bill_no="HTTP-B1", fee_id="HTTP-F1", settle_cents=4300)])
        ).encode("utf-8")
        post_headers = signed_headers(
            URL,
            method="POST",
            body=bill_body,
            role="admin",
            email=ACTOR,
            secret=TEST_SECRET,
            request_id="req-bill-1",
        )
        resp = self.client.post(URL, data=bill_body, content_type="application/json", headers=post_headers)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["data"]["rowCount"], 1)

        get_url = f"{URL}?operation=logistics_bills&departmentId=jd-selfop-fssmst"
        get_headers = signed_headers(
            get_url,
            method="GET",
            role="viewer",
            email=ACTOR,
            secret=TEST_SECRET,
            request_id="req-bill-get-1",
        )
        get_resp = self.client.get(get_url, headers=get_headers)
        self.assertEqual(get_resp.status_code, 200, get_resp.content)
        self.assertEqual(get_resp.json()["data"]["summary"]["netSettleAmountCents"], 4300)

        # VC product master import
        pm_body = json.dumps(
            {
                "operation": "import_product_master",
                "supplierCode": "fssmst",
                "supplierName": "佛山市马思图电器科技有限公司",
                "snapshotDate": "2026-12-20",
                "fileName": "vc-pm.xlsx",
                "rawFileHash": "f" * 64,
                "rows": [
                    {
                        "spuId": "100297776647",
                        "skuId": "100297776647",
                        "productName": "志高商用开水器",
                        "brand": "CHIGO/志高",
                        "category": "商用开水器",
                        "salesman": "张三",
                        "status": "在售",
                        "skuCount": 1,
                        "priceCents": 189900,
                    }
                ],
            }
        ).encode("utf-8")
        pm_headers = signed_headers(
            URL,
            method="POST",
            body=pm_body,
            role="admin",
            email=ACTOR,
            secret=TEST_SECRET,
            request_id="req-vc-pm-1",
        )
        pm_resp = self.client.post(URL, data=pm_body, content_type="application/json", headers=pm_headers)
        self.assertEqual(pm_resp.status_code, 200, pm_resp.content)
        self.assertEqual(pm_resp.json()["data"]["spuCount"], 1)
        self.assertTrue(
            JdLogisticsBatch.objects.filter(source_kind=selfop_service.PRODUCT_MASTER_KIND, status="imported").exists()
        )
        self.assertEqual(JdLogisticsFact.objects.filter(source_kind=selfop_service.PRODUCT_MASTER_KIND).count(), 1)

        pm_get_url = f"{URL}?operation=product_master&departmentId=jd-selfop-fssmst"
        pm_get_resp = self.client.get(
            pm_get_url,
            headers=signed_headers(pm_get_url, method="GET", role="viewer", email=ACTOR, secret=TEST_SECRET, request_id="req-vc-pm-get"),
        )
        self.assertEqual(pm_get_resp.status_code, 200, pm_get_resp.content)
        self.assertEqual(pm_get_resp.json()["data"]["items"][0]["spuId"], "100297776647")

        # Verify Next.js Worker route proxy allows all new GET/POST operations and filter keys
        from pathlib import Path

        route_src = (Path(__file__).resolve().parents[3] / "app/api/inventory/jd-self-operated/route.ts").read_text("utf-8")
        for token in (
            "logistics_bills",
            "logistics_reconciliation",
            "product_master",
            "billType",
            "feeType",
            "billNo",
            "poNo",
            "import_logistics_bills",
            "import_product_master",
        ):
            self.assertIn(token, route_src)

    def test_historical_batch_date_range_preserved_and_flat_rows_derive_biz_dates(self):
        from datetime import date

        nov_rows = [
            _bill_row(
                "tc_value_added_small",
                bill_no="NOV-B1",
                fee_id="FEE-NOV-1",
                settle_cents=3500,
                biz_date="2026-11-05",
            ),
            _bill_row(
                "transport_transfer_small",
                bill_no="NOV-B2",
                fee_id="FEE-NOV-2",
                settle_cents=4500,
                biz_date="2026-11-20",
            ),
        ]
        nov_res = selfop_service.import_payload(
            _import_bills_payload(
                nov_rows,
                rangeStart="2026-11-01",
                rangeEnd="2026-11-30",
                fileName="nov-bills.xlsx",
                rawFileHash="1" * 64,
            ),
            ACTOR,
        )
        self.assertEqual(nov_res["status"], "imported")
        nov_batch_id = nov_res["batchId"]
        nov_batch = JdLogisticsBatch.objects.get(id=nov_batch_id)
        self.assertEqual(nov_batch.range_start, date(2026, 11, 1))
        self.assertEqual(nov_batch.range_end, date(2026, 11, 30))

        # Incremental flat-row payload WITHOUT rangeStart/rangeEnd (including Chinese header flat dict
        # and overlapping FEE-NOV-2): must derive actual [min_date, max_date] from rows and preserve
        # the historical November batch's range_start..range_end and non-touched fact ownership!
        dec_flat_payload = {
            "operation": "import_logistics_bills",
            "supplierCode": "fssmst",
            "supplierName": "佛山市马思图电器科技有限公司",
            "fileName": "dec-flat-bills.xlsx",
            "rawFileHash": "2" * 64,
            "rows": [
                dict(nov_rows[1]),  # exact duplicate FEE-NOV-2
                _bill_row(
                    "pickup_delivery",
                    bill_no="DEC-B1",
                    fee_id="FEE-DEC-1",
                    settle_cents=2100,
                    biz_date="2026-12-08",
                ),
                {
                    "账单类型": "收派服务费",
                    "账单号": "DEC-B2",
                    "费用编号": "FEE-DEC-2",
                    "业务日期": "2026-12-18",
                    "费用类型": "收派费",
                    "仓库": "广州仓",
                    "商品编码": "SKU-200",
                    "商品名称": "商用制冰机",
                    "数量": 1,
                    "原始金额": "32.50",
                    "优惠金额": "0",
                    "调整金额": "0",
                    "结算金额": "32.50",
                },
            ],
        }
        dec_res = selfop_service.import_payload(dec_flat_payload, ACTOR)
        self.assertEqual(dec_res["status"], "imported")
        self.assertEqual(dec_res["rangeStart"], "2026-11-20")
        self.assertEqual(dec_res["rangeEnd"], "2026-12-18")

        # Historical batch range_start..range_end and FEE-NOV-1 ownership remain 100% intact!
        nov_batch.refresh_from_db()
        self.assertEqual(nov_batch.range_start, date(2026, 11, 1))
        self.assertEqual(nov_batch.range_end, date(2026, 11, 30))
        fee_nov_1 = JdLogisticsFact.objects.get(
            source_kind=selfop_service.LOGISTICS_BILL_KIND,
            document_no="NOV-B1",
        )
        self.assertEqual(fee_nov_1.batch_id, nov_batch_id)

        # Total authoritative bills across scope = 4 unique bills (3500 + 4500 + 2100 + 3250 = 13350)
        view = selfop_service.read("logistics_bills", {"departmentId": "jd-selfop-fssmst", "page": 1, "pageSize": 50})
        self.assertEqual(view["summary"]["billCount"], 4)
        self.assertEqual(view["summary"]["netSettleAmountCents"], 13350)
