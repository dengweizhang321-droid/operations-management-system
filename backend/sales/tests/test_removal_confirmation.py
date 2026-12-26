from __future__ import annotations

import json
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from sales.models import (
    SalesDataRevision,
    SalesImportAttempt,
    SalesImportScopeHead,
    SalesOrderLine,
    SalesRawUploadSession,
    SalesStagedImportSession,
    SalesWriteAuthority,
)
from sales.write_service import (
    REMOVAL_UNCONFIRMED_CODE,
    SalesImportServiceError,
    begin_raw_upload,
    begin_staged_import,
    claim_raw_upload,
    complete_staged_import,
    finish_raw_upload,
    register_raw_upload_chunk,
    stage_normalized_chunk,
)

from .cutover_fixtures import install_writer_runtime_guard
from .factories import TEST_SECRET, make_line, signed_headers
from .test_write_service import (
    AUTHORITY_EPOCH,
    CHANNEL_A,
    CHANNEL_B,
    CUTOVER_ID,
    normalized_row,
    raw_chunk_registration,
)

ACTOR = "admin@example.test"
CHANNEL_C = "天猫-志高亿用专卖店"
START, END = "2024-01-01", "2024-01-05"


def row(number: int, day: str, channel: str = CHANNEL_A, **overrides: object):
    text = f"{day} 10:00:00"
    return normalized_row(
        number, channel=channel, shipTime=text, salesTime=text, orderTime=text, **overrides
    )


@patch.dict("os.environ", {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
@override_settings(
    DJANGO_PROCESS_ROLE="sales_writer",
    DJANGO_EXPECT_READ_ONLY=False,
    SALES_WRITE_AUTHORITY_EPOCH=AUTHORITY_EPOCH,
    SALES_WRITE_CUTOVER_ID=CUTOVER_ID,
)
class SalesRemovalConfirmationTests(TestCase):
    def setUp(self) -> None:
        SalesWriteAuthority.objects.filter(id=1).update(
            status="active",
            authority_epoch=AUTHORITY_EPOCH,
            cutover_id=CUTOVER_ID,
            activated_at=timezone.now(),
        )
        install_writer_runtime_guard(CUTOVER_ID)
        self.uploads = 0

    def _stage(self, rows, *, start=START, end=END, raw=None, key=None, file_name=None, check=True):
        self.uploads += 1
        key = key or f"upload-{self.uploads}"
        payload = {
            "fingerprint": key,
            "fileName": file_name or f"{key}.xlsx",
            "fileSizeBytes": 7 if raw else 1_024,
            "rawFileHash": f"{sum(key.encode()):064x}",
            "sheetName": "销售单明细账",
            "expectedStartDate": start,
            "expectedEndDate": end,
            "chunkCount": 1,
            "sourceTotals": {},
            **({"checkRemoval": True} if check else {}),
        }
        if raw:
            payload.update(rawUploadId=raw["id"], rawUploadOwnerToken=raw["ownerToken"])
        session = begin_staged_import(payload, ACTOR)
        if session["status"] == "completed":  # The page service sends no rows then.
            return str(session["id"])
        chunk = {"sessionId": session["id"], "chunkIndex": 0, "rows": rows}
        if raw:
            chunk["rawUploadOwnerToken"] = raw["ownerToken"]
        stage_normalized_chunk(chunk, ACTOR)
        return str(session["id"])

    def _complete(self, session_id, token="", *, check=True, owner=None):
        return complete_staged_import(
            session_id, ACTOR, owner, check_removal=check, confirm_removal_token=token
        )

    def _refused(self, session_id, token="", *, owner=None):
        with self.assertRaises(SalesImportServiceError) as caught:
            self._complete(session_id, token, owner=owner)
        self.assertEqual(caught.exception.code, REMOVAL_UNCONFIRMED_CODE)
        self.assertEqual(caught.exception.status, 409)
        return caught.exception.details

    def _seed(self, rows, **scope):
        self._complete(self._stage(rows, **scope), check=False)

    def _state(self):
        head = SalesImportScopeHead.objects.get()
        return (
            list(SalesOrderLine.objects.order_by("source_line_key").values_list(
                "source_line_key", "last_import_batch_id"
            )),
            SalesDataRevision.objects.get(domain="sales").revision,
            (head.status, head.owner_token, head.state_token, head.generation),
        )

    def test_without_the_flag_data_is_replaced_as_before(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        result = self._complete(self._stage([row(1, START)]), check=False)
        self.assertEqual(result["status"], "imported")
        self.assertNotIn("deletedRowCount", result)
        self.assertEqual(SalesOrderLine.objects.count(), 1)

    def test_complete_file_and_fewer_rows_ask_nothing(self) -> None:
        self._seed([row(1, START), row(2, START), row(3, END, CHANNEL_B)])
        result = self._complete(self._stage([row(1, START), row(3, END, CHANNEL_B)]))
        self.assertEqual(result["status"], "imported")
        self.assertNotIn("deletedRowCount", result)

    def test_each_lost_row_is_listed_once_and_nothing_is_written(self) -> None:
        self._seed([
            row(1, "2024-01-01"),
            row(2, "2024-01-02"),
            row(3, "2024-01-01", CHANNEL_B, allocatedAmountCents=2_000_000),
            row(4, "2024-01-01", CHANNEL_C, allocatedAmountCents=9_999),
            row(5, "2024-01-02", CHANNEL_C),
            row(6, "2024-01-04"),
            row(7, "2024-01-05", CHANNEL_C),
            row(8, "2024-01-02", CHANNEL_B, allocatedAmountCents=1_000_000),
        ])
        # Counted as a row, not as net sales.
        SalesOrderLine.objects.filter(source_line_key="line-8").update(is_net_sales_row=False)
        before = self._state()
        session_id = self._stage([row(1, "2024-01-01"), row(2, "2024-01-02"), row(4, "2024-01-01", CHANNEL_C)])
        lines = self._refused(session_id)["removedLines"]
        self.assertEqual(lines, [
            "01-04 至 01-05 整天没有数据：系统里已有 2 天、2 行，净销售额 0.01 万元",
            f"整个范围都没有的店铺：{CHANNEL_B}（2 行，2.00 万元）",
            f"{CHANNEL_C} 少了 1 天：01-02（1 行，50.00 元）",
        ])
        self.assertEqual(self._state(), before)
        self.assertEqual(SalesStagedImportSession.objects.get(id=session_id).status, "ready")
        self.assertEqual(
            SalesImportAttempt.objects.filter(session_id=session_id).get().error_code,
            REMOVAL_UNCONFIRMED_CODE,
        )

    def test_confirmation_imports_and_counts_only_deleted_rows(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B), row(3, END, CHANNEL_B)])
        outside = make_line(900, "outside", ship_time="2023-12-31 10:00:00", channel=CHANNEL_B)
        outside.save()
        session_id = self._stage([row(1, START)])
        token = self._refused(session_id)["confirmRemovalToken"]
        self.assertEqual(self._refused(session_id, "0" * 64)["confirmRemovalToken"], token)
        result = self._complete(session_id, token)
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["deletedRowCount"], 2)
        self.assertEqual(
            sorted(SalesOrderLine.objects.values_list("source_line_key", flat=True)),
            ["line-1", "outside"],
        )

    def test_a_changed_list_needs_a_new_confirmation(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        session_id = self._stage([row(1, START)])
        old = self._refused(session_id)["confirmRemovalToken"]
        self._seed([row(1, START), row(2, END, CHANNEL_B), row(3, "2024-01-03", CHANNEL_C)])
        new = self._refused(session_id, old)["confirmRemovalToken"]
        self.assertNotEqual(old, new)
        self.assertEqual(self._complete(session_id, new)["deletedRowCount"], 2)

    def test_same_list_but_newer_data_or_another_file_needs_a_new_confirmation(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        session_id = self._stage([row(1, START)])
        old = self._refused(session_id)["confirmRemovalToken"]
        other = self._stage([row(1, START, quantity=3)])
        self.assertNotEqual(self._refused(other, old)["confirmRemovalToken"], old)
        # Same shop and day, but the automatic import has corrected and added rows.
        self._seed([row(1, START, quantity=2), row(2, END, CHANNEL_B), row(3, END, CHANNEL_B)])
        details = self._refused(session_id, old)
        self.assertIn("2 行", details["removedLines"][0])
        self.assertEqual(SalesOrderLine.objects.count(), 3)
        self.assertEqual(self._complete(session_id, details["confirmRemovalToken"])["deletedRowCount"], 2)

    def test_full_file_again_after_a_wrong_confirmation_is_really_imported(self) -> None:
        full = [row(1, START), row(2, END, CHANNEL_B)]
        self._complete(self._stage(full, key="full"))
        part = self._stage([row(1, START)], key="part")
        self._complete(part, self._refused(part)["confirmRemovalToken"])
        self.assertEqual(SalesOrderLine.objects.count(), 1)
        self.assertEqual(self._complete(self._stage(full, key="full"))["status"], "imported")
        self.assertEqual(SalesOrderLine.objects.count(), 2)
        # Once more, also renamed: nothing to do. Automatic imports keep their replay.
        again = self._stage(full, key="full", file_name="renamed.xlsx")
        self.assertEqual(self._complete(again)["status"], "duplicate")
        replayed = self._stage([row(1, START)], key="part", check=False)
        self.assertEqual(replayed, part)
        self.assertEqual(SalesOrderLine.objects.count(), 2)

    def test_only_a_refused_idle_session_is_replaced(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        self._stage([row(1, START)], key="never-refused")
        refused = self._stage([row(1, START)], key="busy")
        self._refused(refused)
        SalesStagedImportSession.objects.filter(id=refused).update(status="processing", owner_token="x")
        for key in ("never-refused", "busy"):
            with self.subTest(key=key), self.assertRaisesMessage(SalesImportServiceError, "不同元数据"):
                self._stage([row(1, START)], key=key, file_name="renamed.xlsx")

    def test_identical_content_still_answers_duplicate(self) -> None:
        self._seed([row(1, START)])
        result = self._complete(self._stage([row(1, START)]))
        self.assertEqual(result["status"], "duplicate")

    def test_brush_warehouse_rows_are_not_reported(self) -> None:
        self._seed([row(1, START)])
        make_line(
            900, "brush", ship_time=f"{END} 10:00:00", channel=CHANNEL_B, warehouse="刷刷仓"
        ).save()
        self.assertEqual(self._complete(self._stage([row(1, START)]))["status"], "imported")

    def test_long_lists_are_shortened_and_cross_year_days_show_the_year(self) -> None:
        days = [f"2023-12-{day:02d}" for day in range(18, 32, 2)]
        kept = [row(100 + index, day) for index, day in enumerate(days)]
        self._seed(
            kept + [row(200 + index, day, CHANNEL_B) for index, day in enumerate(days)],
            start="2023-12-01",
        )
        lines = self._refused(
            self._stage(kept + [row(300, "2023-12-01", CHANNEL_B)], start="2023-12-01")
        )["removedLines"]
        self.assertEqual(len(lines), 1)
        self.assertIn("少了 7 天：2023-12-18、", lines[0])
        self.assertIn("2023-12-28 等 7 天（7 行", lines[0])

        # 14 separate whole-day runs: 12 lines and a summary.
        SalesOrderLine.objects.all().delete()
        self._seed(
            [row(number, f"2024-03-{number:02d}") for number in range(1, 29)],
            start="2024-03-01",
            end="2024-03-28",
        )
        lines = self._refused(self._stage(
            [row(number, f"2024-03-{number:02d}") for number in range(1, 29, 2)],
            start="2024-03-01",
            end="2024-03-28",
        ))["removedLines"]
        self.assertEqual(len(lines), 13)
        self.assertEqual(lines[-1], "另有 1 个店铺、2 行没有逐一列出")

        # A shop that is missing altogether is always named.
        self._seed(
            [row(number, f"2024-03-{number:02d}") for number in range(1, 29)]
            + [row(100, "2024-03-01", CHANNEL_B)],
            start="2024-03-01",
            end="2024-03-28",
        )
        lines = self._refused(self._stage(
            [row(number, f"2024-03-{number:02d}") for number in range(1, 29, 2)],
            start="2024-03-01",
            end="2024-03-28",
        ))["removedLines"]
        self.assertIn(CHANNEL_B, lines[0])

    def test_cancel_then_another_upload_and_a_renamed_copy(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        first = self._stage([row(1, START)], key="same-bytes")
        self._refused(first)
        renamed = self._stage([row(1, START)], key="same-bytes", file_name="renamed.xlsx")
        self.assertNotEqual(first, renamed)
        self._refused(renamed)
        full = self._complete(self._stage([row(1, START), row(2, END, CHANNEL_B), row(3, END)]))
        self.assertEqual(full["status"], "imported")

    def test_raw_upload_can_be_confirmed_after_other_data_was_published(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        request = {
            "fingerprint": "raw-confirm",
            "fileName": "raw-confirm.xlsx",
            "fileSizeBytes": 7,
            "chunkCount": 1,
            "expectedStartDate": START,
            "expectedEndDate": END,
        }

        def claim():
            upload = begin_raw_upload(request, ACTOR)
            if not upload["receivedChunkIndexes"]:
                register_raw_upload_chunk(
                    raw_chunk_registration(str(upload["id"]), 0, b"payload"), ACTOR
                )
            return claim_raw_upload(str(upload["id"]), ACTOR)

        def attempt(token):
            raw = claim()
            session_id = self._stage([row(1, START)], raw=raw, key="raw-confirm")
            try:
                return self._complete(session_id, token, owner=raw["ownerToken"])
            finally:
                if SalesStagedImportSession.objects.get(id=session_id).status != "completed":
                    finish_raw_upload(
                        raw["id"], ACTOR, owner_token=raw["ownerToken"], completed=False
                    )

        with self.assertRaises(SalesImportServiceError) as refused:
            attempt("")
        token = refused.exception.details["confirmRemovalToken"]
        # Same lost list, but newer data: asked again, then the same upload goes through.
        self._seed([row(1, START, quantity=2), row(2, END, CHANNEL_B)])
        with self.assertRaises(SalesImportServiceError) as refused:
            attempt(token)
        self.assertEqual(refused.exception.code, REMOVAL_UNCONFIRMED_CODE)
        result = attempt(refused.exception.details["confirmRemovalToken"])
        self.assertEqual(result["status"], "imported")
        self.assertEqual(result["deletedRowCount"], 1)

    def test_an_upload_that_was_never_refused_keeps_its_baseline(self) -> None:
        self._seed([row(1, START)])
        request = {
            "fingerprint": "raw-plain",
            "fileName": "raw-plain.xlsx",
            "fileSizeBytes": 7,
            "chunkCount": 1,
            "expectedStartDate": START,
            "expectedEndDate": END,
        }
        upload_id = str(begin_raw_upload(request, ACTOR)["id"])
        register_raw_upload_chunk(raw_chunk_registration(upload_id, 0, b"payload"), ACTOR)
        baseline = SalesRawUploadSession.objects.get(id=upload_id).publication_baseline
        self._seed([row(1, START, quantity=2)])
        self.assertEqual(str(begin_raw_upload(request, ACTOR)["id"]), upload_id)
        self.assertEqual(
            SalesRawUploadSession.objects.get(id=upload_id).publication_baseline, baseline
        )

    def test_staged_api_passes_the_flag_and_returns_the_list(self) -> None:
        self._seed([row(1, START), row(2, END, CHANNEL_B)])
        session_id = self._stage([row(1, START)])
        url = "/api/sales/imports/staged"

        def post(request_id, **extra):
            body = json.dumps({"action": "complete", "sessionId": session_id, **extra}).encode()
            return self.client.post(
                url,
                data=body,
                content_type="application/json",
                headers=signed_headers(url, method="POST", body=body, request_id=request_id),
            )

        refused = post("removal-1", checkRemoval=True)
        self.assertEqual(refused.status_code, 409, refused.content)
        payload = refused.json()
        self.assertEqual((payload["ok"], payload["status"], payload["code"]), (False, "rejected", REMOVAL_UNCONFIRMED_CODE))
        self.assertEqual(len(payload["removedLines"]), 1)
        confirmed = post("removal-2", checkRemoval=True, confirmRemovalToken=payload["confirmRemovalToken"])
        self.assertEqual(confirmed.status_code, 201, confirmed.content)
        self.assertEqual(confirmed.json()["deletedRowCount"], 1)
