from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from market import annotations
from market.admin import execute_master_command
from market.annotation_prompt_rules import prompt_issues
from market.errors import MarketApiError
from market.images import execute_image_command, _finish, _digest
from market.import_service import import_market_payload
from market.models import (MarketAnnotationItem, MarketAnnotationJob, MarketDataRevision, MarketImageCache, MarketImageCacheJob,
    MarketImageCacheJobItem, MarketPriceSnapshot, MarketRankingEntry, MarketSkuAnnotation,
    MarketSubcategoryTaxonomy)
from market.test_annotation_planning_round2 import PRINCIPAL, PlanningFixtures

from .factories import market_row, prepared_payload

URL = "https://img10.360buyimg.com/n5/jfs/%s.jpg"


def day_row(day="2026-12-18", sku="SKU-001", **values):
    return market_row(periodStart=day, periodEnd=day, skuCode=sku, subcategory="", imageUrl="", **values)


class DailyImportTests(TestCase):
    def setUp(self):
        # Write authority and the options projection have their own tests.
        for target in ("market.import_service.assert_write_authority", "market.analysis_options_projection.synchronize_import"):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        MarketDataRevision.objects.get_or_create(domain="market", defaults={"revision": 1, "source_digest": "a" * 64})
        MarketSubcategoryTaxonomy.objects.create(id="t1", category="商用净饮水设备", subcategory="商用直饮机")

    def load(self, *rows, seed="f"):
        return import_market_payload(prepared_payload(*rows, raw_seed=seed), PRINCIPAL.email)

    def entry(self, day="2026-12-18", sku="SKU-001"):
        return MarketRankingEntry.objects.get(period_end=day, sku_code=sku)

    def test_import_inherits_the_latest_value_and_leaves_source_and_duplicates_alone(self):
        self.load(day_row("2026-11-30"))
        MarketRankingEntry.objects.update(subcategory="商用直饮机")
        self.assertEqual(self.load(day_row())["status"], "imported")
        self.assertEqual((self.entry().subcategory, self.entry().source_subcategory), ("商用直饮机", ""))
        self.assertEqual(self.load(day_row())["status"], "duplicate")
        MarketSubcategoryTaxonomy.objects.update(status="inactive")
        self.load(day_row("2026-12-19"))
        self.assertEqual(self.entry("2026-12-19").subcategory, "")
        self.assertEqual(MarketSubcategoryTaxonomy.objects.get().status, "inactive")

    def test_reimport_keeps_value_and_captured_image_that_only_the_replaced_rows_carry(self):
        batch = self.load(day_row())["batch"]["id"]
        MarketRankingEntry.objects.update(subcategory="商用直饮机")
        self.images(batch, "a")
        self.assertEqual(self.load(day_row())["status"], "duplicate")
        self.assertEqual(self.load(day_row(quantity=51), seed="g")["status"], "imported")
        self.assertEqual((self.entry().subcategory, self.entry().image_url), ("商用直饮机", URL % "a"))

    def images(self, batch, name, sku="SKU-001"):
        return execute_image_command({"action": "apply_ranking_images", "batchId": batch,
            "images": [{"skuCode": sku, "imageUrl": URL % name}]}, PRINCIPAL)

    def finish(self, batch, name, sha):
        MarketImageCache.objects.update_or_create(source_url=URL % name, defaults=dict(status="ready", content_sha256=sha * 64))
        job = MarketImageCacheJob.objects.get(scope_key=f"ranking-images:{batch}")
        self.assertEqual(job.batch_id, batch)
        job.lease_token_hash, job.status, job.lease_epoch = _digest("token"), "running", 1
        job.save()
        MarketImageCacheJobItem.objects.filter(job_id=job.id).update(status="ready")
        _finish({"jobId": job.id, "jobLeaseToken": "token", "jobEpoch": 1}, PRINCIPAL)

    def test_images_stay_inside_their_day_and_month(self):
        self.load(day_row("2026-11-30"))
        older = self.load(day_row("2026-12-17"))["batch"]["id"]
        result = self.images(older, "a")
        self.assertEqual((result["entriesFilled"], result["snapshotsFilled"], result["unmatchedImages"]), (1, 1, 0))
        self.assertEqual(self.entry("2026-11-30").image_url, "")
        self.assertEqual(MarketPriceSnapshot.objects.get(month="2026-11").image_url, "")
        self.assertEqual(self.images(older, "other")["entriesFilled"], 0)
        self.assertEqual(self.images(older, "a", sku="unknown")["unmatchedImages"], 1)

    def test_only_a_different_picture_resets_the_price_and_a_late_day_never_does(self):
        first, second, late = (self.load(day_row(day), seed=day)["batch"]["id"] for day in ("2026-12-17", "2026-12-18", "2026-12-16"))
        self.images(first, "a")
        self.finish(first, "a", "a")
        MarketPriceSnapshot.objects.update(image_content_sha256="a" * 64, confirmed_market_price_cents=100, ai_price_type="到手价")
        self.images(second, "same")
        self.finish(second, "same", "a")
        self.images(late, "late")
        self.finish(late, "late", "c")
        self.assertEqual(MarketPriceSnapshot.objects.get().confirmed_market_price_cents, 100)
        third = self.load(day_row("2026-12-19"))["batch"]["id"]
        self.images(third, "new")
        self.finish(third, "new", "b")
        snapshot = MarketPriceSnapshot.objects.get()
        self.assertEqual((snapshot.confirmed_market_price_cents, snapshot.ai_price_type, snapshot.image_url, snapshot.image_content_sha256),
                         (None, "", URL % "new", "b" * 64))

    def test_backfill_previews_fills_only_blanks_and_reverts(self):
        self.load(day_row("2026-10-01"))
        MarketRankingEntry.objects.update(subcategory="商用直饮机")
        self.load(day_row(sku="SKU-002"))
        MarketRankingEntry.objects.filter(sku_code="SKU-002").update(subcategory="")
        self.load(day_row(), seed="x")
        MarketRankingEntry.objects.filter(period_end="2026-12-18").update(subcategory="")
        command = {"action": "backfill_ranking_subcategories", "startDate": "2026-09-01", "endDate": "2026-12-31"}
        preview = execute_master_command(command, PRINCIPAL)
        self.assertEqual((preview["dryRun"], preview["fillable"], preview["filled"], self.entry().subcategory), (True, 1, 0, ""))
        done = execute_master_command({**command, "dryRun": False}, PRINCIPAL)
        self.assertEqual((done["filled"], done["nextAfterId"], self.entry().subcategory), (1, None, "商用直饮机"))
        self.assertEqual(execute_master_command({"action": "revert_subcategory_backfill", "auditId": done["auditId"]}, PRINCIPAL)["reverted"], 1)
        self.assertEqual((self.entry().subcategory, self.entry("2026-10-01").subcategory), ("", "商用直饮机"))


class ReviewPlanningAndCleanupTests(PlanningFixtures, TestCase):
    def review(self, ident, row, *, price_type="明确无标价", segment="A", status="review_pending", month=None, **values):
        job = MarketAnnotationJob.objects.create(id="job-" + ident, category=self.prompt.category, prompt_version_id=self.prompt.id,
            executor="cloud", model_id="synthetic-model", status="review_ready", created_by=PRINCIPAL.email)
        return MarketAnnotationItem.objects.create(id=ident, job_id=job.id, category=row.category, scope=row.scope,
            ranking_dimension=row.ranking_dimension, sku_code=row.sku_code, month=month or row.period_end[:7],
            image_content_sha256="a" * 64, status=status, ai_segment=segment, reviewed_segment=segment,
            ai_price_type=price_type, reviewed_price_type=price_type, ai_reason="r", ai_confidence_bps=9500, **values)

    def test_open_review_is_not_copied_again(self):
        row = self.candidate()
        item = self.review("open", row, price_type="无法判断")
        self.assertEqual(self.plan([row]), [])
        MarketAnnotationItem.objects.filter(id=item.id).update(status="superseded")
        self.assertEqual(len(self.plan([row])), 1)

    def test_new_month_of_a_settled_image_gets_no_review_but_still_shows_its_result(self):
        row = self.candidate()
        self.review("done", row, month="2026-08", status="committed")
        job = annotations._create_job(self.payload, PRINCIPAL)
        self.assertEqual(job["totalCount"], 0)
        self.assertEqual(MarketPriceSnapshot.objects.get(month="2026-09").ai_price_type, "明确无标价")

    def test_unclear_price_comes_back_until_a_person_saw_it_and_official_price_always(self):
        row = self.candidate()
        self.history(row)
        item = self.review("unclear", row, month="2026-08", price_type="无法判断")
        self.assertEqual(len(self.plan([row])), 1)
        MarketAnnotationItem.objects.filter(id=item.id).update(status="approved", reviewed_by=PRINCIPAL.email)
        self.assertEqual(self.plan([row]), [])
        MarketAnnotationItem.objects.filter(id=item.id).update(reviewed_price_type="到手价", reviewed_image_price_cents=100)
        self.assertEqual(len(self.plan([row])), 1)

    def test_hide_keeps_the_human_edit_and_restore_returns_every_review(self):
        row = self.candidate()
        self.review("edited", row, reviewed_by=PRINCIPAL.email, reviewed_at=timezone.now())
        self.review("copy-1", row)
        self.review("copy-2", row)
        self.review("other-month", row, month="2026-08")
        command = {"action": "hide_duplicate_reviews", "category": self.prompt.category}
        preview = annotations.execute_annotation_command(command, PRINCIPAL)
        self.assertEqual((preview["duplicates"], preview["kept"], preview["keptHumanEdited"], preview["hiddenHumanEdited"]), (2, 2, 1, 0))
        done = annotations.execute_annotation_command({**command, "dryRun": False}, PRINCIPAL)
        self.assertEqual((done["hidden"], done["remaining"]), (2, 0))
        self.assertEqual(set(MarketAnnotationItem.objects.filter(status="review_pending").values_list("id", flat=True)), {"edited", "other-month"})
        self.assertEqual(MarketAnnotationJob.objects.get(id="job-copy-1").total_count, 0)
        MarketAnnotationJob.objects.filter(id="job-copy-1").update(status="committed")
        back = annotations.execute_annotation_command({"action": "restore_hidden_reviews", "category": self.prompt.category, "runId": done["runId"]}, PRINCIPAL)
        self.assertEqual((back["restored"], back["remaining"]), (2, 0))
        self.assertEqual(MarketAnnotationItem.objects.filter(status="review_pending").count(), 4)
        self.assertEqual(MarketAnnotationJob.objects.get(id="job-copy-1").status, "review_ready")

    def reject(self, item, scope="classification"):
        item.refresh_from_db()
        return annotations.execute_annotation_command({"action": "reject_reviews", "scope": scope,
            "items": [{"id": item.id, "version": item.version}]}, PRINCIPAL)

    def test_rejection_reopens_a_known_image_and_drops_a_committed_classification(self):
        row = self.candidate()
        self.history(row)  # committed as A
        MarketSkuAnnotation.objects.create(id="formal", category=row.category, scope=row.scope, ranking_dimension="SKU",
            sku_code=row.sku_code, image_content_sha256="a" * 64, segment="A", reviewed_by=PRINCIPAL.email, reviewed_at=timezone.now())
        wrong, copy = self.review("wrong", row, price_type="到手价"), self.review("copy", row, price_type="到手价")
        self.assertEqual(self.reject(wrong)["closedCopies"], 1)
        copy.refresh_from_db()
        self.assertEqual(copy.status, "superseded")
        planned = self.plan([row])[0]
        self.assertEqual((planned.status, planned.reviewed_segment, planned.reviewed_by), ("queued", "", ""))
        selected = annotations.execute_annotation_command({"action": "select_filtered", "aggregateJobs": True,
            "categories": [self.prompt.category], "selected": True}, PRINCIPAL)
        self.assertEqual(selected["changed"], 0)
        # The new result waits for review and ends the rejection, although it differs from the formal A.
        self.review("again", row, segment="B", price_type="到手价", reviewed_image_price_cents=100)
        self.assertEqual(self.plan([row]), [])
        MarketSkuAnnotation.objects.filter(id="formal").update(updated_at=timezone.now())
        self.assertEqual([item.reviewed_segment for item in self.plan([row])], ["A"])

    def test_price_rejection_keeps_the_classification(self):
        row = self.candidate()
        item = self.review("price", row, price_type="到手价", reviewed_image_price_cents=100)
        self.reject(item, "price")
        planned = self.plan([row])[0]
        self.assertEqual((planned.status, planned.reviewed_segment), ("queued", "A"))

    def test_activation_refuses_another_categorys_or_truncated_prompt_but_allows_rollback(self):
        def create(body):
            return annotations.execute_annotation_command({"action": "create_prompt", "category": self.prompt.category,
                "segments": ["A", "B"], "promptBody": body}, PRINCIPAL)
        bad = create("{segments}\n- 普通开水器：甲\n- 数显开水器：乙\n- 开水桶：丙\nA、B\n例如“")
        self.assertEqual(len(bad["issues"]), 3)
        with self.assertRaises(MarketApiError):
            annotations.execute_annotation_command({"action": "activate_prompt", "promptId": bad["id"]}, PRINCIPAL)
        good = create("1. A：甲。\n2. B：乙。")
        self.assertEqual(good["issues"], [])
        annotations.execute_annotation_command({"action": "activate_prompt", "promptId": good["id"], "explicitOverride": True, "reason": "管理员确认启用"}, PRINCIPAL)
        annotations.execute_annotation_command({"action": "rollback_prompt", "promptId": self.prompt.id}, PRINCIPAL)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.status, "active")

    def test_the_reviewed_prompts_pass_the_activation_check(self):
        for prompt in json.loads((Path(__file__).resolve().parents[3] / "docs/market-prompt-rules-20261220/prompts.json").read_text("utf-8")):
            self.assertEqual(prompt_issues(prompt["promptBody"], prompt["segments"]), [], prompt["category"])

    def test_queues_never_overlap_and_leave_settled_rows_out(self):
        row = self.candidate()
        expected = {
            "price": dict(price_type="到手价", reviewed_image_price_cents=100, reviewed_by="model_same_image_price"),
            "classification": dict(price_type="明确无标价"),
            "doubt": dict(price_type="无法判断", reviewed_by="model_same_image_price"),
            "settled": dict(price_type="起售价", reviewed_by="model_same_image_price"),
            "unsure": dict(price_type="到手价", reviewed_image_price_cents=100),
        }
        for month, (ident, values) in enumerate(expected.items(), 1):
            self.review(ident, row, month=f"2026-0{month}", **values)
        MarketAnnotationItem.objects.filter(id="unsure").update(ai_confidence_bps=6000)
        listed = {queue: {item["id"] for item in annotations._review({"aggregateJobs": True, "reviewQueue": queue})["items"]}
                  for queue in ("price", "classification", "doubt")}
        self.assertEqual(listed, {"price": {"price"}, "classification": {"classification"}, "doubt": {"doubt", "unsure"}})
        counts = annotations._review_selection_counts({"aggregateJobs": True, "reviewQueue": "price"})["queues"]
        self.assertEqual(counts, {"price": 1, "classification": 1, "doubt": 2})
        # Saving a doubtful price sends it to the price list.
        MarketAnnotationItem.objects.filter(id="unsure").update(reviewed_by=PRINCIPAL.email)
        self.assertEqual(annotations._review_selection_counts({"aggregateJobs": True})["queues"]["price"], 2)
        self.assertEqual(annotations._review({"aggregateJobs": True, "priceTypes": ["起售价"], "itemQuery": row.sku_code})["itemPagination"]["total"], 1)

    def test_commit_uses_the_edited_price_type_and_closes_older_copies(self):
        row = self.candidate()
        item, copy = self.review("kept", row), self.review("older", row, segment="B")
        annotations.execute_annotation_command({"action": "review", "jobId": item.job_id, "updates": [{"id": item.id, "version": 0,
            "segment": "A", "imagePriceCents": 129900, "priceType": "到手价", "selected": True}]}, PRINCIPAL)
        done = annotations.execute_annotation_command({"action": "commit_selected", "aggregateJobs": True,
            "categories": [self.prompt.category], "idempotencyKey": "k"}, PRINCIPAL)
        self.assertEqual(done["committed"], 1)
        self.assertEqual(MarketPriceSnapshot.objects.get().confirmed_market_price_cents, 129900)
        copy.refresh_from_db()
        self.assertEqual(copy.status, "superseded")
