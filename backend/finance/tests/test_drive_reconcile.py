from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import threading
import time
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from django.test import TestCase

from finance.drive_ingest import (
    DriveBridgeClient,
    _read_xlsx_sheets,
    confirm_drive_import,
    dry_run_workbook_bytes,
    poll_drive_folder,
)
from finance.errors import FinanceApiError
from finance.models import (
    FinanceImportBatch,
    FinanceLine,
    FinanceMonth,
    FinanceWriteAuthority,
)
from finance.reconcile_service import (
    SEVEN_LOGISTICS_BILL_TYPES,
    build_xlsx_workbook,
    compute_erp_vs_finance_reconcile,
    generate_finance_vs_erp_diff_workbook,
    generate_selfop_rebate_reconciliation_workbook,
    is_tc_freight_doc,
)
from sales.tests.factories import TEST_SECRET, signed_headers


BRIDGE_PATH = Path(__file__).resolve().parents[3] / "tools" / "mac" / "dws_local_bridge.py"
BRIDGE_TEST_SECRET = "bridge-test-hmac-secret-at-least-32-bytes"


def _load_bridge_module():
    spec = importlib.util.spec_from_file_location("dws_local_bridge_m6_test", BRIDGE_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_monthly_finance_xlsx(*, month_sheet: str = "26.8", valid: bool = True) -> bytes:
    rows: list[list[object]] = [
        ["2026年8月经营报表", "志高事业部", "志高", "志高", "淘宝"],
        ["", "", "京东", "京东", "天猫"],
        ["", "", "自营旗舰店", "商用厨电店", "志高旗舰店"],
        ["一① 销售额", 300000, 120000, 100000, 80000],
        ["一② 退货金额", -20000, -10000, -5000, -5000],
    ]
    if valid:
        rows.append(["一③ 实际销售金额", 280000, 110000, 95000, 75000])
    rows.extend([
        ["二④ 实际发货成本", 160000, 60000, 55000, 45000],
        ["四① 大毛利", 120000, 50000, 40000, 30000],
        ["四② 大毛利率", "42.86%", "45.45%", "42.11%", "40.00%"],
        ["六① 销售费用合计", 30000, 12000, 10000, 8000],
        ["六④ 小毛利", 90000, 38000, 30000, 22000],
        ["七① 其他费用合计", 10000, 4000, 3500, 2500],
        ["十 利润", 80000, 34000, 26500, 19500],
        ["金蝶科目名称", "志高事业部", "自营旗舰店", "商用厨电店", "志高旗舰店"],
    ])
    if valid:
        rows.extend([
            ["销售费用", 30000, 12000, 10000, 8000],
            ["销售费用_推广费用", 20000, 8000, 7000, 5000],
            ["销售费用_返点", 10000, 4000, 3000, 3000],
        ])
    else:
        rows.append(["管理费用", 10000, 4000, 3500, 2500])
    return build_xlsx_workbook([(month_sheet, rows)])


def _make_shipping_rate_xlsx(*, valid: bool = True, with_duplicate_rows: bool = False) -> bytes:
    header = [""] * 27
    header[1] = "代码"
    header[12] = "实际金额"
    header[25] = "合计快递费"
    header[26] = "快递费占比"

    row1 = [""] * 27
    row1[1] = "SKU-001"
    row1[12] = 1000
    row1[25] = 50
    row1[26] = 0.05 if valid else 0.99  # stale / invalid mismatch when valid=False

    row2 = [""] * 27
    row2[1] = "SKU-002"
    row2[12] = 2000
    row2[25] = 120
    row2[26] = 0.06

    rows = [header, row1, row2]
    if with_duplicate_rows:
        # 2 extra duplicate rows for SKU-001 (3 rows total for 1 code -> duplicateCount=2)
        rows.extend([list(row1), list(row1)])
    return build_xlsx_workbook([("SKU累计", rows)])


class DwsBridgeDriveTests(TestCase):
    def test_bridge_drive_list_download_hmac_bounds_and_traversal_safety(self) -> None:
        bridge = _load_bridge_module()
        bridge.SECRET = BRIDGE_TEST_SECRET
        finance_bytes = _make_monthly_finance_xlsx()
        expected_sha = hashlib.sha256(finance_bytes).hexdigest()

        def fake_subprocess_run(cmd, **kwargs):
            # cmd[0] is dws binary
            sub = cmd[1:]
            if sub[:2] == ["drive", "+list"]:
                payload = {
                    "ok": True,
                    "items": [
                        {
                            "nodeId": "node-fin-1",
                            "name": "2026年8月财报.xlsx",
                            "extension": "xlsx",
                            "type": "FILE",
                            "fileSize": len(finance_bytes),
                            "modifyTime": 1756684800000,
                        }
                    ],
                }
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if sub[:2] == ["drive", "+inspect"]:
                nid = sub[sub.index("--node") + 1]
                if nid == "node-too-big":
                    meta = {"file": {"nodeId": nid, "name": "huge.xlsx", "extension": "xlsx", "type": "FILE", "fileSize": 20 * 1024 * 1024}}
                else:
                    meta = {"file": {"nodeId": nid, "name": "2026年8月财报.xlsx", "extension": "xlsx", "type": "FILE", "fileSize": len(finance_bytes)}}
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(meta), stderr="")
            if sub[:2] == ["drive", "+download"]:
                out_name = sub[sub.index("--output") + 1]
                cwd = kwargs["cwd"]
                (Path(cwd) / out_name).write_bytes(finance_bytes)
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok":true}', stderr="")
            raise AssertionError(f"Unexpected dws command: {cmd}")

        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(bridge.subprocess, "run", side_effect=fake_subprocess_run):
                client = DriveBridgeClient(base_url=f"http://127.0.0.1:{port}", secret=BRIDGE_TEST_SECRET)
                items = client.list_folder(folder_id="folder-fin-root", limit=10)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0]["nodeId"], "node-fin-1")

                dl = client.download_file("node-fin-1")
                self.assertEqual(dl["sha256"], expected_sha)
                self.assertEqual(dl["bytes"], finance_bytes)

                # Oversized file rejected before download
                with self.assertRaises(FinanceApiError) as big_ctx:
                    client.download_file("node-too-big")
                self.assertEqual(big_ctx.exception.status, 422)

                # Path traversal & leading-dash flag injection rejected
                import urllib.error
                import urllib.request

                for bad_id in ("../etc/passwd", "dir/file", "dir\\file", "..", "--help", "-x"):
                    with self.assertRaises(FinanceApiError):
                        client.download_file(bad_id)

                # /v1/dws doc.read also rejects traversal and leading-dash nodeIds
                for bad_node in ("../secret", "--flag"):
                    bad_doc_payload = json.dumps({"command": "doc.read", "params": {"nodeId": bad_node}}).encode("utf-8")
                    ts_doc = str(int(time.time()))
                    sig_doc = hmac.new(
                        BRIDGE_TEST_SECRET.encode("utf-8"),
                        ts_doc.encode("utf-8") + b"\n" + bad_doc_payload,
                        hashlib.sha256,
                    ).hexdigest()
                    bad_doc_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/v1/dws",
                        data=bad_doc_payload,
                        method="POST",
                        headers={
                            "Content-Type": "application/json",
                            "X-Teruisi-Timestamp": ts_doc,
                            "X-Teruisi-Signature": sig_doc,
                        },
                    )
                    with self.assertRaises(urllib.error.HTTPError) as doc_err:
                        urllib.request.urlopen(bad_doc_req, timeout=5)
                    self.assertEqual(doc_err.exception.code, 422)

                # Non-integer Content-Length returns HTTP 400 cleanly instead of 500
                import socket

                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(
                        b"POST /drive/list HTTP/1.1\r\n"
                        b"Host: 127.0.0.1\r\n"
                        b"Content-Length: abc\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    chunks: list[bytes] = []
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    raw_http = b"".join(chunks).decode("utf-8", errors="replace")
                self.assertIn("400", raw_http.splitlines()[0])
                self.assertIn("invalid_content_length", raw_http)

                # Invalid HMAC rejected with 403
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/drive/list",
                    data=b'{"folder":"folder-fin-root"}',
                    method="POST",
                    headers={
                        "Content-Type": "application/json",
                        "X-Teruisi-Timestamp": str(int(time.time())),
                        "X-Teruisi-Signature": "0" * 64,
                    },
                )
                with self.assertRaises(urllib.error.HTTPError) as auth_err:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(auth_err.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()

    def test_bridge_drive_upload_and_profile_injection(self) -> None:
        import urllib.error
        import urllib.request

        bridge = _load_bridge_module()
        bridge.SECRET = BRIDGE_TEST_SECRET
        seen_cmds: list[list[str]] = []

        def fake_subprocess_run(cmd, **_kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "nodeId": "uploaded-1"}), stderr="")

        server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.BridgeHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                patch.dict("os.environ", {"TERUISI_DWS_PROFILE": "corp-main"}),
                patch.object(bridge.subprocess, "run", side_effect=fake_subprocess_run),
            ):
                def _post_upload(payload: dict):
                    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                    ts = str(int(time.time()))
                    sig = hmac.new(
                        BRIDGE_TEST_SECRET.encode("utf-8"),
                        ts.encode("utf-8") + b"\n" + body,
                        hashlib.sha256,
                    ).hexdigest()
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/drive/upload",
                        data=body,
                        method="POST",
                        headers={
                            "Content-Type": "application/json",
                            "X-Teruisi-Timestamp": ts,
                            "X-Teruisi-Signature": sig,
                        },
                    )
                    return urllib.request.urlopen(req, timeout=5)

                raw_png = b"\x89PNG\r\n\x1a\nhello"
                with _post_upload({
                    "fileName": "report.png",
                    "folderId": "fld-target-1",
                    "contentBase64": base64.b64encode(raw_png).decode("ascii"),
                }) as resp:
                    self.assertEqual(resp.status, 200)
                    parsed = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(parsed["ok"])
                self.assertEqual(parsed["folderId"], "fld-target-1")
                self.assertEqual(parsed["result"]["nodeId"], "uploaded-1")
                self.assertEqual(len(seen_cmds), 1)
                cmd = seen_cmds[0]
                self.assertEqual(cmd[1:3], ["drive", "upload"])
                self.assertIn("--folder", cmd)
                self.assertEqual(cmd[cmd.index("--folder") + 1], "fld-target-1")
                self.assertIn("--profile", cmd)
                self.assertEqual(cmd[cmd.index("--profile") + 1], "corp-main")

                # Invalid folderId rejected with 422
                with self.assertRaises(urllib.error.HTTPError) as bad_folder:
                    _post_upload({
                        "fileName": "report.png",
                        "folderId": "--evil",
                        "contentBase64": base64.b64encode(raw_png).decode("ascii"),
                    })
                self.assertEqual(bad_folder.exception.code, 422)
        finally:
            server.shutdown()
            server.server_close()


class FinanceDriveIngestAndReconcileTests(TestCase):
    def setUp(self) -> None:
        FinanceWriteAuthority.objects.filter(id=1).update(status="postgres")

    def _mock_bridge_for_files(self, files: dict[str, tuple[str, bytes]]) -> DriveBridgeClient:
        def opener(req, timeout):
            del timeout
            url = req.full_url
            body = json.loads(req.data.decode("utf-8"))
            if url.endswith("/drive/list"):
                return json.dumps({
                    "ok": True,
                    "command": "drive.list",
                    "items": [
                        {
                            "nodeId": nid,
                            "name": fname,
                            "extension": Path(fname).suffix.lstrip("."),
                            "type": "FILE",
                            "fileSize": len(raw),
                        }
                        for nid, (fname, raw) in files.items()
                    ],
                }).encode("utf-8")
            if url.endswith("/drive/download"):
                nid = body["nodeId"]
                fname, raw = files[nid]
                return json.dumps({
                    "ok": True,
                    "command": "drive.download",
                    "result": {
                        "nodeId": nid,
                        "name": fname,
                        "extension": Path(fname).suffix.lstrip("."),
                        "fileSize": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "contentBase64": base64.b64encode(raw).decode("ascii"),
                    },
                }).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        return DriveBridgeClient(
            base_url="http://127.0.0.1:5792",
            secret=BRIDGE_TEST_SECRET,
            opener=opener,
        )

    def test_dry_run_and_poll_emit_drafts_with_zero_writes(self) -> None:
        fin_xlsx = _make_monthly_finance_xlsx(month_sheet="26.8", valid=True)
        ship_xlsx = _make_shipping_rate_xlsx(valid=True)
        bad_xlsx = _make_monthly_finance_xlsx(month_sheet="26.9", valid=False)

        bridge = self._mock_bridge_for_files({
            "node-fin-ok": ("2026年8月财报.xlsx", fin_xlsx),
            "node-ship-ok": ("快递费率SKU累计.xlsx", ship_xlsx),
            "node-fin-bad": ("坏财报.xlsx", bad_xlsx),
        })

        poll_res = poll_drive_folder({"folderId": "folder-1"}, bridge=bridge)
        self.assertTrue(poll_res["ok"])
        self.assertEqual(poll_res["candidateCount"], 2)
        self.assertEqual(poll_res["rejectedCount"], 1)
        self.assertEqual(poll_res["skippedSeenCount"], 0)
        # ZERO database writes during poll/dry-run
        self.assertEqual(FinanceImportBatch.objects.count(), 0)
        self.assertEqual(FinanceMonth.objects.count(), 0)
        self.assertEqual(FinanceLine.objects.count(), 0)

        fin_draft = next(d for d in poll_res["drafts"] if d["workbookKind"] == "monthly_finance")
        self.assertEqual(fin_draft["actionKind"], "finance_workbook_import_draft")
        self.assertEqual(fin_draft["fileDigest"], hashlib.sha256(fin_xlsx).hexdigest())
        self.assertEqual(fin_draft["payload"]["dryRunSummary"]["months"], ["2026-08"])

        ship_draft = next(d for d in poll_res["drafts"] if d["workbookKind"] == "shipping_rate")
        self.assertEqual(ship_draft["actionKind"], "finance_workbook_import_draft")
        self.assertEqual(ship_draft["fileDigest"], hashlib.sha256(ship_xlsx).hexdigest())
        self.assertEqual(ship_draft["payload"]["dryRunSummary"]["rowCount"], 2)

        # Invalid shipping rate formula caught by dry-run
        bad_ship = dry_run_workbook_bytes(_make_shipping_rate_xlsx(valid=False), file_name="bad-ship.xlsx")
        self.assertFalse(bad_ship["valid"])
        self.assertEqual(bad_ship["errors"][0]["code"], "STALE_OR_INVALID_RATE")

    @patch.dict(
        "os.environ",
        {
            "TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET,
            "TERUISI_DWS_BRIDGE_URL": "http://127.0.0.1:5792",
            "TERUISI_DWS_BRIDGE_SECRET": BRIDGE_TEST_SECRET,
            "TERUISI_FINANCE_DRIVE_FOLDER_ID": "folder-fin-auto",
        },
    )
    def test_hmac_http_poll_and_confirm_commits_and_reconciles(self) -> None:
        fin_xlsx = _make_monthly_finance_xlsx(month_sheet="26.8", valid=True)
        fin_hash = hashlib.sha256(fin_xlsx).hexdigest()
        bridge = self._mock_bridge_for_files({"node-fin-8": ("2026年8月财报.xlsx", fin_xlsx)})

        with patch("finance.drive_ingest.DriveBridgeClient", return_value=bridge):
            poll_body = json.dumps({}, separators=(",", ":")).encode("utf-8")
            poll_resp = self.client.post(
                "/api/finance/drive-ingest/poll",
                data=poll_body,
                content_type="application/json",
                headers=signed_headers("/api/finance/drive-ingest/poll", method="POST", body=poll_body, request_id="poll-1"),
            )
            self.assertEqual(poll_resp.status_code, 200, poll_resp.content)
            draft_payload = poll_resp.json()["drafts"][0]["payload"]
            self.assertEqual(FinanceImportBatch.objects.count(), 0)

            # Confirm with mismatched digest must fail closed with 409
            bad_confirm = {
                "workbookKind": "monthly_finance",
                "rawFileHash": "f" * 64,
                "nodeId": "node-fin-8",
            }
            bad_body = json.dumps(bad_confirm, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            bad_resp = self.client.post(
                "/api/finance/drive-ingest/confirm",
                data=bad_body,
                content_type="application/json",
                headers=signed_headers("/api/finance/drive-ingest/confirm", method="POST", body=bad_body, request_id="confirm-bad-1"),
            )
            self.assertEqual(bad_resp.status_code, 409, bad_resp.content)

            # Confirm valid draft with ERP & self-op reconciliation inputs
            confirm_payload = {
                "workbookKind": "monthly_finance",
                "rawFileHash": fin_hash,
                "nodeId": "node-fin-8",
                "normalizedPayload": draft_payload["normalizedPayload"],
                "erpShopRows": [
                    {
                        "month": "2026-08",
                        "platform": "京东",
                        "shopName": "自营旗舰店",
                        "shippedAmountCents": 12_400_000,
                        "exchangeAmountCents": 400_000,
                        "singleReturnCents": 1_000_000,
                    }
                ],
                "selfopReconRows": [
                    {
                        "docCode": "DOC-REB-CROSS",
                        "shopName": "自营旗舰店",
                        "rootType": "返利",
                        "subType": "月度返利",
                        "bizDate": "2026-07-29",
                        "deductionMonth": "2026-08",
                        "amountCents": -50_000,
                        "settlementState": "已结算",
                        "verifyStatus": "已核销",
                    },
                    {
                        "docCode": "DOC-TC-EXCL",
                        "shopName": "自营旗舰店",
                        "rootType": "TC运费",
                        "subType": "TC增值-中小件",
                        "bizDate": "2026-08-05",
                        "deductionMonth": "2026-08",
                        "amountCents": -12_000,
                        "settlementState": "已结算",
                        "verifyStatus": "已核销",
                    },
                ],
                "logisticsBillRows": [
                    {
                        "billType": "运输转运费-中小件",
                        "shopName": "自营旗舰店",
                        "bizDate": "2026-08-05",
                        "deductionMonth": "2026-08",
                        "feeId": "FEE-1",
                        "settleAmountCents": -8_000,
                    }
                ],
            }
            confirm_body = json.dumps(confirm_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            confirm_resp = self.client.post(
                "/api/finance/drive-ingest/confirm",
                data=confirm_body,
                content_type="application/json",
                headers=signed_headers("/api/finance/drive-ingest/confirm", method="POST", body=confirm_body, request_id="confirm-ok-1"),
            )
            self.assertEqual(confirm_resp.status_code, 201, confirm_resp.content)
            data = confirm_resp.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["status"], "imported")
            self.assertEqual(FinanceImportBatch.objects.count(), 1)
            self.assertEqual(FinanceMonth.objects.get(month="2026-08").status, "completed")

            # Verify both reconciliation XLSX workbooks returned and readable
            diff_doc = data["reconciliations"]["financeVsErpDiff"]
            selfop_doc = data["reconciliations"]["selfopRebateReconciliation"]
            diff_sheets = _read_xlsx_sheets(base64.b64decode(diff_doc["contentBase64"]))
            selfop_sheets = _read_xlsx_sheets(base64.b64decode(selfop_doc["contentBase64"]))
            self.assertEqual([s["name"] for s in diff_sheets], ["逐店差异明细", "月度汇总与口径"])
            self.assertEqual(len(selfop_sheets), 4)

            # Replay with same request_id returns cached replay without re-importing
            replay_resp = self.client.post(
                "/api/finance/drive-ingest/confirm",
                data=confirm_body,
                content_type="application/json",
                headers=signed_headers("/api/finance/drive-ingest/confirm", method="POST", body=confirm_body, request_id="confirm-ok-1"),
            )
            self.assertEqual(replay_resp.status_code, 201)
            self.assertEqual(replay_resp["X-Teruisi-Write-Replay"], "1")

            # Subsequent poll skips already-imported rawFileHash
            poll_again = poll_drive_folder({"folderId": "folder-fin-auto"}, bridge=bridge)
            self.assertEqual(poll_again["skippedSeenCount"], 1)
            self.assertEqual(poll_again["candidateCount"], 0)

    def test_finance_vs_erp_diff_and_cross_month_selfop_rebate_rules(self) -> None:
        # 1. H04 formula tests: shipped(incl. exchange) - signed_rebate - single_return
        erp_net, diff = compute_erp_vs_finance_reconcile(
            shipped_cents=100_00,
            kingdee_rebate_cents=4_00,
            single_return_cents=3_00,
            reported_net_cents=93_00,
        )
        self.assertEqual((erp_net, diff), (93_00, 0))

        # Negative kingdee rebate increases net
        erp_net_neg, diff_neg = compute_erp_vs_finance_reconcile(
            shipped_cents=100_00,
            kingdee_rebate_cents=-5_00,
            single_return_cents=3_00,
            reported_net_cents=102_00,
        )
        self.assertEqual((erp_net_neg, diff_neg), (102_00, 0))

        with self.assertRaises(FinanceApiError):
            compute_erp_vs_finance_reconcile(
                shipped_cents=100_00,
                kingdee_rebate_cents=0,
                single_return_cents=-1,
                reported_net_cents=100_00,
            )

        # 2. Selfop cross-month & TC freight exclusion tests (including numeric code 44)
        self.assertTrue(is_tc_freight_doc({"rootType": "TC运费", "subType": "TC增值-中小件"}))
        self.assertTrue(is_tc_freight_doc({"rootType": "费用单", "subType": "运输转运费-大件"}))
        self.assertTrue(is_tc_freight_doc({"rootType": "扣款", "code": "44"}))
        self.assertTrue(is_tc_freight_doc({"rootType": "扣款", "feeCode": 44}))
        self.assertTrue(is_tc_freight_doc({"rootType": "扣款", "subType": "44"}))
        self.assertFalse(is_tc_freight_doc({"rootType": "返利", "subType": "月度返利"}))

        recon_rows = [
            # July doc deducted in August -> MUST belong to deduction_month=2026-08 and flagged cross-month
            {
                "docCode": "D-JULY-IN-AUG",
                "shopName": "自营A店",
                "rootType": "返利",
                "subType": "销售返点",
                "bizDate": "2026-07-28",
                "deductionMonth": "2026-08",
                "amountCents": -30_000,
                "settlementState": "已结算",
                "verifyStatus": "已核销",
            },
            # August doc deducted in August -> same month
            {
                "docCode": "D-AUG-IN-AUG",
                "shopName": "自营A店",
                "rootType": "购销折扣补偿",
                "subType": "折扣返点",
                "bizDate": "2026-08-12",
                "payableAt": "2026-08-25",
                "amountCents": 10_000,
                "settlementState": "已结算",
                "verifyStatus": "未核销",
            },
            # TC freight in August -> MUST be excluded from rebate_eligible_cents
            {
                "docCode": "D-TC-1",
                "shopName": "自营A店",
                "rootType": "TC运费",
                "subType": "TC增值-中小件",
                "bizDate": "2026-08-15",
                "deductionMonth": "2026-08",
                "amountCents": -99_000,
                "settlementState": "已结算",
                "verifyStatus": "已核销",
            },
            # Numeric code 44 TC freight under rootType="扣款" -> MUST ALSO be excluded from rebate_eligible_cents
            {
                "docCode": "D-TC-CODE44",
                "shopName": "自营A店",
                "rootType": "扣款",
                "code": "44",
                "bizDate": "2026-08-16",
                "deductionMonth": "2026-08",
                "amountCents": -15_000,
                "settlementState": "已结算",
                "verifyStatus": "已核销",
            },
        ]
        # Include duplicate feeId in logistics bills to verify deduplication & 7-type summary
        bill_rows = [
            {
                "billType": btype,
                "shopName": "自营A店",
                "bizDate": "2026-08-10",
                "deductionMonth": "2026-08",
                "feeId": f"FEE-{idx}",
                "originalAmountCents": -1_000 * idx,
                "discountAmountCents": 100 * idx,
                "adjustAmountCents": 0,
                "settleAmountCents": -900 * idx,
            }
            for idx, btype in enumerate(SEVEN_LOGISTICS_BILL_TYPES, 1)
        ] + [
            {
                "billType": SEVEN_LOGISTICS_BILL_TYPES[0],
                "shopName": "自营A店",
                "bizDate": "2026-08-10",
                "deductionMonth": "2026-08",
                "feeId": "FEE-1",  # duplicate!
                "originalAmountCents": -1_000,
                "discountAmountCents": 100,
                "adjustAmountCents": 0,
                "settleAmountCents": -900,
            }
        ]

        wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=recon_rows,
            logistics_bill_rows=bill_rows,
        )
        self.assertEqual(wb["deductionMonths"], ["2026-08"])
        self.assertEqual(len(wb["summary"]), 1)
        s = wb["summary"][0]
        self.assertEqual(s["deductionMonth"], "2026-08")
        self.assertEqual(s["totalDocCents"], -30_000 + 10_000 - 99_000 - 15_000)
        self.assertEqual(s["tcFreightCents"], -99_000 - 15_000)
        # TC freight (including numeric code 44) excluded from rebateEligibleCents!
        self.assertEqual(s["rebateEligibleCents"], -30_000 + 10_000)
        self.assertEqual(s["crossMonthRebateCents"], -30_000)
        self.assertEqual(s["sameMonthRebateCents"], 10_000)
        self.assertEqual(s["unverifiedCount"], 1)
        # 7 logistics types sum: -900 * (1+2+3+4+5+6+7) = -900 * 28 = -25,200 (dup excluded)
        self.assertEqual(s["logisticsSettleCents"], -25_200)
        self.assertEqual(len(wb["logisticsByType"]), 7)

        # Verify generated XLSX sheet contents directly
        parsed_sheets = _read_xlsx_sheets(wb["xlsxBytes"])
        detail_sheet = next(sh for sh in parsed_sheets if sh["name"] == "自营对账明细_单据日vs扣款月")
        july_row = next(r for r in detail_sheet["rows"][1:] if r[0] == "D-JULY-IN-AUG")
        self.assertEqual(july_row[6], "2026-07-28")  # source_doc_date
        self.assertEqual(july_row[7], "2026-07")     # source_doc_month
        self.assertEqual(july_row[8], "2026-08")     # deduction_month
        self.assertEqual(july_row[9], "是(跨月)")

        tc_row = next(r for r in detail_sheet["rows"][1:] if r[0] == "D-TC-1")
        self.assertEqual(tc_row[10], "是(已剔除)")
        self.assertEqual(tc_row[11], "否")

        tc44_row = next(r for r in detail_sheet["rows"][1:] if r[0] == "D-TC-CODE44")
        self.assertEqual(tc44_row[10], "是(已剔除)")
        self.assertEqual(tc44_row[11], "否")

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_shipping_rate_confirm_end_to_end_real_products_importer_and_split_role_http_fetch(self) -> None:
        from decimal import Decimal
        import uuid
        from django.utils import timezone
        from products.models import (
            ProductImportScopeHead,
            ProductShippingRate,
            ProductShippingRateImportBatch,
            ProductWriteAuthority,
        )
        from products.import_service import SCOPE_KEY
        from finance import reconcile_service

        ProductWriteAuthority.objects.update_or_create(
            id=1,
            defaults={
                "status": "postgres",
                "authority_epoch": uuid.UUID("22222222-2222-4222-8222-222222222222"),
                "cutover_id": "products-test-cutover",
                "migration_verify_run_id": "products-test-verify",
                "activated_at": timezone.now(),
            },
        )
        ProductImportScopeHead.objects.update_or_create(
            scope_key=SCOPE_KEY,
            defaults={"state_token": "0" * 64, "status": "ready", "generation": 0},
        )

        # End-to-end with duplicate rows: 4 source rows, 2 unique SKUs -> duplicateCount == 2
        ship_xlsx = _make_shipping_rate_xlsx(valid=True, with_duplicate_rows=True)
        dry_ship = dry_run_workbook_bytes(ship_xlsx, file_name="快递费率SKU累计.xlsx")
        self.assertTrue(dry_ship["valid"], dry_ship)
        norm = dry_ship["normalizedPayload"]
        self.assertEqual(
            set(norm.keys()),
            {
                "version", "kind", "fileName", "fileSizeBytes", "rawFileHash",
                "sheetName", "sourceRowCount", "duplicateCount", "rows", "warnings", "totals",
            },
        )
        self.assertEqual(norm["kind"], "import")
        self.assertEqual(norm["sourceRowCount"], 4)
        self.assertEqual(norm["duplicateCount"], 2)

        # Real products.import_service.import_product_payload (no mock!)
        ship_res = confirm_drive_import(
            {
                "workbookKind": "shipping_rate",
                "rawFileHash": dry_ship["rawFileHash"],
                "normalizedPayload": norm,
            },
            actor_email="admin@example.test",
        )
        self.assertTrue(ship_res["ok"])
        self.assertEqual(ship_res["status"], "imported")
        self.assertEqual(ProductShippingRateImportBatch.objects.count(), 1)
        batch = ProductShippingRateImportBatch.objects.get()
        self.assertEqual(batch.duplicate_count, 2)
        self.assertEqual(ProductShippingRate.objects.count(), 2)
        self.assertEqual(
            ProductShippingRate.objects.get(product_code="SKU-001").shipping_rate,
            Decimal("0.050000000000"),
        )

        # Split-role finance_writer HMAC HTTP fetch for sales & inventory readers
        calls: list[tuple[str, str, str]] = []

        def fake_http(base_url, path, *, method="POST", query="", payload=None, timeout=10.0):
            calls.append((base_url, path, query))
            if path == "/api/sales/consumers/query":
                assert payload is not None and payload.get("operation") == "finance_shop_monthly"
                return {
                    "data": {
                        "rows": [
                            {
                                "month": "2026-08",
                                "platform": "京东",
                                "shopName": "自营旗舰店",
                                "channel": "京东自营",
                                "shippedAmountCents": 500_000,
                                "exchangeAmountCents": 0,
                                "singleReturnCents": 0,
                                "netSalesCents": 500_000,
                            }
                        ],
                        "truncated": False,
                    }
                }
            if "operation=reconciliation" in query:
                return {"data": {"items": [{"docCode": "HTTP-R1", "bizDate": "2026-08-01", "deductionMonth": "2026-08", "rootType": "返利", "amountCents": -1000}], "total": 1}}
            return {"data": {"items": [], "total": 0}}

        with self.settings(DJANGO_PROCESS_ROLE="finance_writer"), patch.object(
            reconcile_service, "_internal_hmac_get_or_post", side_effect=fake_http
        ):
            sales_rows = reconcile_service._try_load_sales_shop_rows(["2026-08"])
            recon_rows, _ = reconcile_service._try_load_selfop_facts()
        self.assertEqual(len(sales_rows or []), 1)
        self.assertEqual(sales_rows[0]["shippedAmountCents"], 500_000)  # type: ignore[index]
        self.assertEqual(len(recon_rows), 1)
        self.assertEqual(recon_rows[0]["docCode"], "HTTP-R1")
        self.assertTrue(any(p == "/api/sales/consumers/query" for _, p, _ in calls))
        self.assertTrue(any(p == "/api/inventory/jd-self-operated" for _, p, _ in calls))

        # Truncated finance_shop_monthly payload fails closed with 503
        with self.settings(DJANGO_PROCESS_ROLE="finance_writer"), patch.object(
            reconcile_service,
            "_internal_hmac_get_or_post",
            return_value={"data": {"rows": [], "truncated": True}},
        ):
            with self.assertRaises(FinanceApiError) as trunc_err:
                reconcile_service._try_load_sales_shop_rows(["2026-08"])
            self.assertEqual(trunc_err.exception.status, 503)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_shipping_rate_confirm_access_control_and_sales_order_line_diff(self) -> None:
        from finance.import_service import import_finance_payload
        from sales.models import SalesOrderLine
        from sales.tests.factories import make_line

        # Role & scope enforcement on drive-ingest endpoints
        body = json.dumps({}, separators=(",", ":")).encode("utf-8")
        viewer_resp = self.client.post(
            "/api/finance/drive-ingest/poll",
            data=body,
            content_type="application/json",
            headers=signed_headers("/api/finance/drive-ingest/poll", method="POST", body=body, role="viewer", request_id="poll-viewer"),
        )
        self.assertEqual(viewer_resp.status_code, 403)

        scoped_resp = self.client.post(
            "/api/finance/drive-ingest/confirm",
            data=body,
            content_type="application/json",
            headers=signed_headers(
                "/api/finance/drive-ingest/confirm",
                method="POST",
                body=body,
                role="admin",
                scope={"warehouses": [], "channels": [], "platforms": ["京东"]},
                request_id="confirm-scoped",
            ),
        )
        self.assertEqual(scoped_resp.status_code, 403)

        # Shipping rate confirm invokes products_importer cleanly
        ship_xlsx = _make_shipping_rate_xlsx(valid=True)
        dry_ship = dry_run_workbook_bytes(ship_xlsx, file_name="快递费率SKU累计.xlsx")
        self.assertTrue(dry_ship["valid"])
        captured: list[dict] = []
        ship_res = confirm_drive_import(
            {
                "workbookKind": "shipping_rate",
                "rawFileHash": dry_ship["rawFileHash"],
                "normalizedPayload": dry_ship["normalizedPayload"],
            },
            actor_email="admin@example.test",
            products_importer=lambda p: (captured.append(p), {"ok": True, "status": "imported", "rowCount": len(p["rows"])})[1],
        )
        self.assertTrue(ship_res["ok"])
        self.assertEqual(ship_res["workbookKind"], "shipping_rate")
        self.assertEqual(ship_res["status"], "imported")
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["version"], "product-shipping-rates-normalized-v1")

        # SalesOrderLine -> Finance-vs-ERP diff workbook integration
        fin_xlsx = _make_monthly_finance_xlsx(month_sheet="26.8", valid=True)
        dry_fin = dry_run_workbook_bytes(fin_xlsx, file_name="2026年8月财报.xlsx")
        import_finance_payload(dry_fin["normalizedPayload"], "admin@example.test")

        # 自营旗舰店: finance net_sales = 110,000 yuan = 11,000,000 cents; kingdee_rebate = 4,000 yuan = 400,000 cents
        # SalesOrderLine shipped (incl exchange) = 124,000 yuan, of which exchange = 4,000 yuan; single return = 10,000 yuan
        # erp_net = 12,400,000 - 400,000 - 1,000,000 = 11,000,000 -> diff = 0!
        make_line(1, "sl-1", platform="京东", shop_name="自营旗舰店", ship_time="2026-08-05 10:00:00", business_type="正常销售", allocated_amount_cents=12_000_000).save(force_insert=True)
        make_line(2, "sl-2", platform="京东", shop_name="自营旗舰店", ship_time="2026-08-06 10:00:00", business_type="换货发货", allocated_amount_cents=400_000).save(force_insert=True)
        make_line(3, "sl-3", platform="京东", shop_name="自营旗舰店", ship_time="2026-08-07 10:00:00", business_type="退货入库", allocated_amount_cents=-1_000_000).save(force_insert=True)

        diff_wb = generate_finance_vs_erp_diff_workbook(["2026-08"])
        flagship = next(r for r in diff_wb["rows"] if r["shopName"] == "自营旗舰店")
        self.assertEqual(flagship["shippedAmountCents"], 12_400_000)
        self.assertEqual(flagship["exchangeAmountCents"], 400_000)
        self.assertEqual(flagship["kingdeeRebateCents"], 400_000)
        self.assertEqual(flagship["singleReturnCents"], 1_000_000)
        self.assertEqual(flagship["erpComputedNetCents"], 11_000_000)
        self.assertEqual(flagship["diffCents"], 0)
        self.assertEqual(flagship["status"], "匹配")
        self.assertEqual(SalesOrderLine.objects.count(), 3)

    def test_legacy_xls_rejection_and_store_alias_normalization(self) -> None:
        from finance.import_service import import_finance_payload

        # 1. Legacy .xls dry-run gives explicit xlsx conversion hint
        ole2_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
        with patch.dict("sys.modules", {"xlrd": None}):
            dry_xls = dry_run_workbook_bytes(ole2_bytes, file_name="2026年8月财报.xls")
        self.assertFalse(dry_xls["valid"])
        self.assertEqual(dry_xls["errors"][0]["code"], "LEGACY_XLS_FORMAT_UNSUPPORTED")
        self.assertIn("另存为 .xlsx", dry_xls["errors"][0]["message"])

        # 2. poll_drive_folder skips duplicate .xls when matching .xlsx exists, rejects standalone .xls
        fin_xlsx = _make_monthly_finance_xlsx(month_sheet="26.8", valid=True)
        client = self._mock_bridge_for_files(
            {
                "n-xlsx": ("2026年8月财报.xlsx", fin_xlsx),
                "n-xls-dup": ("2026年8月财报.xls", ole2_bytes),
                "n-xls-only": ("旧版补充表.xls", ole2_bytes),
            }
        )
        poll_res = poll_drive_folder({"folderId": "folder-fin"}, bridge=client)
        self.assertEqual(poll_res["skippedDuplicateXlsCount"], 1)
        self.assertEqual(poll_res["candidateCount"], 1)
        self.assertEqual(poll_res["rejectedCount"], 1)
        self.assertEqual(poll_res["rejectedFiles"][0]["errors"][0]["code"], "LEGACY_XLS_FORMAT_UNSUPPORTED")

        # 3. Short finance store names normalize to Jackyun standard full names
        dry_fin = dry_run_workbook_bytes(fin_xlsx, file_name="2026年8月财报.xlsx")
        import_finance_payload(dry_fin["normalizedPayload"], "admin@example.test")
        alias_wb = generate_finance_vs_erp_diff_workbook(
            ["2026-08"],
            erp_shop_rows=[
                {
                    "month": "2026-08",
                    "platform": "京东",
                    "shopName": "京东-志高商用厨电旗舰店",
                    "shippedAmountCents": 10_200_000,
                    "exchangeAmountCents": 0,
                    "singleReturnCents": 400_000,
                }
            ],
        )
        pop_row = next(r for r in alias_wb["rows"] if r["shopName"] == "商用厨电店")
        self.assertEqual(pop_row["erpShopName"], "京东-志高商用厨电旗舰店")
        # 10,200,000 - 300,000 (kingdee rebate) - 400,000 (return) == 9,500,000 (reported net) -> diff 0
        self.assertEqual(pop_row["diffCents"], 0)
        self.assertEqual(pop_row["status"], "匹配")

    def test_to_cents_yuan_conversion_nan_inf_rejection_and_sheet_xml_escaping(self) -> None:
        from decimal import Decimal
        import xml.etree.ElementTree as ET
        import zipfile
        from finance.reconcile_service import _to_cents

        # Direct unit checks for int/float/Decimal/str/bool/NaN/Inf
        self.assertEqual(_to_cents(1000, field_name="shippedYuan"), 100_000)
        self.assertEqual(_to_cents(123.45, field_name="shippedYuan"), 12_345)
        self.assertEqual(_to_cents(0.005, field_name="shippedYuan"), 1)
        self.assertEqual(_to_cents(-12.345, field_name="shippedYuan"), -1235)
        self.assertEqual(_to_cents(Decimal("99.995"), field_name="shippedYuan"), 10_000)
        self.assertEqual(_to_cents("1,234.56", field_name="shippedYuan"), 123_456)

        for bad_val in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, False):
            with self.subTest(bad_val=bad_val):
                with self.assertRaises(FinanceApiError):
                    _to_cents(bad_val, field_name="shippedYuan")

        # Integration through generate_finance_vs_erp_diff_workbook with yuan fields (int & float)
        diff_wb = generate_finance_vs_erp_diff_workbook(
            ["2026-08"],
            erp_shop_rows=[
                {
                    "month": "2026-08",
                    "platform": "京东",
                    "shopName": "整数元测试店",
                    "shippedYuan": 1000,
                    "exchangeYuan": 50,
                    "singleReturnYuan": 25,
                },
                {
                    "month": "2026-08",
                    "platform": "京东",
                    "shopName": "浮点元测试店",
                    "shippedYuan": 123.45,
                    "exchangeYuan": 10.05,
                    "singleReturnYuan": 3.45,
                },
            ],
        )
        rows_by_shop = {r["shopName"]: r for r in diff_wb["rows"]}
        self.assertEqual(rows_by_shop["整数元测试店"]["shippedAmountCents"], 100_000)
        self.assertEqual(rows_by_shop["整数元测试店"]["exchangeAmountCents"], 5_000)
        self.assertEqual(rows_by_shop["整数元测试店"]["singleReturnCents"], 2_500)
        self.assertEqual(rows_by_shop["整数元测试店"]["erpComputedNetCents"], 97_500)

        self.assertEqual(rows_by_shop["浮点元测试店"]["shippedAmountCents"], 12_345)
        self.assertEqual(rows_by_shop["浮点元测试店"]["exchangeAmountCents"], 1_005)
        self.assertEqual(rows_by_shop["浮点元测试店"]["singleReturnCents"], 345)
        self.assertEqual(rows_by_shop["浮点元测试店"]["erpComputedNetCents"], 12_000)

        # NaN/Inf in erp_shop_rows must be rejected
        for bad_float in (float("nan"), float("inf")):
            with self.assertRaises(FinanceApiError):
                generate_finance_vs_erp_diff_workbook(
                    ["2026-08"],
                    erp_shop_rows=[
                        {
                            "month": "2026-08",
                            "platform": "京东",
                            "shopName": "异常浮点店",
                            "shippedYuan": bad_float,
                        }
                    ],
                )

        # Sheet name containing double quotes must sanitize cleanly and produce valid XML
        xlsx_bytes = build_xlsx_workbook([('测试"引号"&<表>', [["列1", "列2"], ["值1", 123]])])
        with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
            wb_xml = zf.read("xl/workbook.xml")
            ET.fromstring(wb_xml)
        parsed = _read_xlsx_sheets(xlsx_bytes)
        self.assertEqual(len(parsed), 1)
        self.assertNotIn('"', parsed[0]["name"])
        self.assertEqual(parsed[0]["rows"][1], ["值1", 123])

    def test_selfop_reconcile_maps_english_bill_type_codes_to_seven_chinese_rows(self) -> None:
        from finance.reconcile_service import BILL_TYPE_CODE_TO_LABEL

        english_codes = [
            "transport_transfer_small",
            "transport_transfer_large",
            "tc_value_added_small",
            "transport_delivery_large",
            "transport_spare",
            "storage_spare",
            "pickup_delivery",
        ]
        # Half with billTypeLabel (real DB shape), half with English billType code only
        bill_rows = []
        for idx, code in enumerate(english_codes, 1):
            row = {
                "billType": code,
                "shopName": "京东自营",
                "bizDate": "2026-08-12",
                "deductionMonth": "2026-08",
                "feeId": f"ENG-FEE-{idx}",
                "originalAmountCents": -1_000 * idx,
                "discountAmountCents": 100 * idx,
                "adjustAmountCents": 0,
                "settleAmountCents": -900 * idx,
            }
            if idx % 2 == 1:
                row["billTypeLabel"] = BILL_TYPE_CODE_TO_LABEL[code]
            bill_rows.append(row)

        wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=[],
            logistics_bill_rows=bill_rows,
        )
        # Exactly the 7 standard Chinese rows — no zeroed-out labels and no stray English code rows
        self.assertEqual([r["billType"] for r in wb["logisticsByType"]], list(SEVEN_LOGISTICS_BILL_TYPES))
        for idx, rec in enumerate(wb["logisticsByType"], 1):
            self.assertEqual(rec["count"], 1, rec)
            self.assertEqual(rec["originalCents"], -1_000 * idx)
            self.assertEqual(rec["discountCents"], 100 * idx)
            self.assertEqual(rec["settleCents"], -900 * idx)
        self.assertEqual(wb["summary"][0]["logisticsSettleCents"], -900 * 28)
