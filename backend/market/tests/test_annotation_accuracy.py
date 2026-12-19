from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase

from market import annotations, annotation_validation
from market.admin import execute_master_command
from market.errors import MarketApiError
from market.models import (MarketAnnotationItem, MarketAnnotationJob, MarketAnnotationPromptVersion, MarketAnnotationValidationSample,
    MarketMasterAuditLog, MarketRankingEntry, MarketSkuAnnotation, MarketSubcategoryTaxonomy)
from market.test_annotation_planning_round2 import PRINCIPAL, PlanningFixtures


def run(action, **values):
    return annotations.execute_annotation_command({"action": action, **values}, PRINCIPAL)


class AccuracyTests(PlanningFixtures, TestCase):
    def setUp(self):
        super().setUp()
        MarketSubcategoryTaxonomy.objects.create(id="taxonomy-other", category=self.prompt.category, subcategory="其他")
        MarketAnnotationPromptVersion.objects.filter(id=self.prompt.id).update(segments_json=["A", "B", "其他"])
        self.prompt.refresh_from_db()
        patcher = patch.object(annotation_validation, "MINIMUM_SAMPLES", 10)
        patcher.start()
        self.addCleanup(patcher.stop)

    def item(self, ident, sku, *, segment="A", job="labels", image=None, **values):
        MarketAnnotationJob.objects.get_or_create(id=job, defaults=dict(category=self.prompt.category, prompt_version_id=self.prompt.id,
            executor="cloud", model_id="m", status="running", created_by=PRINCIPAL.email))
        return MarketAnnotationItem.objects.create(id=ident, job_id=job, category=self.prompt.category, scope="全部", sku_code=sku,
            ranking_dimension="SKU", month="2026-09", image_content_sha256=image or f"{ident}".encode().hex().ljust(64, "0")[:64],
            product_name=f"title {ident}", source_image_url=f"https://img10.360buyimg.com/{ident}.jpg", status="review_pending", ai_segment=segment,
            ai_confidence_bps=9500, ai_price_type="明确无标价", ai_reason="r", **values)

    def label(self, count=10):
        for index in range(count):
            self.item(f"s{index}", f"s{index}", segment="A" if index % 2 else "B")
        view = annotation_validation.validation_samples({"category": self.prompt.category})
        self.assertEqual((view["usable"], len(view["proposals"])), (0, count))
        self.assertNotIn("segment", str(view["proposals"]).lower())
        run("save_validation_samples", category=self.prompt.category, samples=[{"itemId": row["itemId"], "segment": "A"} for row in view["proposals"]])

    def validate(self, wrong=0, failed=0, prompt=None):
        created = run("create_validation", promptId=(prompt or self.prompt).id, modelId="m")
        for index in range(10):
            claim = run("claim_validation", runId=created["id"])
            task = claim["task"]
            self.assertNotIn("goldSegment", task)
            report = {"error": "坏图"} if index < failed else {"segment": "B" if index < failed + wrong else "A", "confidenceBps": 9000}
            last = run("complete_validation", runId=created["id"], resultId=task["resultId"], token=task["token"], **report)
        return created["id"], last

    def test_samples_run_and_activation_gate(self):
        with self.assertRaisesMessage(MarketApiError, "至少需要 10 条"):
            run("create_validation", promptId=self.prompt.id, modelId="m")
        self.label()
        draft = run("create_prompt", category=self.prompt.category, segments=["A", "B", "其他"], promptBody="1. A：甲。\n2. B：乙。\n3. 其他：丙。")
        draft = MarketAnnotationPromptVersion.objects.get(id=draft["id"])
        for values in ({}, {"explicitOverride": True, "reason": "短"}):
            with self.assertRaises(MarketApiError):
                run("activate_prompt", promptId=draft.id, **values)
        _, last = self.validate(wrong=3, prompt=draft)
        self.assertEqual((last["done"], last["run"]["metrics"]["accuracyBps"], last["run"]["gate"]["passed"]), (True, 7000, False))
        with self.assertRaises(MarketApiError):
            run("activate_prompt", promptId=draft.id)
        self.validate(wrong=1, prompt=draft)
        run("activate_prompt", promptId=draft.id)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "active")

    def test_rate_limit_keeps_the_sample_and_a_stale_token_is_refused(self):
        self.label()
        created = run("create_validation", promptId=self.prompt.id, modelId="m")
        task = run("claim_validation", runId=created["id"])["task"]
        report = dict(runId=created["id"], resultId=task["resultId"], token=task["token"])
        self.assertFalse(run("complete_validation", **report, error="限流", rateLimited=True)["done"])
        with self.assertRaises(MarketApiError):
            run("complete_validation", **report, segment="A")
        self.assertTrue(run("create_validation", promptId=self.prompt.id, modelId="m")["reused"])

    def ranked(self, sku, subcategory=""):
        return MarketRankingEntry.objects.create(natural_key="nk" + sku, category=self.prompt.category, scope="全部", ranking_dimension="SKU",
            sku_code=sku, period_start="2026-09-01", period_end="2026-09-01", source_row_number=1, last_import_batch_id="b", rank=1, subcategory=subcategory)

    def settle(self, job="work"):
        annotations._refresh_job(job)
        self.assertEqual(MarketAnnotationJob.objects.get(id=job).status, "review_ready")

    def test_auto_classification_needs_ninety_percent_and_only_fills_sure_blanks(self):
        self.label()
        self.validate(wrong=2)
        with self.assertRaisesMessage(MarketApiError, "90%"):
            run("set_auto_classification", category=self.prompt.category, enabled=True)
        self.validate(wrong=1)
        self.assertTrue(run("set_auto_classification", category=self.prompt.category, enabled=True)["effective"])
        rows = {name: self.ranked(name, "B" if name == "known" else "") for name in ("sure", "unsure", "other", "known", "rejected")}
        self.item("i-sure", "sure", job="work")
        unsure = self.item("i-unsure", "unsure", job="work")
        MarketAnnotationItem.objects.filter(id=unsure.id).update(ai_confidence_bps=8000)
        self.item("i-other", "other", job="work", segment="其他")
        self.item("i-known", "known", job="work")
        again = self.item("i-rejected", "rejected", job="work")
        self.item("old", "rejected", job="labels", image=again.image_content_sha256)
        MarketAnnotationItem.objects.filter(id="old").update(status="rejected")
        self.settle()
        values = {name: MarketRankingEntry.objects.get(id=row.id).subcategory for name, row in rows.items()}
        self.assertEqual(values, {"sure": "A", "unsure": "", "other": "", "known": "B", "rejected": ""})
        self.assertFalse(MarketSkuAnnotation.objects.exists())
        queue = {item["id"] for item in annotations._review({"aggregateJobs": True, "reviewQueue": "classification", "itemPageSize": 100})["items"]}
        self.assertEqual({ident for ident in queue if ident.startswith("i-")}, {"i-known", "i-rejected"})
        # Rejecting it withdraws the automatic value; the write itself can also be reverted as a whole.
        item = MarketAnnotationItem.objects.get(id="i-sure")
        run("reject_reviews", scope="classification", items=[{"id": item.id, "version": item.version}])
        self.assertEqual(MarketRankingEntry.objects.get(id=rows["sure"].id).subcategory, "")
        audit = MarketMasterAuditLog.objects.get(action="auto_classify_market_skus")
        self.assertEqual(execute_master_command({"action": "revert_subcategory_backfill", "auditId": str(audit.id)}, PRINCIPAL)["reverted"], 0)

    def test_auto_classification_stops_when_the_prompt_changes(self):
        self.label()
        self.validate()
        run("set_auto_classification", category=self.prompt.category, enabled=True)
        other = MarketAnnotationPromptVersion.objects.create(id="next", category=self.prompt.category, version=2, source="manual",
            status="draft", segments_json=["A", "B", "其他"], prompt_body="A B 其他", created_by=PRINCIPAL.email)
        run("activate_prompt", promptId=other.id, explicitOverride=True, reason="管理员确认启用")
        row = self.ranked("sku")
        self.item("i", "sku", job="work")
        MarketAnnotationJob.objects.filter(id="work").update(prompt_version_id=other.id)
        self.settle()
        self.assertEqual(MarketRankingEntry.objects.get(id=row.id).subcategory, "")
        self.assertFalse(annotations.auto_classification_rules()[0]["effective"])
