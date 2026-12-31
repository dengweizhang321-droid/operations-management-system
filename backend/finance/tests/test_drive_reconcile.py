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
        parsed_sheets = _read_xlsx_sheets(diff_wb["xlsxBytes"])
        detail_sheet = next(s for s in parsed_sheets if s["name"] == "逐店差异明细")
        summary_sheet = next(s for s in parsed_sheets if s["name"] == "月度汇总与口径")
        self.assertIn("ERP口径折算净额(元,不含配件及赠品配件)", detail_sheet["rows"][0])
        self.assertIn("ERP折算净额合计(元,不含配件及赠品配件)", summary_sheet["rows"][0])
        self.assertIn("不含配件及赠品配件（剔除刷刷仓）", summary_sheet["rows"][1][-1])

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

    @patch.dict(
        "os.environ",
        {
            "TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET,
            "TERUISI_DJANGO_PRODUCTS_READER_BASE_URL": "http://127.0.0.1:8041",
        },
    )
    def test_s2_3_poll_shipping_rate_hashes_via_products_reader_hmac_and_fail_closed(self) -> None:
        import urllib.error
        from django.test import RequestFactory
        from products.models import ProductShippingRateImportBatch
        from products.views import consumer_query as real_products_consumer_query

        ship_seen_xlsx = _make_shipping_rate_xlsx(valid=True, with_duplicate_rows=False)
        ship_new_xlsx = _make_shipping_rate_xlsx(valid=True, with_duplicate_rows=True)
        seen_hash = hashlib.sha256(ship_seen_xlsx).hexdigest()
        new_hash = hashlib.sha256(ship_new_xlsx).hexdigest()
        self.assertNotEqual(seen_hash, new_hash)

        # Seed completed batch (seen_hash) + failed batch (new_hash, must NOT be skipped)
        ProductShippingRateImportBatch.objects.create(
            id="ship-batch-completed-1",
            source="sku_cumulative",
            file_name="已入库快递费率.xlsx",
            file_size_bytes=len(ship_seen_xlsx),
            file_hash=hashlib.sha256(b"fh-1").hexdigest(),
            raw_file_hash=seen_hash,
            content_hash=hashlib.sha256(b"ch-1").hexdigest(),
            scope_key="global",
            published_state_token="0" * 64,
            sheet_name="SKU累计",
            actor_email="admin@example.test",
            status="completed",
            source_row_count=2,
            row_count=2,
            created_at="2026-08-01T00:00:00Z",
            completed_at="2026-08-01T00:01:00Z",
        )
        ProductShippingRateImportBatch.objects.create(
            id="ship-batch-failed-1",
            source="sku_cumulative",
            file_name="失败快递费率.xlsx",
            file_size_bytes=len(ship_new_xlsx),
            file_hash=hashlib.sha256(b"fh-2").hexdigest(),
            raw_file_hash=new_hash,
            content_hash=hashlib.sha256(b"ch-2").hexdigest(),
            scope_key="global",
            published_state_token="0" * 64,
            sheet_name="SKU累计",
            actor_email="admin@example.test",
            status="failed",
            source_row_count=4,
            row_count=0,
            created_at="2026-08-02T00:00:00Z",
        )

        class _FakeHttpResp:
            def __init__(self, body_bytes: bytes, status: int = 200) -> None:
                self._body = body_bytes
                self.status = status

            def read(self, _limit: int = -1) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        rf = RequestFactory()
        real_filter = ProductShippingRateImportBatch.objects.filter
        observed_req_ids: list[str] = []

        def _forbid_finance_orm(*_args, **_kwargs):
            raise AssertionError("禁止在 finance 角色下直接查询 ProductShippingRateImportBatch ORM")

        def _route_to_real_products_reader(req, timeout=10.0):
            del timeout
            self.assertEqual(req.full_url, "http://127.0.0.1:8041/api/products/consumers/query")
            req_id = req.get_header("X-teruisi-request-id") or ""
            self.assertTrue(req_id.startswith("fin-drive-shiphash-"))
            observed_req_ids.append(req_id)
            meta = {
                "HTTP_" + k.upper().replace("-", "_"): v
                for k, v in req.header_items()
                if k.lower() != "content-type"
            }
            django_req = rf.post(
                "/api/products/consumers/query",
                data=req.data,
                content_type=req.get_header("Content-type") or "application/json",
                **meta,
            )
            # Only the products.reader service process is allowed to query ProductShippingRateImportBatch ORM
            with patch.object(ProductShippingRateImportBatch.objects, "filter", real_filter):
                resp = real_products_consumer_query(django_req)
            return _FakeHttpResp(resp.content, status=resp.status_code)

        # 1) Verify both finance_writer and finance_reader force HTTP HMAC and never touch products ORM
        for role in ("finance_writer", "finance_reader"):
            with (
                self.settings(DJANGO_PROCESS_ROLE=role),
                patch.object(ProductShippingRateImportBatch.objects, "filter", side_effect=_forbid_finance_orm),
                patch("finance.drive_ingest.urllib.request.urlopen", side_effect=_route_to_real_products_reader),
            ):
                # Already-imported shipping-rate file is skipped cleanly
                bridge_seen = self._mock_bridge_for_files({"node-ship-seen": ("已入库快递费率.xlsx", ship_seen_xlsx)})
                res_seen = poll_drive_folder({"folderId": "folder-ship"}, bridge=bridge_seen)
                self.assertEqual(res_seen["skippedSeenCount"], 1)
                self.assertEqual(res_seen["candidateCount"], 0)

                # Unseen / previously-failed shipping-rate file produces a valid precheck draft
                bridge_new = self._mock_bridge_for_files({"node-ship-new": ("新快递费率.xlsx", ship_new_xlsx)})
                res_new = poll_drive_folder({"folderId": "folder-ship"}, bridge=bridge_new)
                self.assertEqual(res_new["skippedSeenCount"], 0)
                self.assertEqual(res_new["candidateCount"], 1)
                self.assertEqual(res_new["drafts"][0]["workbookKind"], "shipping_rate")
                self.assertEqual(res_new["drafts"][0]["fileDigest"], new_hash)

        # Every HTTP request carried a distinct X-Teruisi-Request-Id
        self.assertEqual(len(observed_req_ids), 4)
        self.assertEqual(len(set(observed_req_ids)), 4)

        # 2) Multi-page pagination check via products.reader HTTP contract
        paginated_req_ids: list[str] = []
        paginated_offsets: list[int] = []

        def _two_page_products_reader(req, timeout=10.0):
            del timeout
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["operation"], "completed_shipping_rate_hashes")
            paginated_req_ids.append(req.get_header("X-teruisi-request-id") or "")
            offset = int(body["offset"])
            paginated_offsets.append(offset)
            if offset == 0:
                payload = {
                    "operation": "completed_shipping_rate_hashes",
                    "data": {"hashes": [hashlib.sha256(b"other-batch").hexdigest()], "total": 2, "returned": 1, "truncated": True},
                }
            else:
                payload = {
                    "operation": "completed_shipping_rate_hashes",
                    "data": {"hashes": [seen_hash], "total": 2, "returned": 1, "truncated": False},
                }
            return _FakeHttpResp(json.dumps(payload).encode("utf-8"), status=200)

        with (
            self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
            patch.object(ProductShippingRateImportBatch.objects, "filter", side_effect=_forbid_finance_orm),
            patch("finance.drive_ingest.urllib.request.urlopen", side_effect=_two_page_products_reader),
        ):
            bridge_seen = self._mock_bridge_for_files({"node-ship-seen": ("已入库快递费率.xlsx", ship_seen_xlsx)})
            res_paged = poll_drive_folder({"folderId": "folder-ship"}, bridge=bridge_seen)
            self.assertEqual(res_paged["skippedSeenCount"], 1)
            self.assertEqual(res_paged["candidateCount"], 0)
        self.assertEqual(paginated_offsets, [0, 1])
        self.assertEqual(len(set(paginated_req_ids)), 2)

        # 3) Fail-Closed checks: connection error, HTTP 500, malformed JSON, stuck pagination, max_pages truncation
        bridge_any = self._mock_bridge_for_files({"node-ship-seen": ("已入库快递费率.xlsx", ship_seen_xlsx)})
        fail_openers = [
            ("connection_refused", lambda _req, timeout=10.0: (_ for _ in ()).throw(urllib.error.URLError("connection refused"))),
            (
                "http_500",
                lambda req, timeout=10.0: (_ for _ in ()).throw(
                    urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, io.BytesIO(b"boom"))
                ),
            ),
            ("missing_hashes", lambda _req, timeout=10.0: _FakeHttpResp(json.dumps({"data": {"total": 0}}).encode("utf-8"))),
            ("missing_truncated", lambda _req, timeout=10.0: _FakeHttpResp(json.dumps({"data": {"hashes": [], "total": 0, "returned": 0}}).encode("utf-8"))),
            ("non_bool_truncated", lambda _req, timeout=10.0: _FakeHttpResp(json.dumps({"data": {"hashes": [], "total": 0, "returned": 0, "truncated": "false"}}).encode("utf-8"))),
            (
                "truncated_zero_returned",
                lambda _req, timeout=10.0: _FakeHttpResp(
                    json.dumps({"data": {"hashes": [], "total": 10, "returned": 0, "truncated": True}}).encode("utf-8")
                ),
            ),
            (
                "max_pages_still_truncated",
                lambda _req, timeout=10.0: _FakeHttpResp(
                    json.dumps({"data": {"hashes": [seen_hash], "total": 999_999, "returned": 500, "truncated": True}}).encode("utf-8")
                ),
            ),
        ]
        for label, opener in fail_openers:
            with self.subTest(fail_case=label):
                with (
                    self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
                    patch.object(ProductShippingRateImportBatch.objects, "filter", side_effect=_forbid_finance_orm),
                    patch("finance.drive_ingest.urllib.request.urlopen", side_effect=opener),
                ):
                    with self.assertRaises(FinanceApiError) as err_ctx:
                        poll_drive_folder({"folderId": "folder-ship"}, bridge=bridge_any)
                    self.assertEqual(err_ctx.exception.status, 503)
                    self.assertEqual(err_ctx.exception.code, "products_reader_unavailable")

        # Invalid non-loopback URL or short secret also fails closed with 503 products_reader_unavailable
        with (
            self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
            patch.dict("os.environ", {"TERUISI_DJANGO_PRODUCTS_READER_BASE_URL": "https://evil.example.com"}),
        ):
            with self.assertRaises(FinanceApiError) as url_err:
                poll_drive_folder({"folderId": "folder-ship"}, bridge=bridge_any)
            self.assertEqual(url_err.exception.status, 503)
            self.assertEqual(url_err.exception.code, "products_reader_unavailable")

        with (
            self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
            patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": "too-short"}),
        ):
            with self.assertRaises(FinanceApiError) as sec_err:
                poll_drive_folder({"folderId": "folder-ship"}, bridge=bridge_any)
            self.assertEqual(sec_err.exception.status, 503)
            self.assertEqual(sec_err.exception.code, "products_reader_unavailable")

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_s2_3_selfop_multi_department_traversal_and_cross_month_dynamic_header(self) -> None:
        from datetime import date
        from urllib.parse import parse_qs
        import zipfile
        from finance import reconcile_service
        from finance.import_service import import_finance_payload
        from finance.reconcile_service import generate_post_import_reconciliations
        from inventory import jd_self_operated
        from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact

        # Seed single-month (2026-08) finance report to verify Decision 5.A never truncates cross-month self-op docs
        fin_xlsx = _make_monthly_finance_xlsx(month_sheet="26.8", valid=True)
        dry_fin = dry_run_workbook_bytes(fin_xlsx, file_name="2026年8月财报.xlsx")
        import_finance_payload(dry_fin["normalizedPayload"], "admin@example.test")

        # Seed two self-operated supplier departments with real jd-selfop-* IDs
        dept_masitu = JdLogisticsDepartment.objects.create(
            id=jd_self_operated.department_id("masitu"),
            name="马思图自营",
            business_unit_code="jd-selfop-masitu",
            updated_by="admin@example.test",
        )
        dept_chigo = JdLogisticsDepartment.objects.create(
            id=jd_self_operated.department_id("chigo"),
            name="志高自营",
            business_unit_code="jd-selfop-chigo",
            updated_by="admin@example.test",
        )

        # Older superseded recon batch for masitu (scope_revision=1) MUST NOT be double-counted
        masitu_recon_old = JdLogisticsBatch.objects.create(
            id="batch-masitu-recon-old",
            department=dept_masitu,
            source_kind="self_operated_recon",
            range_start=date(2026, 7, 1),
            range_end=date(2026, 7, 31),
            raw_file_hash=hashlib.sha256(b"m-recon-old").hexdigest(),
            content_hash=hashlib.sha256(b"m-recon-old-c").hexdigest(),
            file_name="masitu-recon-old.xlsx",
            row_count=1,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.create(
            id="fact-masitu-recon-stale",
            department=dept_masitu,
            batch=masitu_recon_old,
            source_kind="self_operated_recon",
            business_date=date(2026, 7, 1),
            goods_code="DOC-STALE",
            row_hash=hashlib.sha256(b"stale").hexdigest(),
            occurrence=1,
            data={
                "docId": "DOC-STALE",
                "docCode": "DOC-STALE",
                "rootType": "返利",
                "bizDate": "2026-07-01",
                "deductionMonth": "2026-07",
                "amountCents": -999_999,
            },
        )

        # Latest recon batch for masitu (scope_revision=2): 2026-07 doc deducted in 2026-08 + TC freight
        masitu_recon_latest = JdLogisticsBatch.objects.create(
            id="batch-masitu-recon-latest",
            department=dept_masitu,
            source_kind="self_operated_recon",
            range_start=date(2026, 7, 1),
            range_end=date(2026, 8, 31),
            raw_file_hash=hashlib.sha256(b"m-recon-latest").hexdigest(),
            content_hash=hashlib.sha256(b"m-recon-latest-c").hexdigest(),
            file_name="masitu-recon-latest.xlsx",
            row_count=2,
            status="imported",
            scope_revision=2,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.create(
            id="fact-masitu-recon-1",
            department=dept_masitu,
            batch=masitu_recon_latest,
            source_kind="self_operated_recon",
            business_date=date(2026, 7, 28),
            goods_code="M-JULY-IN-AUG",
            row_hash=hashlib.sha256(b"m-r-1").hexdigest(),
            occurrence=1,
            data={
                "docId": "M-JULY-IN-AUG",
                "docCode": "M-JULY-IN-AUG",
                "departmentName": "商用厨电采销部",
                "rootType": "返利",
                "subType": "销售返点",
                "bizDate": "2026-07-28",
                "deductionMonth": "2026-08",
                "amountCents": -30_000,
                "settlementState": "已结算",
                "verifyStatus": "已核销",
            },
        )
        JdLogisticsFact.objects.create(
            id="fact-masitu-recon-2",
            department=dept_masitu,
            batch=masitu_recon_latest,
            source_kind="self_operated_recon",
            business_date=date(2026, 8, 15),
            goods_code="M-TC-1",
            row_hash=hashlib.sha256(b"m-r-2").hexdigest(),
            occurrence=1,
            data={
                "docId": "M-TC-1",
                "docCode": "M-TC-1",
                "departmentName": "商用厨电采销部",
                "rootType": "TC运费",
                "subType": "TC增值-中小件",
                "bizDate": "2026-08-15",
                "deductionMonth": "2026-08",
                "amountCents": -10_000,
                "settlementState": "已结算",
                "verifyStatus": "已核销",
            },
        )

        # Multi-batch 7-type logistics bills for masitu (2 separate imported batches, plus intra-dept duplicate feeId)
        masitu_bill_b1 = JdLogisticsBatch.objects.create(
            id="batch-masitu-bill-1",
            department=dept_masitu,
            source_kind="self_operated_logistics_bill",
            range_start=date(2026, 8, 1),
            range_end=date(2026, 8, 31),
            raw_file_hash=hashlib.sha256(b"m-bill-1").hexdigest(),
            content_hash=hashlib.sha256(b"m-bill-1-c").hexdigest(),
            file_name="masitu-bill-1.xlsx",
            row_count=2,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.create(
            id="fact-masitu-bill-1a",
            department=dept_masitu,
            batch=masitu_bill_b1,
            source_kind="self_operated_logistics_bill",
            business_date=date(2026, 8, 10),
            goods_code="SHARED-FEE-001",
            row_hash=hashlib.sha256(b"m-b-1a").hexdigest(),
            occurrence=1,
            data={
                "billingKey": "m-bk-1",
                "billType": "transport_transfer_small",
                "billTypeLabel": "运输转运费-中小件",
                "bizDate": "2026-08-10",
                "deductionMonth": "2026-08",
                "feeId": "SHARED-FEE-001",
                "originalAmountCents": -5_000,
                "discountAmountCents": 0,
                "adjustAmountCents": 0,
                "settleAmountCents": -5_000,
            },
        )
        JdLogisticsFact.objects.create(
            id="fact-masitu-bill-1b-dup",
            department=dept_masitu,
            batch=masitu_bill_b1,
            source_kind="self_operated_logistics_bill",
            business_date=date(2026, 8, 10),
            goods_code="SHARED-FEE-001",
            row_hash=hashlib.sha256(b"m-b-1b-dup").hexdigest(),
            occurrence=2,
            data={
                "billingKey": "m-bk-1-dup",
                "billType": "transport_transfer_small",
                "billTypeLabel": "运输转运费-中小件",
                "bizDate": "2026-08-10",
                "deductionMonth": "2026-08",
                "feeId": "SHARED-FEE-001",  # duplicate within same department -> MUST dedupe
                "originalAmountCents": -5_000,
                "discountAmountCents": 0,
                "adjustAmountCents": 0,
                "settleAmountCents": -5_000,
            },
        )
        masitu_bill_b2 = JdLogisticsBatch.objects.create(
            id="batch-masitu-bill-2",
            department=dept_masitu,
            source_kind="self_operated_logistics_bill",
            range_start=date(2026, 9, 1),
            range_end=date(2026, 9, 30),
            raw_file_hash=hashlib.sha256(b"m-bill-2").hexdigest(),
            content_hash=hashlib.sha256(b"m-bill-2-c").hexdigest(),
            file_name="masitu-bill-2.xlsx",
            row_count=1,
            status="imported",
            scope_revision=2,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.create(
            id="fact-masitu-bill-2",
            department=dept_masitu,
            batch=masitu_bill_b2,
            source_kind="self_operated_logistics_bill",
            business_date=date(2026, 9, 3),
            goods_code="MASITU-SEP-001",
            row_hash=hashlib.sha256(b"m-b-2").hexdigest(),
            occurrence=1,
            data={
                "billingKey": "m-bk-2",
                "billType": "pickup_delivery",
                "billTypeLabel": "收派服务费",
                "bizDate": "2026-09-03",
                "deductionMonth": "2026-09",
                "feeId": "MASITU-SEP-001",
                "originalAmountCents": -7_000,
                "discountAmountCents": 0,
                "adjustAmountCents": 0,
                "settleAmountCents": -7_000,
            },
        )

        # Second department (志高自营): 2026-09 recon doc + logistics bill with SAME feeId SHARED-FEE-001
        chigo_recon = JdLogisticsBatch.objects.create(
            id="batch-chigo-recon-1",
            department=dept_chigo,
            source_kind="self_operated_recon",
            range_start=date(2026, 9, 1),
            range_end=date(2026, 9, 30),
            raw_file_hash=hashlib.sha256(b"c-recon-1").hexdigest(),
            content_hash=hashlib.sha256(b"c-recon-1-c").hexdigest(),
            file_name="chigo-recon-1.xlsx",
            row_count=1,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.create(
            id="fact-chigo-recon-1",
            department=dept_chigo,
            batch=chigo_recon,
            source_kind="self_operated_recon",
            business_date=date(2026, 9, 5),
            goods_code="C-SEP-IN-SEP",
            row_hash=hashlib.sha256(b"c-r-1").hexdigest(),
            occurrence=1,
            data={
                "docId": "C-SEP-IN-SEP",
                "docCode": "C-SEP-IN-SEP",
                "departmentName": "商用厨电采销部",
                "rootType": "返利",
                "subType": "月度返利",
                "bizDate": "2026-09-05",
                "deductionMonth": "2026-09",
                "amountCents": -45_000,
                "settlementState": "已结算",
                "verifyStatus": "已核销",
            },
        )
        chigo_bill = JdLogisticsBatch.objects.create(
            id="batch-chigo-bill-1",
            department=dept_chigo,
            source_kind="self_operated_logistics_bill",
            range_start=date(2026, 8, 1),
            range_end=date(2026, 8, 31),
            raw_file_hash=hashlib.sha256(b"c-bill-1").hexdigest(),
            content_hash=hashlib.sha256(b"c-bill-1-c").hexdigest(),
            file_name="chigo-bill-1.xlsx",
            row_count=1,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.create(
            id="fact-chigo-bill-1",
            department=dept_chigo,
            batch=chigo_bill,
            source_kind="self_operated_logistics_bill",
            business_date=date(2026, 8, 12),
            goods_code="SHARED-FEE-001",
            row_hash=hashlib.sha256(b"c-b-1").hexdigest(),
            occurrence=1,
            data={
                "billingKey": "c-bk-1",
                "billType": "transport_transfer_large",
                "billTypeLabel": "运输转运费-大件",
                "bizDate": "2026-08-12",
                "deductionMonth": "2026-08",
                "feeId": "SHARED-FEE-001",  # SAME feeId as masitu -> MUST NOT be swallowed across departments
                "originalAmountCents": -8_000,
                "discountAmountCents": 0,
                "adjustAmountCents": 0,
                "settleAmountCents": -8_000,
            },
        )

        expected_period_text = "单据覆盖期间：2026-07 至 2026-09（跨月全期间滚动核销）"

        def _assert_reconcile_result(result: dict, *, mode: str) -> None:
            selfop = result["selfopRebateReconciliation"]
            self.assertEqual(selfop["coveredMonthRange"], ["2026-07", "2026-09"], mode)
            self.assertEqual(selfop["coveragePeriodText"], expected_period_text, mode)
            # All 3 active recon docs (2 masitu + 1 chigo), stale batch excluded
            self.assertEqual(selfop["docCount"], 3, mode)
            self.assertEqual(selfop["deductionMonths"], ["2026-08", "2026-09"], mode)

            by_key = {(r["deductionMonth"], r["shopName"]): r for r in selfop["summary"]}
            self.assertEqual(
                set(by_key.keys()),
                {
                    ("2026-08", "马思图自营"),
                    ("2026-09", "马思图自营"),
                    ("2026-08", "志高自营"),
                    ("2026-09", "志高自营"),
                },
                (mode, by_key),
            )
            # 马思图 2026-08: recon rebate -30,000 + TC -10,000 (excluded), bill -5,000 (dup deduped)
            m_aug = by_key[("2026-08", "马思图自营")]
            self.assertEqual(m_aug["rebateEligibleCents"], -30_000, mode)
            self.assertEqual(m_aug["crossMonthRebateCents"], -30_000, mode)
            self.assertEqual(m_aug["tcFreightCents"], -10_000, mode)
            self.assertEqual(m_aug["logisticsSettleCents"], -5_000, mode)
            # 马思图 2026-09: bill from second batch -7,000
            m_sep = by_key[("2026-09", "马思图自营")]
            self.assertEqual(m_sep["docCount"], 0, mode)
            self.assertEqual(m_sep["logisticsSettleCents"], -7_000, mode)
            # 志高 2026-08: bill -8,000 with same feeId preserved across departments!
            c_aug = by_key[("2026-08", "志高自营")]
            self.assertEqual(c_aug["logisticsSettleCents"], -8_000, mode)
            # 志高 2026-09: recon rebate -45,000
            c_sep = by_key[("2026-09", "志高自营")]
            self.assertEqual(c_sep["rebateEligibleCents"], -45_000, mode)
            self.assertEqual(c_sep["sameMonthRebateCents"], -45_000, mode)

            # Parse generated XLSX bytes & verify all 4 sheets' banner row + frozen pane ySplit=2 + merged A1 banner
            raw_xlsx = base64.b64decode(selfop["contentBase64"])
            parsed_sheets = _read_xlsx_sheets(raw_xlsx)
            self.assertEqual(len(parsed_sheets), 4, mode)
            for sheet in parsed_sheets:
                self.assertIn(expected_period_text, str(sheet["rows"][0][0]), (mode, sheet["name"]))
                self.assertEqual(len(sheet["rows"][0]), len(sheet["rows"][1]), (mode, sheet["name"]))
            with zipfile.ZipFile(io.BytesIO(raw_xlsx)) as zf:
                for idx in range(1, 5):
                    xml_text = zf.read(f"xl/worksheets/sheet{idx}.xml").decode("utf-8")
                    self.assertIn('ySplit="2" topLeftCell="A3"', xml_text, (mode, idx))
                    self.assertIn('<mergeCells count="1"><mergeCell ref="A1:', xml_text, (mode, idx))

        # Mode A: ORM mode (development)
        with self.settings(DJANGO_PROCESS_ROLE="development"):
            orm_res = generate_post_import_reconciliations(["2026-08"], erp_shop_rows=[])
        _assert_reconcile_result(orm_res, mode="orm")

        # Mode B: HTTP mode (finance_writer) wired directly to REAL inventory.jd_self_operated functions
        http_queries: list[str] = []

        def _real_inventory_http(_base_url, path, *, method="GET", query="", payload=None, timeout=10.0):
            del payload, timeout
            self.assertEqual(method, "GET")
            self.assertEqual(path, "/api/inventory/jd-self-operated")
            http_queries.append(query)
            qs = parse_qs(query)
            op = qs["operation"][0]
            filters: dict[str, object] = {
                "page": int(qs.get("page", ["1"])[0]),
                "pageSize": int(qs.get("pageSize", ["100"])[0]),
            }
            if "departmentId" in qs:
                filters["departmentId"] = qs["departmentId"][0]
            if op == "reconciliation":
                return {"success": True, "data": jd_self_operated.reconciliation(filters)}
            if op == "logistics_bills":
                return {"success": True, "data": jd_self_operated.logistics_bills(filters)}
            raise AssertionError(f"Unexpected op: {op}")

        with (
            self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
            patch.object(reconcile_service, "_internal_hmac_get_or_post", side_effect=_real_inventory_http),
        ):
            http_res = generate_post_import_reconciliations(["2026-08"], erp_shop_rows=[])
        _assert_reconcile_result(http_res, mode="http")
        # First department reused page 1; second department queried explicitly with departmentId
        self.assertTrue(any("departmentId=" in q for q in http_queries), http_queries)

        # Collision disambiguation when two departments both carry placeholder "京东自营" or identical shopName
        collision_wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=[
                {
                    "docCode": "COL-1",
                    "shopName": "京东自营",
                    "departmentId": "jd-selfop-masitu",
                    "departmentName": "马思图自营",
                    "rootType": "返利",
                    "bizDate": "2026-08-01",
                    "deductionMonth": "2026-08",
                    "amountCents": -1_000,
                },
                {
                    "docCode": "COL-2",
                    "shopName": "京东自营",
                    "departmentId": "jd-selfop-chigo",
                    "departmentName": "志高自营",
                    "rootType": "返利",
                    "bizDate": "2026-08-02",
                    "deductionMonth": "2026-08",
                    "amountCents": -2_000,
                },
                {
                    "docCode": "COL-3",
                    "shopName": "自营旗舰店",
                    "departmentId": "jd-selfop-masitu",
                    "departmentName": "马思图自营",
                    "rootType": "返利",
                    "bizDate": "2026-08-03",
                    "deductionMonth": "2026-08",
                    "amountCents": -3_000,
                },
                {
                    "docCode": "COL-4",
                    "shopName": "自营旗舰店",
                    "departmentId": "jd-selfop-chigo",
                    "departmentName": "志高自营",
                    "rootType": "返利",
                    "bizDate": "2026-08-04",
                    "deductionMonth": "2026-08",
                    "amountCents": -4_000,
                },
            ],
            logistics_bill_rows=[],
        )
        col_shops = {r["shopName"] for r in collision_wb["summary"]}
        self.assertEqual(
            col_shops,
            {"马思图自营", "志高自营", "自营旗舰店（马思图自营）", "自营旗舰店（志高自营）"},
        )

        # Empty dataset dynamic banner check across all 4 sheets
        empty_wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=[],
            logistics_bill_rows=[],
        )
        empty_text = "单据覆盖期间：暂无已入库自营对账或物流账单单据（跨月全期间滚动核销）"
        self.assertEqual(empty_wb["coveredMonthRange"], [])
        self.assertEqual(empty_wb["coveragePeriodText"], empty_text)
        empty_sheets = _read_xlsx_sheets(empty_wb["xlsxBytes"])
        self.assertEqual(len(empty_sheets), 4)
        for sh in empty_sheets:
            self.assertIn(empty_text, str(sh["rows"][0][0]), sh["name"])

        # Unattributed-only dataset dynamic banner check
        unattr_wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=[
                {
                    "docCode": "NO-MONTH-1",
                    "shopName": "马思图自营",
                    "rootType": "返利",
                    "amountCents": -500,
                }
            ],
            logistics_bill_rows=[],
        )
        self.assertEqual(unattr_wb["coveredMonthRange"], [])
        self.assertEqual(
            unattr_wb["coveragePeriodText"],
            "单据覆盖期间：未归属月份单据共 1 笔（跨月全期间滚动核销）",
        )

        # Real-world VC rows with bizDate months but no separate deductionMonth
        biz_only_wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=[
                {
                    "docCode": "BIZ-ONLY-1",
                    "shopName": "马思图自营",
                    "rootType": "返利",
                    "bizDate": "2026-02-15",
                    "amountCents": -300,
                },
                {
                    "docCode": "BIZ-ONLY-2",
                    "shopName": "马思图自营",
                    "rootType": "返利",
                    "bizDate": "2026-12-20",
                    "amountCents": -200,
                },
            ],
            logistics_bill_rows=[],
        )
        self.assertEqual(biz_only_wb["coveredMonthRange"], ["2026-02", "2026-12"])
        self.assertEqual(
            biz_only_wb["coveragePeriodText"],
            "单据覆盖期间：2026-02 至 2026-12（跨月全期间滚动核销）；其中未归属扣款月单据 2 笔",
        )

    def test_s2_3_loopback_http_bypasses_proxy_env_and_unique_req_id(self) -> None:
        from http.server import BaseHTTPRequestHandler
        from finance import drive_ingest, reconcile_service

        sample_hash = hashlib.sha256(b"proxy-bypass-ok").hexdigest()
        received: list[tuple[str, str, str]] = []

        class _LoopbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                received.append(("POST", self.path, self.headers.get("X-Teruisi-Request-Id", "")))
                payload = {
                    "operation": "completed_shipping_rate_hashes",
                    "data": {"hashes": [sample_hash], "total": 1, "returned": 1, "truncated": False},
                }
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                received.append(("GET", self.path, self.headers.get("X-Teruisi-Request-Id", "")))
                payload = {"success": True, "data": {"items": [], "total": 0}}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(
                "os.environ",
                {
                    "HTTP_PROXY": "http://127.0.0.1:1",
                    "HTTPS_PROXY": "http://127.0.0.1:1",
                    "ALL_PROXY": "http://127.0.0.1:1",
                    "TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET,
                    "TERUISI_DJANGO_PRODUCTS_READER_BASE_URL": f"http://127.0.0.1:{port}",
                },
            ):
                # Real socket connect to 127.0.0.1:{port} with NO urlopen mock, bypassing poisoned proxy env
                hashes = drive_ingest._fetch_completed_shipping_rate_hashes_http()
                self.assertEqual(hashes, {sample_hash})

                r1 = reconcile_service._internal_hmac_get_or_post(
                    f"http://127.0.0.1:{port}",
                    "/api/inventory/jd-self-operated",
                    method="GET",
                    query="operation=reconciliation&page=1&pageSize=100",
                    timeout=5.0,
                )
                r2 = reconcile_service._internal_hmac_get_or_post(
                    f"http://127.0.0.1:{port}",
                    "/api/inventory/jd-self-operated",
                    method="GET",
                    query="operation=reconciliation&page=1&pageSize=100",
                    timeout=5.0,
                )
                self.assertEqual(r1, {"success": True, "data": {"items": [], "total": 0}})
                self.assertEqual(r2, {"success": True, "data": {"items": [], "total": 0}})
        finally:
            server.shutdown()
            server.server_close()

        get_req_ids = [rid for method, _path, rid in received if method == "GET"]
        self.assertEqual(len(get_req_ids), 2)
        self.assertTrue(all(rid.startswith("fin-rec-") for rid in get_req_ids))
        self.assertEqual(len(set(get_req_ids)), 2)

    @patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
    def test_s2_3_http_multi_dept_pagination_via_real_view_and_no_fee_id_dedupe(self) -> None:
        from datetime import date
        from urllib.parse import urlparse
        from django.test import RequestFactory
        from finance import reconcile_service
        from inventory import jd_self_operated, jd_self_operated_views
        from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment, JdLogisticsFact

        # Dept 1 (sorts first by name): 0 recon rows & 0 logistics bills
        JdLogisticsDepartment.objects.create(
            id=jd_self_operated.department_id("aaa_empty"),
            name="A空对账自营",
            business_unit_code="jd-selfop-aaa_empty",
            updated_by="admin@example.test",
        )
        # Dept 2: 125 recon rows (>100 across 2 pages) + 3 no-feeId monthly bill rows (2 distinct + 1 exact dup)
        dept_big = JdLogisticsDepartment.objects.create(
            id=jd_self_operated.department_id("zzz_big"),
            name="Z大批量自营",
            business_unit_code="jd-selfop-zzz_big",
            updated_by="admin@example.test",
        )
        big_recon_batch = JdLogisticsBatch.objects.create(
            id="batch-big-recon-1",
            department=dept_big,
            source_kind="self_operated_recon",
            range_start=date(2026, 8, 1),
            range_end=date(2026, 8, 31),
            raw_file_hash=hashlib.sha256(b"big-recon").hexdigest(),
            content_hash=hashlib.sha256(b"big-recon-c").hexdigest(),
            file_name="big-recon.xlsx",
            row_count=125,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="admin@example.test",
        )
        JdLogisticsFact.objects.bulk_create(
            [
                JdLogisticsFact(
                    id=f"fact-big-recon-{i:03d}",
                    department=dept_big,
                    batch=big_recon_batch,
                    source_kind="self_operated_recon",
                    business_date=date(2026, 8, 1),
                    goods_code=f"BIG-DOC-{i:03d}",
                    row_hash=hashlib.sha256(f"big-r-{i}".encode("utf-8")).hexdigest(),
                    occurrence=1,
                    data={
                        "docId": f"BIG-DOC-{i:03d}",
                        "docCode": f"BIG-DOC-{i:03d}",
                        "departmentName": "商用厨电采销部",
                        "rootType": "返利",
                        "subType": "月度返利",
                        "bizDate": "2026-08-05",
                        "deductionMonth": "2026-08",
                        "amountCents": -100,
                    },
                )
                for i in range(1, 126)
            ]
        )

        big_bill_batch = JdLogisticsBatch.objects.create(
            id="batch-big-bill-1",
            department=dept_big,
            source_kind="self_operated_logistics_bill",
            range_start=date(2026, 8, 1),
            range_end=date(2026, 8, 31),
            raw_file_hash=hashlib.sha256(b"big-bill").hexdigest(),
            content_hash=hashlib.sha256(b"big-bill-c").hexdigest(),
            file_name="big-bill.xlsx",
            row_count=3,
            status="imported",
            scope_revision=1,
            origin="manual",
            actor="admin@example.test",
        )
        # Same monthly billNo with NO feeId: 2 distinct productCode/feeType lines + 1 exact duplicate
        no_fee_bills = [
            {
                "billingKey": "nf-1",
                "billType": "storage_spare",
                "billTypeLabel": "仓储服务费-备件",
                "billNo": "MONTH-BILL-202608",
                "productCode": "SKU-X1",
                "feeType": "常规仓储费",
                "bizDate": "2026-08-20",
                "deductionMonth": "2026-08",
                "settleAmountCents": -1_200,
            },
            {
                "billingKey": "nf-2",
                "billType": "storage_spare",
                "billTypeLabel": "仓储服务费-备件",
                "billNo": "MONTH-BILL-202608",
                "productCode": "SKU-X2",
                "feeType": "超期仓储费",
                "bizDate": "2026-08-20",
                "deductionMonth": "2026-08",
                "settleAmountCents": -2_300,
            },
            {
                "billingKey": "nf-3-dup",
                "billType": "storage_spare",
                "billTypeLabel": "仓储服务费-备件",
                "billNo": "MONTH-BILL-202608",
                "productCode": "SKU-X1",
                "feeType": "常规仓储费",
                "bizDate": "2026-08-20",
                "deductionMonth": "2026-08",
                "settleAmountCents": -1_200,  # exact dup of nf-1 -> MUST dedupe
            },
        ]
        for idx, bdata in enumerate(no_fee_bills, 1):
            JdLogisticsFact.objects.create(
                id=f"fact-big-bill-{idx}",
                department=dept_big,
                batch=big_bill_batch,
                source_kind="self_operated_logistics_bill",
                business_date=date(2026, 8, 20),
                goods_code=bdata["productCode"],
                row_hash=hashlib.sha256(f"nf-bill-{idx}".encode("utf-8")).hexdigest(),
                occurrence=idx,
                data=bdata,
            )

        class _FakeResp:
            def __init__(self, body_bytes: bytes, status: int = 200) -> None:
                self._body = body_bytes
                self.status = status

            def read(self, _limit: int = -1) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        rf = RequestFactory()
        seen_urls: list[str] = []

        def _route_to_real_inventory_view(req, *, timeout: float = 15.0):
            del timeout
            parsed = urlparse(req.full_url)
            seen_urls.append(f"{parsed.path}?{parsed.query}")
            meta = {
                "HTTP_" + k.upper().replace("-", "_"): v
                for k, v in req.header_items()
                if k.lower() != "content-type"
            }
            django_req = rf.get(f"{parsed.path}?{parsed.query}", **meta)
            with self.settings(DJANGO_PROCESS_ROLE="inventory_reader"):
                resp = jd_self_operated_views.endpoint(django_req)
            self.assertEqual(resp.status_code, 200, resp.content)
            return _FakeResp(resp.content, status=resp.status_code)

        with (
            self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
            patch.object(reconcile_service, "_loopback_urlopen", side_effect=_route_to_real_inventory_view),
        ):
            recon_rows, bill_rows = reconcile_service._try_load_selfop_facts()

        self.assertEqual(len(recon_rows), 125)
        self.assertEqual(len(bill_rows), 3)
        self.assertTrue(
            any("departmentId=jd-selfop-zzz_big" in u and "page=2" in u for u in seen_urls),
            seen_urls,
        )

        wb = generate_selfop_rebate_reconciliation_workbook(
            selfop_recon_rows=recon_rows,
            logistics_bill_rows=bill_rows,
        )
        self.assertEqual(len(wb["docs"]), 125)
        self.assertEqual(len(wb["summary"]), 1)
        summary_entry = wb["summary"][0]
        self.assertEqual(summary_entry["shopName"], "Z大批量自营")
        self.assertEqual(summary_entry["rebateEligibleCents"], -12_500)
        # 2 distinct no-feeId monthly bill lines preserved (-1,200 + -2,300 = -3,500), 1 exact duplicate deduped!
        self.assertEqual(summary_entry["logisticsSettleCents"], -3_500)

        # Exceeding max_pages (300 pages for reconciliation) fails closed with 503 FinanceApiError
        page_calls: list[int] = []

        def _over_limit_recon(_base_url, _path, *, method="GET", query="", payload=None, timeout=15.0):
            del method, payload, timeout
            from urllib.parse import parse_qs

            qs = parse_qs(query)
            if qs["operation"][0] == "reconciliation":
                page_calls.append(int(qs["page"][0]))
                return {
                    "data": {
                        "departments": [{"id": "jd-selfop-zzz_big", "name": "Z大批量自营"}],
                        "departmentId": "jd-selfop-zzz_big",
                        "items": [{"docId": f"D-{qs['page'][0]}-{i}"} for i in range(100)],
                        "total": 30_100,
                    }
                }
            return {"data": {"departments": [], "items": [], "total": 0}}

        with (
            self.settings(DJANGO_PROCESS_ROLE="finance_writer"),
            patch.object(reconcile_service, "_internal_hmac_get_or_post", side_effect=_over_limit_recon),
        ):
            with self.assertRaises(FinanceApiError) as over_err:
                reconcile_service._fetch_selfop_facts_http()
            self.assertEqual(over_err.exception.status, 503)
            self.assertEqual(over_err.exception.code, "service_unavailable")
        self.assertEqual(len(page_calls), 300)


