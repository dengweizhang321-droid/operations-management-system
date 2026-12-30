"""Tests for M2: trial pause-today, per-source backfill decoupling, alert_digest,
daily gap reconciliation, and 00:10 Jackyun cross-table link check.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.management import call_command
from django.db.models import F
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone as django_timezone

from erp_reference.models import ErpComboItem, ErpProductCostHistory, ErpProductMaster
from inventory.models import InventoryStockLine
from netshop.models import NetshopDataRevision, NetshopImportBatch, NetshopRow
from sales.models import SalesImportBatch, SalesOrderLine
from sales.tests.factories import TEST_SECRET, signed_headers
from workflow import alert_digest, autoimport, autoimport_daily_gap, autoimport_views
from workflow.automation_models import AutomationLogicalRun, AutomationModuleResult
from workflow.errors import WorkflowApiError

BEIJING = ZoneInfo("Asia/Shanghai")


def _bump_netshop_revision(seed: str) -> None:
    NetshopDataRevision.objects.get_or_create(
        domain="netshop",
        defaults={"revision": 0, "source_digest": "0" * 64},
    )
    NetshopDataRevision.objects.filter(domain="netshop").update(
        revision=F("revision") + 1,
        source_digest=hashlib.sha256(f"{seed}:{uuid4().hex}".encode("utf-8")).hexdigest(),
    )

TRIAL_PRODUCTS_RULE = {
    "ruleKey": "jd-products-equipment-daily",
    "chain": "jd_products",
    "accountKey": "jd-yiyong-director",
    "browserGroup": "jd",
    "sources": ["product_master", "sku_daily", "spu_daily"],
    "schedule": {"kind": "daily", "at": "10:00"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
    "trial": True,
}
NON_TRIAL_MARKET_RULE = {
    "ruleKey": "jd-market-ranking-daily",
    "chain": "jd_market",
    "accountKey": "jd-cuizhiwang-dengweizhang",
    "browserGroup": "jd",
    "sources": ["commercial_water_purifier"],
    "schedule": {"kind": "daily", "at": "10:30"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
    "enabled": True,
    "trial": False,
}
DISABLED_RULE = {
    "ruleKey": "tmall-warehouse-daily",
    "chain": "tmall_warehouse",
    "accountKey": "tmall-warehouse",
    "browserGroup": "warehouse",
    "sources": ["warehouse_inventory"],
    "schedule": {"kind": "daily", "at": "08:20"},
    "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 1},
    "enabled": False,
}


def _beijing(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BEIJING)


@contextmanager
def _frozen_beijing(instant: datetime):
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz else instant

    with patch("workflow.autoimport.datetime", _FrozenDatetime), patch.object(
        django_timezone, "now", return_value=instant
    ):
        yield


@contextmanager
def _isolated_rules_and_states(rules: list[dict[str, object]]):
    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        rules_path = root / "autoimport_rules.json"
        rules_path.write_text(json.dumps({"rules": rules}), encoding="utf-8")
        trial_state = root / "trial_state.json"
        gap_state = root / "gap_state.json"
        link_state = root / "link_state.json"
        config_dir = root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "jd-store-accounts.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "stores": [
                        {
                            "storeKey": "jd-yiyong-director",
                            "shopName": "志高商用设备旗舰店",
                            "enabled": True,
                        },
                        {
                            "storeKey": "jd-chudian-weizhang",
                            "shopName": "志高商用厨电旗舰店",
                            "enabled": True,
                            "promotionStatus": "not_applicable",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        (config_dir / "tmall-store-accounts.json").write_text(
            json.dumps({"version": 1, "stores": []}),
            encoding="utf-8",
        )
        (config_dir / "jd-self-operated-accounts.json").write_text(
            json.dumps({"version": 1, "accounts": []}),
            encoding="utf-8",
        )
        (config_dir / "jd-market-ranking-daily.json").write_text(
            json.dumps(
                {
                    "version": 4,
                    "categories": [
                        {"key": "commercial-water-purifier", "systemCategory": "商用净水设备"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        with patch("workflow.autoimport._rules_path", return_value=rules_path), patch(
            "workflow.autoimport._trial_state_path", return_value=trial_state
        ), patch("workflow.autoimport_daily_gap._gap_state_path", return_value=gap_state), patch(
            "workflow.autoimport_daily_gap._link_state_path", return_value=link_state
        ), patch("workflow.autoimport_daily_gap._config_dir", return_value=config_dir):
            yield root


class TrialRulePauseTests(TestCase):
    def test_pause_trial_today_blocks_today_and_resumes_tomorrow(self):
        rules = [TRIAL_PRODUCTS_RULE, NON_TRIAL_MARKET_RULE]
        with _isolated_rules_and_states(rules):
            # Before schedule time, operator pauses trial rule for 2026-12-23
            with _frozen_beijing(_beijing(2026, 12, 23, 9, 0)):
                res = autoimport.pause_trial_today("jd-products-equipment-daily")
                self.assertTrue(res["paused"])
                self.assertEqual(res["planDate"], "2026-12-23")
                self.assertEqual(res["trialPausedRules"], ["jd-products-equipment-daily"])
                state = autoimport.get_trial_state()
                self.assertEqual(state["trialRuleKeys"], ["jd-products-equipment-daily"])
                self.assertEqual(state["trialPausedRules"], ["jd-products-equipment-daily"])

            # At 10:30, trial rule is skipped while non-trial rule is claimed normally
            with _frozen_beijing(_beijing(2026, 12, 23, 10, 30)):
                claimed = autoimport.tick_and_claim("helper-5791")
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["ruleKey"], "jd-market-ranking-daily")
                autoimport.report_final(
                    claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"}
                )
                self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
                self.assertFalse(
                    AutomationLogicalRun.objects.filter(
                        chain_key="jd_products", plan_date=date(2026, 12, 23)
                    ).exists()
                )

            # Next Beijing date 2026-12-24: trial rule automatically resumes
            with _frozen_beijing(_beijing(2026, 12, 24, 10, 0)):
                next_state = autoimport.get_trial_state()
                self.assertEqual(next_state["trialPausedRules"], [])
                resumed_claim = autoimport.tick_and_claim("helper-5791")
                self.assertIsNotNone(resumed_claim)
                self.assertEqual(resumed_claim["ruleKey"], "jd-products-equipment-daily")

    def test_pause_trial_today_stops_existing_pending_and_partial_runs(self):
        with _isolated_rules_and_states([TRIAL_PRODUCTS_RULE]):
            with _frozen_beijing(_beijing(2026, 12, 23, 10, 0)):
                claimed = autoimport.tick_and_claim("helper-5791")
                autoimport.report_source(
                    claimed["logicalRunId"],
                    claimed["attemptId"],
                    {"kind": "source", "source": "product_master", "status": "imported", "stage": "ok"},
                )
                autoimport.report_source(
                    claimed["logicalRunId"],
                    claimed["attemptId"],
                    {
                        "kind": "source",
                        "source": "sku_daily",
                        "status": "failed",
                        "stage": "err",
                        "historyMissingDates": [],
                    },
                )
                autoimport.report_source(
                    claimed["logicalRunId"],
                    claimed["attemptId"],
                    {
                        "kind": "source",
                        "source": "spu_daily",
                        "status": "imported",
                        "stage": "ok",
                        "historyMissingDates": ["2026-12-10"],
                    },
                )
                autoimport.report_final(
                    claimed["logicalRunId"], claimed["attemptId"], {"kind": "final", "outcome": "finished"}
                )
                # Now pause trial for today: partial run is marked failed/TRIAL_PAUSED_TODAY and no backfill or retry occurs
                autoimport.pause_trial_today("jd-products-equipment-daily")

            run = AutomationLogicalRun.objects.get(logical_run_id=claimed["logicalRunId"])
            self.assertEqual(run.overall_status, "finished")
            self.assertEqual(run.plan_summary["finalOutcome"], "partial")
            self.assertTrue(run.plan_summary.get("trialPausedToday"))

            with _frozen_beijing(_beijing(2026, 12, 23, 12, 0)):
                self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
                self.assertFalse(AutomationLogicalRun.objects.filter(trigger_source="backfill").exists())

    def test_pause_trial_today_rejects_non_trial_and_unknown_rules(self):
        with _isolated_rules_and_states([TRIAL_PRODUCTS_RULE, NON_TRIAL_MARKET_RULE]):
            with self.assertRaises(WorkflowApiError) as err1:
                autoimport.pause_trial_today("jd-market-ranking-daily")
            self.assertEqual(err1.exception.status, 409)
            with self.assertRaises(WorkflowApiError) as err2:
                autoimport.pause_trial_today("missing-rule-key")
            self.assertEqual(err2.exception.status, 404)

    def test_pause_trial_today_and_trial_state_views(self):
        factory = RequestFactory()
        env = patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET})
        with env, override_settings(
            DJANGO_PROCESS_ROLE="development", DJANGO_EXPECT_READ_ONLY=False
        ), _isolated_rules_and_states([TRIAL_PRODUCTS_RULE]), _frozen_beijing(_beijing(2026, 12, 23, 9, 30)):
            route_get = "/api/workflow/autoimport/trial-state"
            req_get = factory.get(route_get, headers=signed_headers(route_get, role="viewer"))
            resp_get = autoimport_views.trial_state(req_get)
            self.assertEqual(resp_get.status_code, 200)
            body_get = json.loads(resp_get.content)
            self.assertEqual(body_get["trialRuleKeys"], ["jd-products-equipment-daily"])
            self.assertEqual(body_get["trialPausedRules"], [])

            route_post = "/api/workflow/autoimport/pause-trial-today"
            payload = {"ruleKey": "jd-products-equipment-daily"}
            # Viewer is forbidden
            req_viewer = factory.post(
                route_post,
                data=json.dumps(payload),
                content_type="application/json",
                headers=signed_headers(route_post, method="POST", body=json.dumps(payload), role="viewer"),
            )
            self.assertEqual(autoimport_views.pause_trial_today(req_viewer).status_code, 403)

            # Operator succeeds & idempotent replay works
            headers = signed_headers(
                route_post,
                method="POST",
                body=json.dumps(payload),
                role="operator",
                request_id="req-pause-trial-1",
            )
            req_op = factory.post(route_post, data=json.dumps(payload), content_type="application/json", headers=headers)
            resp_op = autoimport_views.pause_trial_today(req_op)
            self.assertEqual(resp_op.status_code, 200)
            self.assertEqual(json.loads(resp_op.content)["trialPausedRules"], ["jd-products-equipment-daily"])

            req_replay = factory.post(route_post, data=json.dumps(payload), content_type="application/json", headers=headers)
            resp_replay = autoimport_views.pause_trial_today(req_replay)
            self.assertEqual(resp_replay.status_code, 200)
            self.assertEqual(resp_replay["X-Teruisi-Write-Replay"], "1")


class PerSourceBackfillDecouplingTests(TestCase):
    def test_partial_retry_adds_newly_succeeded_source_gap_into_pending_backfill(self):
        with _isolated_rules_and_states([TRIAL_PRODUCTS_RULE]):
            with _frozen_beijing(_beijing(2026, 12, 23, 10, 0)):
                first = autoimport.tick_and_claim("helper-5791")
                autoimport.report_source(
                    first["logicalRunId"],
                    first["attemptId"],
                    {"kind": "source", "source": "product_master", "status": "imported", "stage": "ok"},
                )
                autoimport.report_source(
                    first["logicalRunId"],
                    first["attemptId"],
                    {
                        "kind": "source",
                        "source": "sku_daily",
                        "status": "imported",
                        "stage": "ok",
                        "historyMissingDates": ["2026-12-10"],
                    },
                )
                autoimport.report_source(
                    first["logicalRunId"],
                    first["attemptId"],
                    {
                        "kind": "source",
                        "source": "spu_daily",
                        "status": "failed",
                        "stage": "err",
                        "errorClass": "TEMP_TIMEOUT",
                    },
                )
                autoimport.report_final(
                    first["logicalRunId"], first["attemptId"], {"kind": "final", "outcome": "finished"}
                )

            # 10:05 creates backfill with only sku_daily (not yet claimable due to 60m delay)
            with _frozen_beijing(_beijing(2026, 12, 23, 10, 5)):
                self.assertIsNone(autoimport.tick_and_claim("helper-5791"))
                backfill = AutomationLogicalRun.objects.get(trigger_source="backfill")
                self.assertEqual(backfill.plan_summary["sources"], ["sku_daily"])

            # 11:01 daily retry runs first (priority over backfill) and spu_daily succeeds with its own gap!
            with _frozen_beijing(_beijing(2026, 12, 23, 11, 1)):
                retry = autoimport.tick_and_claim("helper-5791")
                self.assertEqual(retry["scope"], "daily")
                self.assertEqual(retry["sources"], ["spu_daily"])
                autoimport.report_source(
                    retry["logicalRunId"],
                    retry["attemptId"],
                    {
                        "kind": "source",
                        "source": "spu_daily",
                        "status": "imported",
                        "stage": "ok",
                        "historyMissingDates": ["2026-12-09"],
                    },
                )
                autoimport.report_final(
                    retry["logicalRunId"], retry["attemptId"], {"kind": "final", "outcome": "finished"}
                )

            # 11:06 backfill claim now offers BOTH sku_daily and spu_daily
            with _frozen_beijing(_beijing(2026, 12, 23, 11, 6)):
                backfill_claim = autoimport.tick_and_claim("helper-5791")
                self.assertIsNotNone(backfill_claim)
                self.assertEqual(backfill_claim["scope"], "history")
                self.assertEqual(backfill_claim["sources"], ["sku_daily", "spu_daily"])


class AlertDigestTests(SimpleTestCase):
    def test_render_grouped_digest_enforces_char_byte_and_group_limits(self):
        long_items = [f"条目 {i}: " + ("中文内容测试" * 30) for i in range(50)]
        text = alert_digest.render_grouped_digest(
            "【测试摘要】",
            [("异常组", [("缺失", long_items), ("未出数", long_items)])],
            per_group_limit=20,
            max_chars=3500,
            max_bytes=10240,
            overflow_hint="还有 {omitted} 条未展开",
        )
        self.assertLessEqual(len(text), 3500)
        self.assertLessEqual(len(text.encode("utf-8")), 10240)
        self.assertIn("另有", text)
        self.assertIn("未展开", text)

    def test_render_grouped_digest_handles_huge_header_without_exceeding_limits(self):
        huge_header = "超长标题" * 2000
        text = alert_digest.render_grouped_digest(
            huge_header,
            [("S", [("G", ["a", "b"])])],
            max_chars=500,
            max_bytes=1200,
        )
        self.assertLessEqual(len(text), 500)
        self.assertLessEqual(len(text.encode("utf-8")), 1200)


class DailyGapReconcileTests(TestCase):
    def tearDown(self):
        NetshopImportBatch.objects.all().delete()
        _bump_netshop_revision("daily-gap-teardown")
        super().tearDown()

    def test_distinguishes_ok_disabled_not_applicable_not_published_and_missing_with_dedup(self):
        rules = [TRIAL_PRODUCTS_RULE, NON_TRIAL_MARKET_RULE, DISABLED_RULE]
        check_day = date(2026, 12, 23)
        data_day = date(2026, 12, 22)
        now = _beijing(2026, 12, 23, 12, 30)

        with _isolated_rules_and_states(rules):
            # Import product_master + sku_daily for 2026-12-22; leave spu_daily as not_ready; market missing
            NetshopImportBatch.objects.create(
                id="b-pm",
                source="jd_product_master",
                dataset="product_master",
                platform="京东",
                shop_name="志高商用设备旗舰店",
                file_name="pm.xlsx",
                file_size_bytes=100,
                file_hash="1" * 64,
                raw_file_hash="1" * 64,
                content_hash="1" * 64,
                scope_key="s1",
                status="completed",
                row_count=10,
                snapshot_date="2026-12-23",
                created_at="2026-12-23T02:00:00Z",
                completed_at="2026-12-23T02:01:00Z",
            )
            NetshopImportBatch.objects.create(
                id="b-sku",
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name="志高商用设备旗舰店",
                file_name="sku.xlsx",
                file_size_bytes=100,
                file_hash="2" * 64,
                raw_file_hash="2" * 64,
                content_hash="2" * 64,
                scope_key="s2",
                status="completed",
                row_count=10,
                date_min="2026-12-22",
                date_max="2026-12-22",
                created_at="2026-12-23T02:00:00Z",
                completed_at="2026-12-23T02:01:00Z",
            )
            _bump_netshop_revision("daily-gap-setup")
            run = AutomationLogicalRun.objects.create(
                chain_key="jd_products",
                subject_key="jd-yiyong-director",
                plan_date=check_day,
                trigger_source="schedule",
                overall_status="finished",
                plan_summary={"ruleKey": "jd-products-equipment-daily", "finalOutcome": "partial"},
            )
            AutomationModuleResult.objects.create(
                logical_run=run,
                module_key="jd_products.spu_daily",
                subject_key="jd-yiyong-director",
                dataset="spu_daily",
                date_range="2026-12-23",
                evidence_source="not_ready",
            )

            first = autoimport_daily_gap.run_daily_gap_reconcile(check_day, now=now)
            self.assertEqual(first["status"], "gaps_found")
            self.assertTrue(first["shouldNotify"])
            self.assertEqual(first["counts"]["ok"], 2)
            self.assertEqual(first["counts"]["sourceNotPublished"], 1)
            self.assertEqual(first["counts"]["missing"], 1)
            self.assertEqual(first["counts"]["disabled"], 1)
            self.assertEqual(first["counts"]["notApplicable"], 1)
            self.assertLessEqual(len(first["digestText"]), 3500)
            self.assertLessEqual(len(first["digestText"].encode("utf-8")), 10240)

            # Second run with unchanged gaps is deduplicated by gap_digest
            second = autoimport_daily_gap.run_daily_gap_reconcile(check_day, now=now)
            self.assertEqual(second["status"], "deduplicated")
            self.assertFalse(second["shouldNotify"])
            self.assertEqual(second["gapDigest"], first["gapDigest"])


class DailyCheckIncompleteTests(TestCase):
    """An unfinished check must say so instead of "nothing is missing", and record nothing."""

    def _run(self, rules, *, rules_text=None):
        with _isolated_rules_and_states(rules):
            if rules_text is not None:
                autoimport._rules_path().write_text(rules_text, encoding="utf-8")
            result = autoimport_daily_gap.run_daily_gap_reconcile(
                date(2026, 12, 23), now=_beijing(2026, 12, 23, 12, 30)
            )
            recorded = autoimport_daily_gap._gap_state_path().exists()
        self.assertEqual(result["status"], "check_incomplete")
        self.assertFalse(result["shouldNotify"])
        self.assertFalse(recorded)
        self.assertNotIn("没有缺的", result["dailyText"])
        return result["dailyText"]

    def test_unreadable_rules_file(self):
        text = self._run([], rules_text="{")
        self.assertIn("今天的检查没能完成：取数规则读取失败。", text)

    def test_invalid_rule_is_counted_and_valid_gaps_are_still_listed(self):
        text = self._run([NON_TRIAL_MARKET_RULE, {"ruleKey": "broken"}])
        self.assertIn("今天的检查没能完成：有 1 条规则无效，没有检查。", text)
        self.assertIn("其余规则里缺 1 项", text)


class JackyunPostImportLinkCheckTests(TestCase):
    def tearDown(self):
        NetshopRow.objects.all().delete()
        _bump_netshop_revision("jackyun-link-teardown")
        super().tearDown()

    def test_detects_unmapped_codes_missing_costs_and_broken_links_and_command_runs(self):
        check_day = date(2026, 12, 23)
        now = _beijing(2026, 12, 23, 0, 10)
        with _isolated_rules_and_states([TRIAL_PRODUCTS_RULE]):
            ErpProductMaster.objects.create(
                product_code="ERP-OK",
                product_name="正常货品",
                source_row_number=1,
                last_import_batch_id="erp-1",
                created_at="2026-12-23T00:00:00Z",
                updated_at="2026-12-23T00:00:00Z",
            )
            ErpComboItem.objects.create(
                parent_code="COMBO-PARENT-MISSING",
                parent_name="未知组合",
                child_code="ERP-OK",
                child_name="正常货品",
                child_quantity_milli=1000,
                source_row_number=1,
                last_import_batch_id="combo-1",
            )
            InventoryStockLine.objects.create(
                batch_id="inv-1",
                row_key="rk1",
                source_row_number=1,
                snapshot_date=check_day,
                warehouse="广州总仓",
                product_code="ERP-OK",
                unit_cost_cents=5000,
            )
            SalesImportBatch.objects.create(
                id="sb-1",
                source="erp_sales",
                file_name="sales.xlsx",
                file_size_bytes=100,
                file_hash="3" * 64,
                sheet_name="Sheet1",
                status="completed",
                created_at="2026-12-23T00:00:00Z",
            )
            # Line 1: unmapped product_code, missing cost (0), unknown warehouse
            SalesOrderLine.objects.create(
                source_line_key="sl-bad-1",
                source_row_hash="h1",
                first_import_batch_id="sb-1",
                last_import_batch_id="sb-1",
                source_row_number=1,
                order_no="ORD-1",
                online_order_no="",
                channel="京东",
                platform="京东",
                shop_name="志高商用设备旗舰店",
                logistics_company="",
                warehouse="未知外仓",
                product_code="ERP-UNMAPPED",
                product_name="未建档货品",
                specification="",
                barcode="",
                supplier="",
                category="商用设备",
                quantity=2,
                list_unit_price_cents=10000,
                cost_amount_cents=0,
                allocated_unit_price_cents=10000,
                allocated_amount_cents=20000,
                fee_allocation_cents=0,
                gross_profit_cents=20000,
                gross_margin_bps=10000,
                untaxed_gross_profit_cents=20000,
                untaxed_gross_margin_bps=10000,
                order_time="2026-12-22 10:00:00",
                sales_time="2026-12-22 10:00:00",
                ship_time="2026-12-22 12:00:00",
                line_ship_time="2026-12-22 12:00:00",
                business_type="销售",
                created_at="2026-12-23T00:00:00Z",
                updated_at="2026-12-23T00:00:00Z",
                business_date=date(2026, 12, 22),
                platform_key="京东",
                channel_key="京东",
                shop_key="志高商用设备旗舰店",
                resolved_category="商用设备",
                order_identity="ORD-1",
                is_business_row=True,
                is_net_sales_row=True,
                is_net_quantity_row=True,
            )
            # NetshopRow: unmapped SKU & unknown shop
            NetshopRow.objects.create(
                source_row_key="nr-1",
                source_row_hash="nh1",
                first_import_batch_id="nb-1",
                last_import_batch_id="nb-1",
                source_row_number=1,
                source="jd_sku_daily",
                dataset="sku_daily",
                platform="京东",
                shop_name="不存在的野店",
                business_date="2026-12-22",
                sku_id="SKU-999",
                product_code="",
                created_at="2026-12-23T00:00:00Z",
                updated_at="2026-12-23T00:00:00Z",
            )
            _bump_netshop_revision("jackyun-link-setup")
            ErpProductCostHistory.objects.create(
                product_code="ERP-OK",
                effective_from=date(2026, 12, 1),
                unit_cost_cents=5000,
            )

            res = autoimport_daily_gap.run_jackyun_post_import_link_check(check_day, now=now)
            self.assertEqual(res["status"], "issues_found")
            self.assertTrue(res["shouldNotify"])
            self.assertGreaterEqual(res["counts"]["unmappedErpCodes"], 3)
            self.assertGreaterEqual(res["counts"]["missingProductCosts"], 1)
            self.assertGreaterEqual(res["counts"]["brokenWarehouseShopLinks"], 2)
            self.assertLessEqual(len(res["digestText"]), 3500)
            self.assertLessEqual(len(res["digestText"].encode("utf-8")), 10240)

            out = StringIO()
            call_command(
                "run_daily_ops_checks",
                "--check",
                "all",
                "--date",
                "2026-12-23",
                "--dry-run",
                stdout=out,
            )
            cmd_payload = json.loads(out.getvalue())
            self.assertIn("gap", cmd_payload)
            self.assertIn("jackyunLinks", cmd_payload)


class OpsChecksAndReportsEndpointTests(TestCase):
    def test_write_patterns_include_ops_checks_and_daily_sales_report(self):
        from workflow import urls as workflow_urls

        route_names = {getattr(pattern, "name", None) for pattern in workflow_urls.write_patterns}
        self.assertIn("workflow-ops-checks-gap", route_names)
        self.assertIn("workflow-ops-checks-jackyun-links", route_names)
        self.assertIn("workflow-reports-daily-sales", route_names)

    def test_ops_checks_and_daily_sales_endpoints_enforce_admin_hmac_and_serialize_payloads(self):
        factory = RequestFactory()
        with patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}), override_settings(
            DJANGO_PROCESS_ROLE="development", DJANGO_EXPECT_READ_ONLY=False
        ):
            body_gap = json.dumps({"date": "2026-12-23", "dryRun": True})

            # Missing HMAC signature -> 401
            unauth = factory.post("/api/workflow/ops-checks/gap", data=body_gap, content_type="application/json")
            self.assertEqual(autoimport_views.ops_checks_gap(unauth).status_code, 401)

            # Non-admin operator -> 403
            op_req = factory.post(
                "/api/workflow/ops-checks/gap",
                data=body_gap,
                content_type="application/json",
                headers=signed_headers("/api/workflow/ops-checks/gap", method="POST", body=body_gap, role="operator", request_id="ops-op-1"),
            )
            self.assertEqual(autoimport_views.ops_checks_gap(op_req).status_code, 403)

            # Unknown payload field -> 400
            bad_body = json.dumps({"unexpected": True})
            bad_req = factory.post(
                "/api/workflow/ops-checks/gap",
                data=bad_body,
                content_type="application/json",
                headers=signed_headers("/api/workflow/ops-checks/gap", method="POST", body=bad_body, role="admin", request_id="ops-bad-1"),
            )
            self.assertEqual(autoimport_views.ops_checks_gap(bad_req).status_code, 400)

            # Valid gap call + idempotent replay
            gap_headers = signed_headers("/api/workflow/ops-checks/gap", method="POST", body=body_gap, role="admin", request_id="ops-gap-1")
            with patch(
                "workflow.autoimport_daily_gap.run_daily_gap_reconcile",
                return_value={"date": "2026-12-23", "status": "ok_no_gap", "shouldNotify": False, "digestText": "ok"},
            ) as mock_gap:
                req = factory.post("/api/workflow/ops-checks/gap", data=body_gap, content_type="application/json", headers=gap_headers)
                resp = autoimport_views.ops_checks_gap(req)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(json.loads(resp.content)["status"], "ok_no_gap")
                self.assertEqual(mock_gap.call_count, 1)
                mock_gap.assert_called_once_with(check_date=date(2026, 12, 23), dry_run=True, force=False, commit_digest=False)

                replay_req = factory.post("/api/workflow/ops-checks/gap", data=body_gap, content_type="application/json", headers=gap_headers)
                replay_resp = autoimport_views.ops_checks_gap(replay_req)
                self.assertEqual(replay_resp.status_code, 200)
                self.assertEqual(replay_resp["X-Teruisi-Write-Replay"], "1")
                self.assertEqual(mock_gap.call_count, 1)

            # Two-phase ackDigest commit does not swallow alerts before delivery succeeds
            with _isolated_rules_and_states([TRIAL_PRODUCTS_RULE]):
                preview = autoimport_daily_gap.run_daily_gap_reconcile(
                    date(2026, 12, 23),
                    now=_beijing(2026, 12, 23, 12, 30),
                    dry_run=False,
                    commit_digest=False,
                )
                self.assertTrue(preview["shouldNotify"])
                self.assertFalse(preview["digestCommitted"])
                second_preview = autoimport_daily_gap.run_daily_gap_reconcile(
                    date(2026, 12, 23),
                    now=_beijing(2026, 12, 23, 12, 35),
                    dry_run=False,
                    commit_digest=False,
                )
                self.assertTrue(second_preview["shouldNotify"])
                self.assertFalse(second_preview["deduplicated"])
                ack_body = json.dumps({
                    "date": "2026-12-23",
                    "ackDigest": preview["gapDigest"],
                    "counts": preview["counts"],
                })
                ack_req = factory.post(
                    "/api/workflow/ops-checks/gap",
                    data=ack_body,
                    content_type="application/json",
                    headers=signed_headers("/api/workflow/ops-checks/gap", method="POST", body=ack_body, role="admin", request_id="ops-gap-ack-1"),
                )
                ack_resp = autoimport_views.ops_checks_gap(ack_req)
                self.assertEqual(ack_resp.status_code, 200)
                self.assertTrue(json.loads(ack_resp.content)["digestCommitted"])
                after_ack = autoimport_daily_gap.run_daily_gap_reconcile(
                    date(2026, 12, 23),
                    now=_beijing(2026, 12, 23, 12, 40),
                    dry_run=False,
                    commit_digest=True,
                )
                self.assertFalse(after_ack["shouldNotify"])
                self.assertTrue(after_ack["deduplicated"])

            # Valid jackyun-links call
            body_links = json.dumps({"date": "2026-12-23", "lookbackDays": 7, "dryRun": True})
            with patch(
                "workflow.autoimport_daily_gap.run_jackyun_post_import_link_check",
                return_value={"date": "2026-12-23", "status": "ok_no_issue", "shouldNotify": False, "issueCount": 0},
            ) as mock_links:
                req = factory.post(
                    "/api/workflow/ops-checks/jackyun-links",
                    data=body_links,
                    content_type="application/json",
                    headers=signed_headers("/api/workflow/ops-checks/jackyun-links", method="POST", body=body_links, role="admin", request_id="ops-lnk-1"),
                )
                resp = autoimport_views.ops_checks_jackyun_links(req)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(json.loads(resp.content)["status"], "ok_no_issue")
                mock_links.assert_called_once_with(check_date=date(2026, 12, 23), lookback_days=7, dry_run=True, force=False, commit_digest=False)

            # Valid daily-sales call encodes png bytes into pngBase64
            body_sales = json.dumps({"date": "2026-12-22", "dryRun": True})
            with patch(
                "workflow.daily_sales_report.run_daily_sales_report",
                return_value={
                    "status": "dry_run_ok",
                    "sent": False,
                    "date": "2026-12-22",
                    "bytes": 8,
                    "pixelWidth": 100,
                    "pixelHeight": 50,
                    "outputPath": None,
                    "completeness": {"complete": True},
                    "missingSources": [],
                    "readiness": {"action": "send"},
                    "data": {"date": "2026-12-22"},
                    "png": b"\x89PNG\r\n\x1a\n",
                },
            ) as mock_sales:
                req = factory.post(
                    "/api/workflow/reports/daily-sales",
                    data=body_sales,
                    content_type="application/json",
                    headers=signed_headers("/api/workflow/reports/daily-sales", method="POST", body=body_sales, role="admin", request_id="ops-ds-1"),
                )
                resp = autoimport_views.reports_daily_sales(req)
                self.assertEqual(resp.status_code, 200)
                parsed = json.loads(resp.content)
                self.assertEqual(parsed["status"], "dry_run_ok")
                self.assertEqual(parsed["pngBase64"], "iVBORw0KGgo=")
                self.assertNotIn("png", parsed)
                mock_sales.assert_called_once_with(report_date=date(2026, 12, 22), dry_run=True, force=False)


class SplitRoleCrossDomainHttpReaderTests(TestCase):
    def test_split_workflow_writer_uses_signed_dataset_records_and_inventory_http(self):
        rules = [
            TRIAL_PRODUCTS_RULE,
            NON_TRIAL_MARKET_RULE,
            {
                "ruleKey": "jd-logistics-daily",
                "chain": "jd_logistics",
                "accountKey": "jd-yiyong-director",
                "browserGroup": "jd",
                "sources": ["flow"],
                "schedule": {"kind": "daily", "at": "08:50"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
            {
                "ruleKey": "jackyun-daily",
                "chain": "jackyun_daily",
                "accountKey": "jackyun-main",
                "browserGroup": "jackyun",
                "sources": ["products", "sales"],
                "schedule": {"kind": "daily", "at": "00:10"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
        ]
        seen_requests: list[tuple[str, str, dict | None]] = []

        class _FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit=None):
                return self._raw

        def _fake_urlopen(req, timeout=15):
            url = req.full_url
            headers = {k.lower(): v for k, v in req.header_items()}
            self.assertIn("x-teruisi-signature", headers)
            self.assertIn("x-teruisi-principal", headers)
            self.assertIn("x-teruisi-content-sha256", headers)
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            seen_requests.append((req.get_method(), url, body))

            if url.endswith("/api/sales/consumers/query"):
                self.assertEqual(body.get("operation"), "link_check_summary")
                return _FakeResp({
                    "data": {
                        "hasEndDaySales": True,
                        "shops": [{"platform": "京东", "shopName": "志高商用设备旗舰店", "shopKey": "志高商用设备旗舰店"}],
                        "positiveCostCodes": [],
                        "products": [{"productCode": "ERP-MISSING", "productName": "测试机"}],
                        "zeroCostProducts": [{"productCode": "ERP-MISSING", "productName": "测试机"}],
                        "emptyCodeOrders": [],
                        "warehouses": ["广州总仓"],
                        "emptyWarehouseOrders": [],
                        "emptyShopOrders": [],
                        "truncated": False,
                    }
                })
            if "/api/inventory/jd-logistics" in url:
                return _FakeResp({
                    "success": True,
                    "data": {"items": [{"status": "completed", "rangeStart": "2026-11-23", "rangeEnd": "2026-12-23"}]},
                })
            if url.endswith("/api/netshop/consumers/query"):
                req_body = json.loads(req.data.decode("utf-8"))
                self.assertEqual(req_body.get("operation"), "link_check_summary")
                return _FakeResp({
                    "operation": "link_check_summary",
                    "data": {"mappedRows": [], "netshopRows": [], "truncated": False},
                })
            if url.endswith("/api/ai/dataset-records"):
                ds = body["dataset"]
                q = body["query"]
                self.assertIn("columns", q)
                self.assertIn("filters", q)
                self.assertEqual(q["pageSize"], 100)
                if ds == "rows_erp_reference_import_batches_pg":
                    return _FakeResp({"rows": [{"id": "erp-b1", "completed_at": "2026-12-23T01:00:00Z"}], "hasMore": False, "nextCursor": None})
                if ds == "rows_sales_order_lines":
                    if "order_no" in q["columns"]:
                        return _FakeResp({
                            "rows": [{
                                "order_no": "ORD-HTTP-1",
                                "platform": "京东",
                                "shop_name": "志高商用设备旗舰店",
                                "shop_key": "志高商用设备旗舰店",
                                "warehouse": "广州总仓",
                                "product_code": "ERP-MISSING",
                                "product_name": "测试机",
                                "quantity": 1,
                                "cost_amount_cents": 0,
                                "is_net_sales_row": True,
                                "business_date": "2026-12-22",
                            }],
                            "hasMore": False,
                            "nextCursor": None,
                        })
                    return _FakeResp({"rows": [{"id": "sl-1"}], "hasMore": False, "nextCursor": None})
                if ds == "rows_erp_product_master":
                    if not q.get("cursor"):
                        return _FakeResp({"rows": [{"product_code": "ERP-P1"}], "hasMore": True, "nextCursor": "cur-2"})
                    return _FakeResp({"rows": [{"product_code": "ERP-P2"}], "hasMore": False, "nextCursor": None})
                if ds == "rows_inventory_stock_lines":
                    return _FakeResp({"rows": [{"warehouse": "广州总仓", "product_code": "ERP-P1", "unit_cost_cents": 5000}], "hasMore": False, "nextCursor": None})
                if ds == "rows_netshop_import_batches":
                    srcs = next((f["value"] for f in q["filters"] if f["field"] == "source"), [])
                    if "jd_product_master" in srcs:
                        return _FakeResp({"rows": [{"id": "nb-pm", "snapshot_date": "2026-12-23"}], "hasMore": False, "nextCursor": None})
                    return _FakeResp({"rows": [], "hasMore": False, "nextCursor": None})
                return _FakeResp({"rows": [], "hasMore": False, "nextCursor": None})
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            _isolated_rules_and_states(rules),
            override_settings(DJANGO_PROCESS_ROLE="workflow_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=_fake_urlopen),
        ):
            gap_res = autoimport_daily_gap.run_daily_gap_reconcile(
                date(2026, 12, 23),
                now=_beijing(2026, 12, 23, 12, 30),
                dry_run=True,
            )
            self.assertEqual(gap_res["counts"]["ok"], 4)
            self.assertEqual(gap_res["counts"]["missing"], 3)

            link_res = autoimport_daily_gap.run_jackyun_post_import_link_check(
                date(2026, 12, 23),
                now=_beijing(2026, 12, 23, 0, 10),
                dry_run=True,
            )
            self.assertEqual(link_res["counts"]["unmappedErpCodes"], 1)
            self.assertEqual(link_res["counts"]["missingProductCosts"], 1)

        urls = [u for _, u, _ in seen_requests]
        self.assertTrue(any(u.startswith("http://127.0.0.1:8001/api/sales/consumers/query") for u in urls))
        self.assertTrue(any(u.startswith("http://127.0.0.1:8021/api/netshop/consumers/query") for u in urls))
        self.assertTrue(any(u.startswith("http://127.0.0.1:8021/api/ai/dataset-records") for u in urls))
        self.assertTrue(any(u.startswith("http://127.0.0.1:8031/api/ai/dataset-records") for u in urls))
        self.assertTrue(any(u.startswith("http://127.0.0.1:8051/api/inventory/jd-logistics") for u in urls))
        self.assertTrue(any(u.startswith("http://127.0.0.1:8091/api/ai/dataset-records") for u in urls))

        # Truncated sales consumer payload must fail closed
        def _fake_truncated(req, timeout=15):
            if req.full_url.endswith("/api/sales/consumers/query"):
                return _FakeResp({"data": {"truncated": True}})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with (
            override_settings(DJANGO_PROCESS_ROLE="workflow_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=_fake_truncated),
        ):
            with self.assertRaises(RuntimeError):
                autoimport_daily_gap._post_sales_consumer(
                    {"operation": "link_check_summary", "startDate": "2026-12-22", "endDate": "2026-12-22"}
                )

    def test_insufficient_privilege_falls_back_to_http(self):
        from django.db import ProgrammingError

        class _Pg42501(Exception):
            sqlstate = "42501"

        err = ProgrammingError("permission denied for table sales_order_lines")
        err.__cause__ = _Pg42501()
        called = {"http": 0}

        def _fail_orm():
            raise err

        def _ok_http():
            called["http"] += 1
            return "from_http"

        self.assertEqual(autoimport_daily_gap._call_orm_or_http(_fail_orm, _ok_http), "from_http")
        self.assertEqual(called["http"], 1)

    def test_vc_product_master_and_jd_logistics_imported_status_detected_in_orm_and_http(self):
        from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment

        check_day = date(2026, 12, 23)
        data_day = date(2026, 12, 22)
        now = _beijing(2026, 12, 23, 12, 30)

        self.assertIn("vc_product_master", autoimport_daily_gap.SOURCE_LABELS)

        rules = [
            {
                "ruleKey": "jd-self-operated-daily",
                "chain": "jd_self_operated",
                "accountKey": "jd-self-operated-masitu",
                "browserGroup": "jd",
                "sources": [
                    "supply_chain_inventory",
                    "purchase_orders",
                    "reconciliation",
                    "vc_product_master",
                ],
                "schedule": {"kind": "daily", "at": "08:40"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
            {
                "ruleKey": "jd-logistics-daily",
                "chain": "jd_logistics",
                "accountKey": "jd-yiyong-director",
                "browserGroup": "jd",
                "sources": ["flow"],
                "schedule": {"kind": "daily", "at": "08:50"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
        ]

        dept = JdLogisticsDepartment.objects.create(
            id="selfop_masitu",
            name="马思图自营供应商",
            business_unit_code="selfop_masitu",
            updated_by="test@example.test",
        )
        for idx, sk in enumerate(
            (
                "self_operated",
                "self_operated_po",
                "self_operated_recon",
                "self_operated_product_master",
                "flow",
            ),
            1,
        ):
            JdLogisticsBatch.objects.create(
                id=f"jdl-imp-{idx}",
                department=dept,
                source_kind=sk,
                # Product master is a same-day snapshot; the flow range end is exclusive.
                range_start=check_day if sk == "self_operated_product_master" else data_day,
                range_end=check_day if sk in {"self_operated_product_master", "flow"} else data_day,
                raw_file_hash=f"{idx:064x}",
                content_hash=f"{idx + 100:064x}",
                file_name=f"{sk}.xlsx",
                row_count=10,
                status="imported",
                scope_revision=idx,
                origin="manual",
                identity_evidence={},
                collected_at=now,
                source_as_of=data_day.isoformat(),
                actor="test@example.test",
            )

        with _isolated_rules_and_states(rules):
            # ORM mode: all 5 sources with status="imported" (including vc_product_master) must be ok!
            orm_res = autoimport_daily_gap.run_daily_gap_reconcile(
                check_day, now=now, dry_run=True
            )
            self.assertEqual(orm_res["status"], "ok_no_gap", orm_res)
            self.assertEqual(orm_res["counts"]["ok"], 5)
            self.assertEqual(orm_res["counts"]["missing"], 0)

            # Split-role HTTP mode: vc_product_master calls operation=product_master and reads snapshotDate
            class _FakeResp:
                def __init__(self, payload: dict):
                    self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def read(self, _limit=None):
                    return self._raw

            seen_ops: list[str] = []

            def _fake_urlopen(req, timeout=15):
                url = req.full_url
                if "operation=product_master" in url:
                    seen_ops.append("product_master")
                    return _FakeResp({
                        "success": True,
                        "data": {
                            "hasData": True,
                            "snapshot": {"snapshotDate": "2026-12-23", "rowCount": 42},
                        },
                    })
                if "operation=batches" in url and "/api/inventory/jd-self-operated" in url:
                    seen_ops.append("selfop_batches")
                    return _FakeResp({
                        "success": True,
                        "data": {"items": [{"status": "imported", "businessDate": "2026-12-22", "collectedAt": now.isoformat()}]},
                    })
                if "operation=purchase_orders" in url or "operation=reconciliation" in url:
                    seen_ops.append("po_or_recon")
                    return _FakeResp({
                        "success": True,
                        "data": {"snapshot": {"rangeEnd": "2026-12-22", "collectedAt": now.isoformat()}},
                    })
                if "/api/inventory/jd-logistics" in url:
                    seen_ops.append("jd_logistics")
                    return _FakeResp({
                        "success": True,
                        "data": {"items": [{"status": "imported", "rangeStart": "2026-12-22", "rangeEnd": "2026-12-23"}]},
                    })
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                override_settings(DJANGO_PROCESS_ROLE="workflow_writer"),
                patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
                patch("urllib.request.urlopen", side_effect=_fake_urlopen),
            ):
                http_res = autoimport_daily_gap.run_daily_gap_reconcile(
                    check_day, now=now, dry_run=True
                )
                self.assertEqual(http_res["status"], "ok_no_gap", http_res)
                self.assertEqual(http_res["counts"]["ok"], 5)
                self.assertEqual(http_res["counts"]["missing"], 0)
                self.assertIn("product_master", seen_ops)


class _JsonResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=None):
        return self._raw


def _parse_aware_iso(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else None
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _filtered(rows: list[dict], filters: list[dict]) -> list[dict]:
    """Honour the dataset filters, so a missing date bound shows up in the HTTP tests."""

    def _match(row: dict, flt: dict) -> bool:
        op = flt["op"]
        val = row.get(flt["field"])
        target = flt["value"]
        if op == "isnull":
            return (val is None) is bool(target)
        if op == "in":
            return val in target
        if op == "eq":
            a_dt, b_dt = _parse_aware_iso(val), _parse_aware_iso(target)
            if a_dt is not None and b_dt is not None:
                return a_dt == b_dt
            return val == target
        if val is None:
            return False
        a_dt, b_dt = _parse_aware_iso(val), _parse_aware_iso(target)
        a, b = (a_dt, b_dt) if (a_dt is not None and b_dt is not None) else (val, target)
        if op == "gte":
            return a >= b
        if op == "gt":
            return a > b
        if op == "lte":
            return a <= b
        if op == "lt":
            return a < b
        raise AssertionError(f"Unsupported filter op: {op}")

    return [r for r in rows if all(_match(r, f) for f in filters)]


@contextmanager
def _split_role(*, datasets=None, items=None, runs=None, modules=None, hasEndDaySales=False):
    def _urlopen(req, timeout=15):
        url = req.full_url
        if url.endswith("/api/ai/dataset-records"):
            body = json.loads(req.data.decode("utf-8"))
            rows = _filtered((datasets or {}).get(body["dataset"], []), body["query"]["filters"])
            return _JsonResp({"rows": rows, "hasMore": False})
        if url.endswith("/api/sales/consumers/query"):
            return _JsonResp({"data": {"hasEndDaySales": hasEndDaySales}})
        if "/module-results" in url:
            return _JsonResp({"items": modules or []})
        if "/attempts" in url:
            return _JsonResp({"items": []})
        if "/api/workflow/automation-runs" in url:
            return _JsonResp({"items": runs or []})
        if "/api/inventory/" in url:
            if "operation=batches" in url:
                return _JsonResp({"data": {"items": items or []}})
            return _JsonResp({"data": {"snapshot": items[0] if items else None}})
        raise AssertionError(f"Unexpected URL: {url}")

    with override_settings(DJANGO_PROCESS_ROLE="workflow_writer"), patch.dict(
        os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}
    ), patch("urllib.request.urlopen", side_effect=_urlopen):
        yield


class DailyGapArrivalDateTests(TestCase):
    """Check day 2026-12-23: yesterday's batch alone must not count as arrived today."""

    CHECK = date(2026, 12, 23)
    DATA = date(2026, 12, 22)
    SHOP = "志高商用设备旗舰店"

    def tearDown(self):
        NetshopImportBatch.objects.all().delete()
        _bump_netshop_revision("daily-gap-arrival-teardown")
        super().tearDown()

    def _arrived(self, chain: str, source: str, account: str = "jd-yiyong-director") -> bool:
        has_batch, _not_applicable = autoimport_daily_gap._check_source_batch_imported(
            {"chain": chain, "accountKey": account},
            source,
            check_date=self.CHECK,
            data_day=self.DATA,
            jd_stores={"jd-yiyong-director": {"shopName": self.SHOP}},
            tmall_stores={},
            selfop_accounts={},
            market_categories={},
        )
        return has_batch

    def _netshop_batch(self, key: str, source: str, dataset: str, **fields) -> None:
        NetshopImportBatch.objects.create(
            id=key,
            source=source,
            dataset=dataset,
            platform="京东",
            file_name=f"{key}.xlsx",
            file_size_bytes=1,
            file_hash=f"f-{key}",
            raw_file_hash=f"r-{key}",
            content_hash=f"c-{key}",
            scope_key=f"s-{key}",
            status="completed",
            **{"shop_name": self.SHOP, "created_at": "2026-12-23T02:00:00Z", "completed_at": "2026-12-23T02:00:00Z", **fields},
        )
        _bump_netshop_revision(f"arrival:{key}")

    def _logistics_batch(self, key: str, kind: str, start: date, end: date, collected_at: datetime) -> None:
        from inventory.jd_logistics_models import JdLogisticsBatch, JdLogisticsDepartment

        department, _ = JdLogisticsDepartment.objects.get_or_create(
            id="selfop_masitu",
            defaults={"name": "测试供应商", "business_unit_code": "selfop_masitu", "updated_by": "t@example.test"},
        )
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        JdLogisticsBatch.objects.create(
            id=key,
            department=department,
            source_kind=kind,
            range_start=start,
            range_end=end,
            raw_file_hash=digest,
            content_hash=digest,
            file_name=f"{key}.xlsx",
            row_count=1,
            status="imported",
            scope_revision=1,
            origin="manual",
            identity_evidence={},
            collected_at=collected_at,
            source_as_of=start.isoformat(),
            actor="t@example.test",
        )

    def test_tmall_product_master_failure_is_missing_even_when_config_says_every_three_days(self):
        shop = "天猫-志高拓丰专卖店"
        stores = {"tmall-tuofeng": {"shopName": shop, "productMasterCadence": {"intervalDays": 3}}}

        def check() -> tuple[bool, bool]:
            return autoimport_daily_gap._check_source_batch_imported(
                {"chain": "tmall_daily", "accountKey": "tmall-tuofeng"}, "product_master",
                check_date=self.CHECK, data_day=self.DATA, jd_stores={}, tmall_stores=stores,
                selfop_accounts={}, market_categories={},
            )

        self._netshop_batch("tm-y", "tmall_product_master", "product_master", snapshot_date="2026-12-22", shop_name=shop)
        self.assertEqual(check(), (False, False))
        self._netshop_batch("tm-t", "tmall_product_master", "product_master", snapshot_date="2026-12-23", shop_name=shop)
        self.assertEqual(check(), (True, False))

    def test_enterprise_sales_day_without_orders_follows_the_task_result(self):
        def check(succeeded: bool) -> bool:
            return autoimport_daily_gap._check_source_batch_imported(
                {"chain": "jd_self_operated", "accountKey": "jd-self-operated-masitu"}, "enterprise_sales",
                check_date=self.CHECK, data_day=self.DATA, jd_stores={}, tmall_stores={},
                selfop_accounts={}, market_categories={}, task_succeeded=succeeded,
            )[0]

        self._netshop_batch("b2b-old", "jd_b2b", "b2b", date_min="2026-12-10", date_max="2026-12-15")
        self.assertEqual((check(False), check(True)), (False, False))
        self._netshop_batch("b2b", "jd_b2b", "b2b", date_min="2026-12-20", date_max="2026-12-20")
        self.assertEqual((check(False), check(True)), (False, True))

    def test_not_due_evidence_is_not_applicable_unless_today_arrived(self):
        rule = {
            "ruleKey": "jd-products-equipment-daily", "chain": "jd_products", "accountKey": "jd-yiyong-director",
            "browserGroup": "jd", "sources": ["product_master"], "schedule": {"kind": "daily", "at": "10:00"},
            "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6}, "enabled": True, "trial": False,
        }
        run = AutomationLogicalRun.objects.create(
            chain_key="jd_products", subject_key="jd-yiyong-director", plan_date=self.CHECK,
            trigger_source="schedule", overall_status="finished", plan_summary={"ruleKey": rule["ruleKey"]},
        )
        AutomationModuleResult.objects.create(
            logical_run=run, module_key="jd_products.product_master", subject_key="jd-yiyong-director",
            dataset="product_master", date_range="2026-12-23", evidence_source="not_due",
            import_status="succeeded", business_state="verified",
        )

        def verdicts() -> tuple[int, int]:
            with _isolated_rules_and_states([rule]):
                items = autoimport_daily_gap.run_daily_gap_reconcile(
                    self.CHECK, now=_beijing(2026, 12, 23, 13, 10), dry_run=True)
            due = [i for i in items["notApplicable"] if i["source"] == "product_master"]
            return items["counts"]["ok"], len(due)

        self.assertEqual(verdicts(), (0, 1))
        self._netshop_batch("pm-t", "jd_product_master", "product_master", snapshot_date="2026-12-23")
        self.assertEqual(verdicts(), (1, 0))

    def test_jd_logistics_ranges_orm_and_http(self):
        # source: (yesterday's range, today's range); the end date is exclusive.
        table = {
            "realtime_inventory": ((date(2026, 12, 22), date(2026, 12, 23)), (date(2026, 12, 23), date(2026, 12, 24))),
            "shop_products": ((date(2026, 12, 22), date(2026, 12, 23)), (date(2026, 12, 23), date(2026, 12, 24))),
            "inventory_snapshot": ((date(2026, 12, 21), date(2026, 12, 22)), (date(2026, 12, 22), date(2026, 12, 23))),
            "flow": ((date(2026, 11, 22), date(2026, 12, 22)), (date(2026, 11, 23), date(2026, 12, 23))),
        }
        for source, ranges in table.items():
            for label, (start, end), expected in zip(("yesterday", "today"), ranges, (False, True)):
                with self.subTest(source=source, batch=label):
                    self._logistics_batch(f"{source}-{label}", source, start, end, _beijing(2026, 12, 23, 9, 0))
                    self.assertEqual(self._arrived("jd_logistics", source), expected)
                    item = {"status": "duplicate", "rangeStart": start.isoformat(), "rangeEnd": end.isoformat(),
                            "collectedAt": "2026-12-23T01:00:00+00:00"}
                    with _split_role(items=[item]):
                        self.assertEqual(self._arrived("jd_logistics", source), expected)

    def test_supply_chain_orders_and_vc_master_orm_and_http(self):
        # (source, batch kind, business date, collected day, expected)
        table = [
            ("supply_chain_inventory", "self_operated", self.DATA, 22, False),
            ("supply_chain_inventory", "self_operated", date(2026, 12, 21), 23, False),
            ("supply_chain_inventory", "self_operated", self.DATA, 23, True),
            ("purchase_orders", "self_operated_po", self.DATA, 22, False),
            ("purchase_orders", "self_operated_po", self.DATA, 23, True),
            ("reconciliation", "self_operated_recon", date(2026, 12, 21), 23, False),
            ("reconciliation", "self_operated_recon", self.DATA, 23, True),
            ("vc_product_master", "self_operated_product_master", self.DATA, 22, False),
            ("vc_product_master", "self_operated_product_master", self.CHECK, 23, True),
        ]
        from inventory.jd_logistics_models import JdLogisticsBatch

        for index, (source, kind, business_date, collected_day, expected) in enumerate(table):
            with self.subTest(source=source, business_date=business_date, collected_day=collected_day):
                JdLogisticsBatch.objects.all().delete()
                collected = _beijing(2026, 12, collected_day, 9, 0)
                self._logistics_batch(f"so-{index}", kind, business_date, business_date, collected)
                self.assertEqual(self._arrived("jd_self_operated", source), expected)
                day = business_date.isoformat()
                item = {"status": "imported", "businessDate": day, "rangeEnd": day, "snapshotDate": day,
                        "collectedAt": collected.isoformat()}
                with _split_role(items=[item]):
                    self.assertEqual(self._arrived("jd_self_operated", source), expected)

    def test_jackyun_inventory_needs_todays_snapshot_orm_and_http(self):
        from inventory.models import InventoryImportBatch

        completed = _beijing(2026, 12, 23, 9, 0)
        # A backfill of an old date that finishes today comes first and must not count.
        for snapshot, expected in ((self.DATA, False), (self.CHECK, True)):
            for source, dataset in (("inventory", "stock"), ("inventory_age", "age")):
                with self.subTest(source=source, snapshot=snapshot):
                    key = f"{dataset}-{snapshot.day}"
                    InventoryImportBatch.objects.create(
                        id=key,
                        dataset=dataset,
                        source="jackyun",
                        file_name=f"{key}.xlsx",
                        file_size_bytes=1,
                        file_hash=f"f-{key}",
                        raw_file_hash=f"r-{key}",
                        content_hash=f"c-{key}",
                        scope_key=f"s-{key}",
                        sheet_name="s",
                        snapshot_date=snapshot,
                        status="completed",
                        completed_at=completed,
                    )
                    self.assertEqual(self._arrived("jackyun_daily", source), expected)
                    row = {"id": key, "dataset": dataset, "status": "completed", "snapshot_date": snapshot.isoformat(),
                           "completed_at": completed.isoformat()}
                    with _split_role(datasets={"rows_inventory_import_batches": [row]}):
                        self.assertEqual(self._arrived("jackyun_daily", source), expected)

    def test_netshop_snapshots_and_sku_assets_orm_and_http(self):
        yesterday = {"snapshot_date": "2026-12-22"}
        yesterday_done = {"completed_at": "2026-12-22T02:00:00Z", "created_at": "2026-12-22T02:00:00Z"}
        # (chain, source, batch source, dataset, batch fields, expected)
        table = [
            ("jd_products", "product_master", "jd_product_master", "product_master", yesterday, False),
            ("jd_products", "product_master", "jd_product_master", "product_master",
             {"snapshot_date": "2026-12-23"}, True),
            ("jackyun_daily", "shop_goods", "jackyun_shop_goods", "shop_goods_mapping", yesterday, False),
            ("jackyun_daily", "shop_goods", "jackyun_shop_goods", "shop_goods_mapping",
             {"snapshot_date": "2026-12-23"}, True),
            ("jd_products", "sku_assets", "jd_yimei_sku", "yimei_sku", yesterday_done, False),
            ("jd_products", "sku_assets", "jd_yimei_sku", "yimei_sku", {}, True),
        ]
        for index, (chain, source, batch_source, dataset, fields, expected) in enumerate(table):
            with self.subTest(source=source, fields=fields):
                NetshopImportBatch.objects.all().delete()
                self._netshop_batch(f"ns-{index}", batch_source, dataset, **fields)
                self.assertEqual(self._arrived(chain, source), expected)
                row = NetshopImportBatch.objects.values(
                    "id", "source", "dataset", "shop_name", "status", "snapshot_date", "completed_at", "created_at"
                ).get()
                with _split_role(datasets={"rows_netshop_import_batches": [row]}):
                    self.assertEqual(self._arrived(chain, source), expected)

    def test_tmall_master_and_warehouse_need_todays_snapshot(self):
        for snapshot, expected in (("2026-12-22", False), ("2026-12-23", True)):
            with self.subTest(snapshot=snapshot):
                NetshopImportBatch.objects.all().delete()
                self._netshop_batch(f"tm-{snapshot}", "tmall_product_master", "product_master", snapshot_date=snapshot)
                self.assertEqual(self._arrived("tmall_daily", "product_master"), expected)
                item = {"status": "completed", "snapshotDate": snapshot, "collectedAt": "2026-12-23T01:00:00+00:00"}
                with _split_role(items=[item]):
                    self.assertEqual(self._arrived("tmall_warehouse", "warehouse_inventory"), expected)

    def test_sales_and_customer_service_ignore_batches_completed_today(self):
        from customer_service.models import CustomerServiceImportBatch

        SalesImportBatch.objects.create(
            id="sb-today", source="erp_sales", file_name="s.xlsx", file_size_bytes=1, file_hash="4" * 64,
            sheet_name="s", status="completed", created_at="2026-12-23T01:00:00Z", completed_at="2026-12-23T01:00:00Z",
        )
        CustomerServiceImportBatch.objects.create(
            id="cs-today", shop_name=self.SHOP, session_file_name="a", chat_file_name="b", raw_file_hash="r",
            import_hash="i", content_hash="c", identity_set_hash="s", scope_key="k", status="completed",
            completed_at=_beijing(2026, 12, 23, 9, 0),
        )
        self.assertFalse(self._arrived("jackyun_daily", "sales"))
        self.assertFalse(self._arrived("jd_customer_service", "rolling_window"))
        batches = {"rows_sales_import_batches": [{"id": "sb-today", "status": "completed",
                                                  "completed_at": "2026-12-23T01:00:00Z"}]}
        with _split_role(datasets=batches):
            self.assertFalse(self._arrived("jackyun_daily", "sales"))
        with _split_role(hasEndDaySales=True):
            self.assertTrue(self._arrived("jackyun_daily", "sales"))
        # Conversations of the check day itself are not yesterday's data.
        for consulted_at, expected in (("2026-12-23 08:00:00", False), ("2026-12-22 23:59:59", True)):
            row = {"shop_name": self.SHOP, "consulted_at": consulted_at}
            with _split_role(datasets={"rows_customer_service_conversations": [row]}):
                self.assertEqual(self._arrived("jd_customer_service", "rolling_window"), expected)

    # --- succeeded tasks without a new dated batch ---

    def _reconcile_both(self, rules: list[tuple[str, str, list[str]]], results: dict[tuple[str, str], tuple]):
        """results: (chain, source) -> (import_status, evidence_source); returns ORM and HTTP results."""
        entries = [
            {
                "ruleKey": f"rule-{chain.replace('_', '-')}",
                "chain": chain,
                "accountKey": account,
                "browserGroup": "jd",
                "sources": sources,
                "schedule": {"kind": "daily", "at": "08:00"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            }
            for chain, account, sources in rules
        ]
        now = _beijing(2026, 12, 23, 13, 10)
        runs: list[dict] = []
        modules: dict[str, list[dict]] = {}
        AutomationLogicalRun.objects.all().delete()
        for chain, account, sources in rules:
            run = AutomationLogicalRun.objects.create(
                chain_key=chain, subject_key=account, plan_date=self.CHECK,
                trigger_source="schedule", overall_status="finished",
            )
            run_id = str(run.logical_run_id)
            runs.append({"logicalRunId": run_id, "chainKey": chain, "subjectKey": account,
                         "triggerSource": "schedule", "overallStatus": "finished", "moduleResultCount": len(sources)})
            for source in sources:
                import_status, evidence = results[(chain, source)]
                AutomationModuleResult.objects.create(
                    logical_run=run, module_key=f"{chain}.{source}", subject_key=account, dataset=source,
                    date_range=self.CHECK.isoformat(), import_status=import_status, evidence_source=evidence,
                )
                modules.setdefault(run_id, []).append(
                    {"dataset": source, "phaseStatus": {"import": import_status},
                     "evidence": {"evidenceSource": evidence}}
                )

        def _run_http_modules(req_url: str) -> list[dict]:
            return next((rows for run_id, rows in modules.items() if run_id in req_url), [])

        with _isolated_rules_and_states(entries):
            orm = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=now, dry_run=True)
            with _split_role(runs=runs):
                get_json = autoimport_daily_gap._get_reader_json

                def _get(domain, path, query_params=None):
                    if path.endswith("/module-results"):
                        return {"items": _run_http_modules(path)}
                    return get_json(domain, path, query_params)

                with patch.object(autoimport_daily_gap, "_get_reader_json", side_effect=_get):
                    http = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=now, dry_run=True)
        return orm, http

    DUPLICATE_RULES = [
        ("jackyun_daily", "jackyun-main", ["products"]),
        ("jd_self_operated", "jd-self-operated-masitu", ["vc_product_master", "purchase_orders"]),
        ("jd_products", "jd-yiyong-director", ["sku_assets"]),
    ]

    def test_succeeded_task_counts_for_duplicate_only_sources(self):
        results = {(chain, src): ("succeeded", "ok") for chain, _a, srcs in self.DUPLICATE_RULES for src in srcs}
        for result in self._reconcile_both(self.DUPLICATE_RULES, results):
            self.assertEqual((result["counts"]["ok"], result["counts"]["missing"]), (4, 0), result["gaps"])

    def test_not_published_evidence_never_counts_as_succeeded(self):
        results = {(chain, src): ("succeeded", "not_ready") for chain, _a, srcs in self.DUPLICATE_RULES for src in srcs}
        for result in self._reconcile_both(self.DUPLICATE_RULES, results):
            self.assertEqual((result["counts"]["ok"], result["counts"]["sourceNotPublished"]), (0, 4))

    def test_failed_sku_assets_is_missing_although_product_master_succeeded(self):
        self._netshop_batch("pm", "jd_product_master", "product_master", snapshot_date="2026-12-23")
        rules = [("jd_products", "jd-yiyong-director", ["product_master", "sku_assets"])]
        results = {("jd_products", "product_master"): ("succeeded", "ok"),
                   ("jd_products", "sku_assets"): ("failed", "error")}
        orm = self._reconcile_both(rules, results)[0]
        self.assertEqual([item["source"] for item in orm["gaps"]], ["sku_assets"])
        self.assertEqual(orm["counts"]["ok"], 1)

    def test_customer_service_needs_a_succeeded_task_without_conversations(self):
        rules = [("jd_customer_service", "jd-yiyong-director", ["rolling_window"])]
        for import_status, ok in (("failed", 0), ("succeeded", 1)):
            results = {("jd_customer_service", "rolling_window"): (import_status, "stage")}
            for result in self._reconcile_both(rules, results):
                self.assertEqual(result["counts"]["ok"], ok, import_status)


class Stage2GapPaginationAndSplitRoleRetryTests(TestCase):
    """S2-2 regression tests: bounded batch queries (>2,500 historical rows),
    snapshot duplicate non-regression, and ORM vs split-role HTTP retry equivalence.
    """

    CHECK = date(2026, 12, 23)
    NOW = _beijing(2026, 12, 23, 12, 30)
    SHOP = "志高商用设备旗舰店"

    def tearDown(self):
        NetshopImportBatch.objects.all().delete()
        _bump_netshop_revision("s2-2-teardown")
        super().tearDown()

    def _paginated_dataset_handler(
        self,
        datasets: dict[str, list[dict]],
        *,
        page_counts: dict[str, int],
        sales_summary: dict | None = None,
        netshop_summary: dict | None = None,
        use_real_workflow_query: bool = False,
        workflow_hits: dict[str, int] | None = None,
    ):
        """Simulate /api/ai/dataset-records with real pageSize=100 cursor pagination
        and optionally serve /api/workflow/automation-runs* from real automation_run_query."""
        import urllib.parse
        from workflow import automation_run_query, automation_run_views

        def _urlopen(req, timeout=15):
            url = req.full_url
            parsed = urllib.parse.urlsplit(url)
            if parsed.path == "/api/ai/dataset-records":
                body = json.loads(req.data.decode("utf-8"))
                ds = body["dataset"]
                q = body["query"]
                page_size = int(q.get("pageSize") or 100)
                self.assertEqual(page_size, 100)
                page_counts[ds] = page_counts.get(ds, 0) + 1
                all_rows = _filtered(datasets.get(ds, []), q.get("filters") or [])
                offset = 0
                cur = q.get("cursor")
                if isinstance(cur, str) and cur.startswith("offset:"):
                    offset = int(cur.split(":", 1)[1])
                chunk = all_rows[offset : offset + page_size]
                has_more = (offset + len(chunk)) < len(all_rows)
                return _JsonResp(
                    {
                        "rows": chunk,
                        "hasMore": has_more,
                        "nextCursor": f"offset:{offset + len(chunk)}" if has_more else None,
                    }
                )
            if parsed.path == "/api/sales/consumers/query":
                return _JsonResp(
                    {
                        "data": sales_summary
                        or {
                            "hasEndDaySales": True,
                            "shops": [],
                            "positiveCostCodes": [],
                            "products": [],
                            "zeroCostProducts": [],
                            "emptyCodeOrders": [],
                            "warehouses": [],
                            "emptyWarehouseOrders": [],
                            "emptyShopOrders": [],
                            "truncated": False,
                        }
                    }
                )
            if parsed.path == "/api/netshop/consumers/query":
                return _JsonResp(
                    {"data": netshop_summary or {"mappedRows": [], "netshopRows": [], "truncated": False}}
                )
            if parsed.path.startswith("/api/workflow/automation-runs"):
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items() if v}
                if parsed.path == "/api/workflow/automation-runs":
                    self.assertTrue(
                        set(qs.keys()).issubset(automation_run_views._RUN_LIST_PARAMS),
                        f"Unexpected run list query params: {qs}",
                    )
                    if workflow_hits is not None:
                        workflow_hits["runs"] = workflow_hits.get("runs", 0) + 1
                else:
                    self.assertTrue(
                        set(qs.keys()).issubset(automation_run_views._SUB_LIST_PARAMS),
                        f"Unexpected sub-resource query params: {qs}",
                    )
                if not use_real_workflow_query:
                    return _JsonResp({"items": [], "pagination": {"truncated": False}})
                page = int(qs.get("page") or "1")
                page_size = int(qs.get("pageSize") or "50")
                if parsed.path == "/api/workflow/automation-runs":
                    options = automation_run_query.parse_run_list_options(qs, page=page, page_size=page_size)
                    return _JsonResp(automation_run_query.list_logical_runs(options))
                parts = parsed.path.strip("/").split("/")
                # api/workflow/automation-runs/<run_id>/(attempts|module-results)
                run_id, leaf = parts[3], parts[4]
                if leaf == "attempts":
                    if workflow_hits is not None:
                        workflow_hits["attempts"] = workflow_hits.get("attempts", 0) + 1
                    return _JsonResp(automation_run_query.list_attempts(run_id, page=page, page_size=page_size))
                if leaf == "module-results":
                    if workflow_hits is not None:
                        workflow_hits["module_results"] = workflow_hits.get("module_results", 0) + 1
                    return _JsonResp(automation_run_query.list_module_results(run_id, page=page, page_size=page_size))
            raise AssertionError(f"Unexpected URL: {url}")

        return _urlopen

    def _build_large_historical_datasets(self, *, days_offset: int = 1) -> dict[str, list[dict]]:
        """Generate >2,500 completed batches per table over ~3.5 years before CHECK."""
        from datetime import timedelta

        erp_batches: list[dict] = []
        netshop_batches: list[dict] = []
        inv_batches: list[dict] = []
        # 1,300 days * 2 batches/day = 2,600 batches per source_key (>2,500 -> >25 pages if unfiltered!)
        for idx in range(1300):
            day = self.CHECK - timedelta(days=days_offset + idx)
            ts1 = f"{day.isoformat()}T01:00:00+08:00"
            ts2 = f"{day.isoformat()}T14:00:00+08:00"
            for seq, ts in ((1, ts1), (2, ts2)):
                erp_batches.append(
                    {
                        "id": f"erp-p-{idx}-{seq}",
                        "source_key": "products",
                        "status": "completed",
                        "completed_at": ts,
                        "created_at": ts,
                    }
                )
                erp_batches.append(
                    {
                        "id": f"erp-c-{idx}-{seq}",
                        "source_key": "combos",
                        "status": "completed",
                        "completed_at": ts,
                        "created_at": ts,
                    }
                )
                netshop_batches.append(
                    {
                        "id": f"ns-a-{idx}-{seq}",
                        "source": "jd_yimei_sku",
                        "dataset": "yimei_sku",
                        "shop_name": self.SHOP,
                        "status": "completed",
                        "completed_at": ts,
                        "created_at": ts,
                    }
                )
                inv_batches.append(
                    {
                        "id": f"inv-s-{idx}-{seq}",
                        "dataset": "stock",
                        "status": "completed",
                        "snapshot_date": day.isoformat(),
                        "completed_at": ts,
                        "created_at": ts,
                    }
                )
        return {
            "rows_erp_reference_import_batches_pg": erp_batches,
            "rows_erp_reference_import_scope_heads": [],
            "rows_erp_product_master": [],
            "rows_erp_combo_items": [],
            "rows_erp_product_cost_history": [],
            "rows_netshop_import_batches": netshop_batches,
            "rows_inventory_import_batches": inv_batches,
            "rows_inventory_import_scope_heads": [],
            "rows_inventory_stock_lines": [],
        }

    def test_large_history_batches_never_overflow_max_pages_for_gap_and_link_check(self):
        rules = [
            {
                "ruleKey": "jackyun-daily",
                "chain": "jackyun_daily",
                "accountKey": "jackyun-main",
                "browserGroup": "jackyun",
                "sources": ["products", "combos", "inventory"],
                "schedule": {"kind": "daily", "at": "00:10"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
            {
                "ruleKey": "jd-products-equipment-daily",
                "chain": "jd_products",
                "accountKey": "jd-yiyong-director",
                "browserGroup": "jd",
                "sources": ["sku_assets"],
                "schedule": {"kind": "daily", "at": "10:00"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
        ]

        # 1) >2,500 historical batches only -> NO RuntimeError crash, bounded page counts, all 4 missing
        datasets = self._build_large_historical_datasets(days_offset=1)
        page_counts: dict[str, int] = {}
        with (
            _isolated_rules_and_states(rules),
            override_settings(DJANGO_PROCESS_ROLE="workflow_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=self._paginated_dataset_handler(datasets, page_counts=page_counts)),
        ):
            missing_res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
            self.assertEqual(missing_res["counts"]["ok"], 0)
            self.assertEqual(missing_res["counts"]["missing"], 4)
            # Each dataset query took at most a handful of pages (nowhere near 20+ pages of history)
            self.assertLessEqual(page_counts.get("rows_erp_reference_import_batches_pg", 0), 4)
            self.assertLessEqual(page_counts.get("rows_netshop_import_batches", 0), 4)
            self.assertLessEqual(page_counts.get("rows_inventory_import_batches", 0), 2)

        # 2) Add today's batches (including completed_at=None fallback for products & completed_at="" for sku_assets)
        datasets["rows_erp_reference_import_batches_pg"].append(
            {
                "id": "erp-p-today-null",
                "source_key": "products",
                "status": "completed",
                "completed_at": None,
                "created_at": "2026-12-23T00:30:00+08:00",
            }
        )
        datasets["rows_erp_reference_import_batches_pg"].append(
            {
                "id": "erp-c-today",
                "source_key": "combos",
                "status": "completed",
                "completed_at": "2026-12-23T01:00:00+08:00",
                "created_at": "2026-12-23T01:00:00+08:00",
            }
        )
        datasets["rows_netshop_import_batches"].append(
            {
                "id": "ns-a-today-blank",
                "source": "jd_yimei_sku",
                "dataset": "yimei_sku",
                "shop_name": self.SHOP,
                "status": "completed",
                "completed_at": "",
                "created_at": "2026-12-23T02:00:00Z",
            }
        )
        datasets["rows_inventory_import_batches"].append(
            {
                "id": "inv-s-today",
                "dataset": "stock",
                "status": "completed",
                "snapshot_date": "2026-12-23",
                "completed_at": "2026-12-23T01:00:00+08:00",
                "created_at": "2026-12-23T01:00:00+08:00",
            }
        )
        page_counts_today: dict[str, int] = {}
        with (
            _isolated_rules_and_states(rules),
            override_settings(DJANGO_PROCESS_ROLE="workflow_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch("urllib.request.urlopen", side_effect=self._paginated_dataset_handler(datasets, page_counts=page_counts_today)),
        ):
            ok_res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
            self.assertEqual(ok_res["counts"]["ok"], 4, ok_res["gaps"])
            self.assertEqual(ok_res["counts"]["missing"], 0)
            self.assertLessEqual(page_counts_today.get("rows_erp_reference_import_batches_pg", 0), 4)
            self.assertLessEqual(page_counts_today.get("rows_netshop_import_batches", 0), 4)

        # 3) Link check with >2,500 batches all older than 90 days -> falls back to scope_heads cleanly,
        # plus >20,500 expired ErpProductCostHistory rows (effective_to < target_day) are never scanned!
        stale_datasets = self._build_large_historical_datasets(days_offset=120)
        stale_datasets["rows_erp_reference_import_batches_pg"].append(
            {
                "id": "erp-p-stale-head",
                "source_key": "products",
                "status": "completed",
                "completed_at": "2026-07-01T01:00:00+08:00",
                "created_at": "2026-07-01T01:00:00+08:00",
            }
        )
        stale_datasets["rows_erp_reference_import_batches_pg"].append(
            {
                "id": "erp-c-stale-head",
                "source_key": "combos",
                "status": "completed",
                "completed_at": "2026-07-01T01:00:00+08:00",
                "created_at": "2026-07-01T01:00:00+08:00",
            }
        )
        stale_datasets["rows_erp_reference_import_scope_heads"] = [
            {"source_key": "products", "status": "ready", "current_batch_id": "erp-p-stale-head"},
            {"source_key": "combos", "status": "ready", "current_batch_id": "erp-c-stale-head"},
        ]
        stale_datasets["rows_erp_product_master"] = [
            {"product_code": "ERP-HEAD-OK", "last_import_batch_id": "erp-p-stale-head"},
            {"product_code": "ERP-COST-OPEN", "last_import_batch_id": "erp-p-stale-head"},
            {"product_code": "ERP-COST-BOUNDED", "last_import_batch_id": "erp-p-stale-head"},
        ]
        stale_datasets["rows_erp_combo_items"] = [
            {
                "parent_code": "COMBO-MISSING-PARENT",
                "child_code": "ERP-HEAD-OK",
                "parent_name": "测试组合",
                "child_name": "正常子件",
                "last_import_batch_id": "erp-c-stale-head",
            }
        ]
        stale_datasets["rows_inventory_import_batches"].append(
            {
                "id": "inv-s-stale-head",
                "dataset": "stock",
                "status": "completed",
                "snapshot_date": "2026-07-01",
                "completed_at": "2026-07-01T01:00:00+08:00",
                "created_at": "2026-07-01T01:00:00+08:00",
            }
        )
        stale_datasets["rows_inventory_import_scope_heads"] = [
            {"dataset": "stock", "status": "ready", "current_batch_id": "inv-s-stale-head"},
        ]
        stale_datasets["rows_inventory_stock_lines"] = [
            {"batch_id": "inv-s-stale-head", "warehouse": "广州总仓", "product_code": "ERP-HEAD-OK", "unit_cost_cents": 2500},
        ]
        # >20,500 expired cost history rows (would exceed max_pages=200 if not SQL-filtered by effective_to!)
        stale_datasets["rows_erp_product_cost_history"] = [
            {
                "product_code": f"ERP-OLD-{i}",
                "effective_from": "2025-01-01",
                "effective_to": "2026-06-30",
                "unit_cost_cents": 1000,
            }
            for i in range(20_500)
        ] + [
            {
                "product_code": "ERP-COST-OPEN",
                "effective_from": "2026-01-01",
                "effective_to": None,
                "unit_cost_cents": 1200,
            },
            {
                "product_code": "ERP-COST-BOUNDED",
                "effective_from": "2026-12-01",
                "effective_to": "2026-12-31",
                "unit_cost_cents": 1500,
            },
        ]
        stale_sales = {
            "hasEndDaySales": True,
            "shops": [{"platform": "京东", "shopName": self.SHOP, "shopKey": self.SHOP}],
            "positiveCostCodes": [],
            "products": [
                {"productCode": "ERP-HEAD-OK", "productName": "正常货品"},
                {"productCode": "ERP-COST-OPEN", "productName": "开放有效期货品"},
                {"productCode": "ERP-COST-BOUNDED", "productName": "区间有效期货品"},
            ],
            "zeroCostProducts": [
                {"productCode": "ERP-HEAD-OK", "productName": "正常货品"},
                {"productCode": "ERP-COST-OPEN", "productName": "开放有效期货品"},
                {"productCode": "ERP-COST-BOUNDED", "productName": "区间有效期货品"},
            ],
            "emptyCodeOrders": [],
            "warehouses": ["广州总仓"],
            "emptyWarehouseOrders": [],
            "emptyShopOrders": [],
            "truncated": False,
        }
        link_pages: dict[str, int] = {}
        with (
            _isolated_rules_and_states(rules),
            override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch(
                "urllib.request.urlopen",
                side_effect=self._paginated_dataset_handler(
                    stale_datasets, page_counts=link_pages, sales_summary=stale_sales
                ),
            ),
        ):
            link_res = autoimport_daily_gap.run_jackyun_post_import_link_check(
                self.CHECK, now=_beijing(2026, 12, 23, 0, 10), dry_run=True
            )
            # ERP-HEAD-OK resolved from scope_heads + stock cost; ERP-COST-OPEN/BOUNDED from cost history;
            # only COMBO-MISSING-PARENT is unmapped!
            self.assertEqual(link_res["counts"]["unmappedErpCodes"], 1, link_res)
            self.assertEqual(link_res["counts"]["missingProductCosts"], 0, link_res)
            self.assertEqual(link_res["counts"]["brokenWarehouseShopLinks"], 0, link_res)
            self.assertLessEqual(link_pages.get("rows_erp_reference_import_batches_pg", 0), 8)
            self.assertLessEqual(link_pages.get("rows_inventory_import_batches", 0), 3)
            self.assertEqual(link_pages.get("rows_erp_reference_import_scope_heads", 0), 1)
            self.assertEqual(link_pages.get("rows_inventory_import_scope_heads", 0), 1)
            # 1 page for effective_to isnull=True + 1 page for effective_to >= target_day; 20,500 expired rows untouched!
            self.assertEqual(link_pages.get("rows_erp_product_cost_history", 0), 2)

        # 4) Failed-only batch tables (no completed batch, failed head) must NOT full-scan stock/master/combo lines!
        failed_only_datasets = {
            "rows_erp_reference_import_batches_pg": [
                {"id": "erp-p-fail", "source_key": "products", "status": "failed", "completed_at": None, "created_at": "2026-12-23T01:00:00+08:00"},
                {"id": "erp-c-fail", "source_key": "combos", "status": "failed", "completed_at": None, "created_at": "2026-12-23T01:00:00+08:00"},
            ],
            "rows_erp_reference_import_scope_heads": [
                {"source_key": "products", "status": "failed", "current_batch_id": "erp-p-fail"},
                {"source_key": "combos", "status": "failed", "current_batch_id": "erp-c-fail"},
            ],
            "rows_erp_product_master": [{"product_code": "SHOULD-NOT-SCAN", "last_import_batch_id": "erp-p-fail"}],
            "rows_erp_combo_items": [{"parent_code": "P", "child_code": "C", "parent_name": "P", "child_name": "C", "last_import_batch_id": "erp-c-fail"}],
            "rows_inventory_import_batches": [
                {"id": "inv-s-fail", "dataset": "stock", "status": "failed", "snapshot_date": "2026-12-23", "completed_at": None, "created_at": "2026-12-23T01:00:00+08:00"},
            ],
            "rows_inventory_import_scope_heads": [
                {"dataset": "stock", "status": "failed", "current_batch_id": "inv-s-fail"},
            ],
            "rows_inventory_stock_lines": [
                {"batch_id": "inv-s-fail", "warehouse": "广州总仓", "product_code": "X", "unit_cost_cents": 100},
            ],
            "rows_erp_product_cost_history": [],
        }
        failed_pages: dict[str, int] = {}
        with (
            override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch(
                "urllib.request.urlopen",
                side_effect=self._paginated_dataset_handler(failed_only_datasets, page_counts=failed_pages),
            ),
        ):
            failed_inputs = autoimport_daily_gap._load_link_check_inputs_http(self.CHECK, date(2026, 12, 17))
            self.assertEqual(failed_inputs["master_codes"], set())
            self.assertEqual(failed_inputs["combos"], [])
            self.assertEqual(failed_inputs["known_warehouses"], set())
            self.assertEqual(failed_pages.get("rows_erp_product_master", 0), 0)
            self.assertEqual(failed_pages.get("rows_erp_combo_items", 0), 0)
            self.assertEqual(failed_pages.get("rows_inventory_stock_lines", 0), 0)

    def test_jd_market_large_ranking_entries_stops_on_first_page_without_overflow(self):
        rules = [NON_TRIAL_MARKET_RULE]
        # 1) Generic batch metadata (no category in scope_json/file_name) + >2,500 ranking entries -> 1 page stop_on_first!
        entries = [
            {
                "last_import_batch_id": "mb-1",
                "category": "商用净水设备",
                "period_start": "2026-12-22",
                "period_end": "2026-12-22",
            }
            for _ in range(2600)
        ]
        datasets_entries = {
            "rows_market_import_batches": [
                {
                    "id": "mb-1",
                    "status": "completed",
                    "period_start": "2026-12-22",
                    "period_end": "2026-12-22",
                    "file_name": "ranking_20261222.xlsx",
                    "scope_json": {},
                }
            ],
            "rows_market_ranking_entries": entries,
        }
        pages_1: dict[str, int] = {}
        with (
            _isolated_rules_and_states(rules),
            override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch(
                "urllib.request.urlopen",
                side_effect=self._paginated_dataset_handler(datasets_entries, page_counts=pages_1),
            ),
        ):
            res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
            self.assertEqual(res["counts"]["ok"], 1, res)
            self.assertEqual(res["counts"]["missing"], 0)
            self.assertEqual(pages_1.get("rows_market_ranking_entries", 0), 1)

        # 2) Fast path: batch scope_json matches category -> 0 queries to rows_market_ranking_entries!
        datasets_fast = {
            "rows_market_import_batches": [
                {
                    "id": "mb-2",
                    "status": "completed",
                    "period_start": "2026-12-22",
                    "period_end": "2026-12-22",
                    "file_name": "ranking.xlsx",
                    "scope_json": {"category": "商用净水设备"},
                }
            ],
            "rows_market_ranking_entries": entries,
        }
        pages_2: dict[str, int] = {}
        with (
            _isolated_rules_and_states(rules),
            override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
            patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
            patch(
                "urllib.request.urlopen",
                side_effect=self._paginated_dataset_handler(datasets_fast, page_counts=pages_2),
            ),
        ):
            res_fast = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
            self.assertEqual(res_fast["counts"]["ok"], 1, res_fast)
            self.assertEqual(pages_2.get("rows_market_ranking_entries", 0), 0)

    def test_utc_midnight_timezone_boundaries_for_erp_and_sku_assets_orm_and_http(self):
        from erp_reference.models import ErpReferenceImportBatch

        # Check day 2026-12-23 Beijing = [2026-12-22T16:00:00Z, 2026-12-23T16:00:00Z)
        cases = [
            ("2026-12-22T15:59:59Z", False),
            ("2026-12-22T16:00:00Z", True),
            ("2026-12-23T23:59:59+08:00", True),
            ("2026-12-24T00:00:00+08:00", False),
        ]
        for idx, (ts_str, expected) in enumerate(cases):
            with self.subTest(ts=ts_str, expected=expected):
                ErpReferenceImportBatch.objects.all().delete()
                NetshopImportBatch.objects.all().delete()
                dt_val = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                ErpReferenceImportBatch.objects.create(
                    id=f"erp-tz-{idx}",
                    source_key="products",
                    source_label="货品",
                    file_name="p.xlsx",
                    file_size_bytes=1,
                    file_hash=f"fh-{idx}",
                    raw_file_hash=f"rfh-{idx}",
                    content_hash=f"ch-{idx}",
                    scope_key="sk",
                    sheet_name="Sheet1",
                    status="completed",
                    completed_at=dt_val,
                )
                NetshopImportBatch.objects.create(
                    id=f"ns-tz-{idx}",
                    source="jd_yimei_sku",
                    dataset="yimei_sku",
                    platform="京东",
                    shop_name=self.SHOP,
                    file_name="sku.xlsx",
                    file_size_bytes=1,
                    file_hash=f"nfh-{idx}",
                    raw_file_hash=f"nrfh-{idx}",
                    content_hash=f"nch-{idx}",
                    scope_key=f"nsk-{idx}",
                    status="completed",
                    created_at=ts_str,
                    completed_at=ts_str,
                )
                _bump_netshop_revision(f"tz-{idx}")
                erp_orm, _ = autoimport_daily_gap._check_source_batch_imported(
                    {"chain": "jackyun_daily", "accountKey": "jackyun-main"},
                    "products",
                    check_date=self.CHECK,
                    data_day=date(2026, 12, 22),
                    jd_stores={},
                    tmall_stores={},
                    selfop_accounts={},
                    market_categories={},
                )
                sku_orm, _ = autoimport_daily_gap._check_source_batch_imported(
                    {"chain": "jd_products", "accountKey": "jd-yiyong-director"},
                    "sku_assets",
                    check_date=self.CHECK,
                    data_day=date(2026, 12, 22),
                    jd_stores={"jd-yiyong-director": {"shopName": self.SHOP}},
                    tmall_stores={},
                    selfop_accounts={},
                    market_categories={},
                )
                self.assertEqual(erp_orm, expected)
                self.assertEqual(sku_orm, expected)

                tz_datasets = {
                    "rows_erp_reference_import_batches_pg": [
                        {"id": f"erp-tz-{idx}", "source_key": "products", "status": "completed", "completed_at": ts_str, "created_at": ts_str}
                    ],
                    "rows_netshop_import_batches": [
                        {
                            "id": f"ns-tz-{idx}",
                            "source": "jd_yimei_sku",
                            "dataset": "yimei_sku",
                            "shop_name": self.SHOP,
                            "status": "completed",
                            "completed_at": ts_str,
                            "created_at": ts_str,
                        }
                    ],
                }
                with (
                    override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
                    patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
                    patch(
                        "urllib.request.urlopen",
                        side_effect=self._paginated_dataset_handler(tz_datasets, page_counts={}),
                    ),
                ):
                    erp_http, _ = autoimport_daily_gap._check_source_batch_imported(
                        {"chain": "jackyun_daily", "accountKey": "jackyun-main"},
                        "products",
                        check_date=self.CHECK,
                        data_day=date(2026, 12, 22),
                        jd_stores={},
                        tmall_stores={},
                        selfop_accounts={},
                        market_categories={},
                    )
                    sku_http, _ = autoimport_daily_gap._check_source_batch_imported(
                        {"chain": "jd_products", "accountKey": "jd-yiyong-director"},
                        "sku_assets",
                        check_date=self.CHECK,
                        data_day=date(2026, 12, 22),
                        jd_stores={"jd-yiyong-director": {"shopName": self.SHOP}},
                        tmall_stores={},
                        selfop_accounts={},
                        market_categories={},
                    )
                    self.assertEqual(erp_http, expected)
                    self.assertEqual(sku_http, expected)

    def test_snapshot_duplicate_task_succeeded_stays_ok_with_large_history_in_orm_and_http(self):
        rules = [
            {
                "ruleKey": "jackyun-daily",
                "chain": "jackyun_daily",
                "accountKey": "jackyun-main",
                "browserGroup": "jackyun",
                "sources": ["products", "combos"],
                "schedule": {"kind": "daily", "at": "00:10"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
            {
                "ruleKey": "jd-products-equipment-daily",
                "chain": "jd_products",
                "accountKey": "jd-yiyong-director",
                "browserGroup": "jd",
                "sources": ["sku_assets"],
                "schedule": {"kind": "daily", "at": "10:00"},
                "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 6},
                "enabled": True,
                "trial": False,
            },
        ]
        jy_run = AutomationLogicalRun.objects.create(
            chain_key="jackyun_daily",
            subject_key="jackyun-main",
            plan_date=self.CHECK,
            trigger_source="schedule",
            overall_status="failed",
            plan_summary={"ruleKey": "jackyun-daily", "finalOutcome": "failed"},
        )
        jy_mods = [
            AutomationModuleResult.objects.create(
                logical_run=jy_run,
                module_key=f"jackyun_daily.{src}",
                subject_key="jackyun-main",
                dataset=src,
                date_range=self.CHECK.isoformat(),
                import_status="failed",
                business_state="gap_remaining",
                evidence_source="error",
            )
            for src in ("products", "combos")
        ]
        jd_run = AutomationLogicalRun.objects.create(
            chain_key="jd_products",
            subject_key="jd-yiyong-director",
            plan_date=self.CHECK,
            trigger_source="schedule",
            overall_status="failed",
            plan_summary={"ruleKey": "jd-products-equipment-daily", "finalOutcome": "failed"},
        )
        jd_mod = AutomationModuleResult.objects.create(
            logical_run=jd_run,
            module_key="jd_products.sku_assets",
            subject_key="jd-yiyong-director",
            dataset="sku_assets",
            date_range=self.CHECK.isoformat(),
            import_status="failed",
            business_state="gap_remaining",
            evidence_source="error",
        )

        # >2,500 historical batches, NO batch today:
        # 1) When task_succeeded=False, split-role ai_writer HTTP queries bounded batch datasets and reports missing=3.
        datasets = self._build_large_historical_datasets(days_offset=1)
        page_counts_fail: dict[str, int] = {}
        wf_hits_fail: dict[str, int] = {}
        with _isolated_rules_and_states(rules):
            with (
                override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
                patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
                patch(
                    "urllib.request.urlopen",
                    side_effect=self._paginated_dataset_handler(
                        datasets,
                        page_counts=page_counts_fail,
                        use_real_workflow_query=True,
                        workflow_hits=wf_hits_fail,
                    ),
                ),
            ):
                http_fail = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
                self.assertEqual((http_fail["counts"]["ok"], http_fail["counts"]["missing"]), (0, 3))
                self.assertGreater(wf_hits_fail.get("runs", 0), 0)
                self.assertGreater(wf_hits_fail.get("module_results", 0), 0)
                self.assertGreater(page_counts_fail.get("rows_erp_reference_import_batches_pg", 0), 0)
                self.assertLessEqual(page_counts_fail.get("rows_erp_reference_import_batches_pg", 0), 4)
                self.assertGreater(page_counts_fail.get("rows_netshop_import_batches", 0), 0)
                self.assertLessEqual(page_counts_fail.get("rows_netshop_import_batches", 0), 4)

        # 2) When task_succeeded=True with evidence_source="duplicate", BOTH ORM and ai_writer HTTP judge ok=3!
        jy_run.overall_status = "finished"
        jy_run.plan_summary = {"ruleKey": "jackyun-daily", "finalOutcome": "finished"}
        jy_run.save(update_fields=["overall_status", "plan_summary"])
        jd_run.overall_status = "finished"
        jd_run.plan_summary = {"ruleKey": "jd-products-equipment-daily", "finalOutcome": "finished"}
        jd_run.save(update_fields=["overall_status", "plan_summary"])
        for mod in (*jy_mods, jd_mod):
            mod.import_status = "succeeded"
            mod.business_state = "verified"
            mod.evidence_source = "duplicate"
            mod.save(update_fields=["import_status", "business_state", "evidence_source"])

        page_counts_ok: dict[str, int] = {}
        wf_hits_ok: dict[str, int] = {}
        with _isolated_rules_and_states(rules):
            orm_res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
            self.assertEqual((orm_res["counts"]["ok"], orm_res["counts"]["missing"]), (3, 0), orm_res["gaps"])
            with (
                override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
                patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
                patch(
                    "urllib.request.urlopen",
                    side_effect=self._paginated_dataset_handler(
                        datasets,
                        page_counts=page_counts_ok,
                        use_real_workflow_query=True,
                        workflow_hits=wf_hits_ok,
                    ),
                ),
            ):
                http_res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=self.NOW, dry_run=True)
                self.assertEqual((http_res["counts"]["ok"], http_res["counts"]["missing"]), (3, 0), http_res["gaps"])
                self.assertEqual(http_res["dailyText"], orm_res["dailyText"])
                self.assertGreater(wf_hits_ok.get("runs", 0), 0)
                self.assertGreater(wf_hits_ok.get("module_results", 0), 0)

    def test_split_role_http_and_orm_retry_and_queue_states_are_identical(self):
        from workflow.automation_models import AutomationAttempt

        rule = {
            "ruleKey": "jd-products-equipment-daily",
            "chain": "jd_products",
            "accountKey": "jd-yiyong-director",
            "browserGroup": "jd",
            "sources": ["sku_daily", "spu_daily"],
            "schedule": {"kind": "daily", "at": "10:00"},
            "retry": {"intervalMinutes": 60, "until": "23:00", "maxAttempts": 2},
            "enabled": True,
            "trial": False,
        }
        empty_datasets = {"rows_netshop_import_batches": []}

        def _compare_orm_and_http(*, now: datetime | None = None):
            eval_now = now or self.NOW
            wf_hits: dict[str, int] = {}
            with _isolated_rules_and_states([rule]):
                orm_res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=eval_now, dry_run=True)
                with (
                    override_settings(DJANGO_PROCESS_ROLE="ai_writer"),
                    patch.dict(os.environ, {"TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET}),
                    patch(
                        "urllib.request.urlopen",
                        side_effect=self._paginated_dataset_handler(
                            empty_datasets,
                            page_counts={},
                            use_real_workflow_query=True,
                            workflow_hits=wf_hits,
                        ),
                    ),
                ):
                    http_res = autoimport_daily_gap.run_daily_gap_reconcile(self.CHECK, now=eval_now, dry_run=True)
            # Prove _load_schedule_runs_for_day._http() actually executed over HTTP!
            self.assertGreater(wf_hits.get("runs", 0), 0)
            self.assertGreater(wf_hits.get("module_results", 0), 0)
            self.assertEqual(http_res["gaps"], orm_res["gaps"])
            self.assertEqual(http_res["dailyText"], orm_res["dailyText"])
            return orm_res, http_res

        # Case 1a: pending_claim with no notBeforeAt -> fetching=True, retryAt=""
        AutomationLogicalRun.objects.all().delete()
        r1 = AutomationLogicalRun.objects.create(
            chain_key="jd_products",
            subject_key="jd-yiyong-director",
            plan_date=self.CHECK,
            trigger_source="schedule",
            overall_status="pending_claim",
            plan_summary={"ruleKey": rule["ruleKey"], "notBeforeAt": None},
        )
        for src in ("sku_daily", "spu_daily"):
            AutomationModuleResult.objects.create(
                logical_run=r1, module_key=f"jd_products.{src}", subject_key="jd-yiyong-director",
                dataset=src, date_range=self.CHECK.isoformat(),
            )
        orm_1a, _ = _compare_orm_and_http()
        self.assertTrue(all(g["fetching"] and g["retryAt"] == "" for g in orm_1a["gaps"]))
        self.assertIn("正在取：", orm_1a["dailyText"])

        # Case 1b: pending_claim with notBeforeAt <= now -> fetching=True, retryAt=""
        r1.plan_summary = {"ruleKey": rule["ruleKey"], "notBeforeAt": _beijing(2026, 12, 23, 12, 20).isoformat()}
        r1.save(update_fields=["plan_summary"])
        orm_1b, _ = _compare_orm_and_http()
        self.assertTrue(all(g["fetching"] and g["retryAt"] == "" for g in orm_1b["gaps"]))
        self.assertIn("正在取：", orm_1b["dailyText"])

        # Case 1c: pending_claim with naive notBeforeAt (missing tz) -> ignored like autoimport._not_before_at
        r1.plan_summary = {"ruleKey": rule["ruleKey"], "notBeforeAt": "2026-12-23T12:35:00"}
        r1.save(update_fields=["plan_summary"])
        orm_1c, _ = _compare_orm_and_http()
        self.assertTrue(all(g["fetching"] and g["retryAt"] == "" for g in orm_1c["gaps"]))

        # Case 2: pending_claim with notBeforeAt > now (12:35 Beijing; even though wall-clock > 2026-12-23,
        # rawNotBeforeAt keeps the original timestamp so HTTP matches ORM!)
        r1.plan_summary = {"ruleKey": rule["ruleKey"], "notBeforeAt": _beijing(2026, 12, 23, 12, 35).isoformat()}
        r1.save(update_fields=["plan_summary"])
        orm_2, _ = _compare_orm_and_http()
        self.assertTrue(all((not g["fetching"]) and g["retryAt"] == "12:35" for g in orm_2["gaps"]))
        self.assertIn("系统 12:35 会再取一次", orm_2["dailyText"])

        # Case 3a: finished + partial with 1 counted attempt (< maxAttempts=2), lastFinishedAt=12:15 -> retryAt=13:15;
        # sku_daily is verified (must NOT enter retry_sources even without DB batch), spu_daily failed (retryAt=13:15)
        AutomationLogicalRun.objects.all().delete()
        r3 = AutomationLogicalRun.objects.create(
            chain_key="jd_products",
            subject_key="jd-yiyong-director",
            plan_date=self.CHECK,
            trigger_source="schedule",
            overall_status="finished",
            plan_summary={
                "ruleKey": rule["ruleKey"],
                "finalOutcome": "partial",
                "sourceErrors": {"spu_daily": "TEMP_TIMEOUT"},
            },
        )
        AutomationAttempt.objects.create(
            logical_run=r3,
            stage="claim",
            started_at=_beijing(2026, 12, 23, 12, 10),
            finished_at=_beijing(2026, 12, 23, 12, 15),
            error_class="TEMP_TIMEOUT",
        )
        AutomationModuleResult.objects.create(
            logical_run=r3, module_key="jd_products.sku_daily", subject_key="jd-yiyong-director",
            dataset="sku_daily", date_range=self.CHECK.isoformat(),
            import_status="failed", business_state="verified",
        )
        AutomationModuleResult.objects.create(
            logical_run=r3, module_key="jd_products.spu_daily", subject_key="jd-yiyong-director",
            dataset="spu_daily", date_range=self.CHECK.isoformat(),
            import_status="failed", business_state="gap_remaining",
        )
        orm_3, _ = _compare_orm_and_http()
        by_src_3 = {g["source"]: g for g in orm_3["gaps"]}
        self.assertEqual(by_src_3["sku_daily"]["retryAt"], "")
        self.assertEqual(by_src_3["spu_daily"]["retryAt"], "13:15")
        self.assertEqual(by_src_3["spu_daily"]["errorClass"], "TEMP_TIMEOUT")
        self.assertIn("系统 13:15 会再取一次", orm_3["dailyText"])

        # Case 3b: ABANDONED_LOCK_BUSY attempts do NOT count toward countedAttemptCount -> still retries at 13:15!
        for seq in range(2):
            AutomationAttempt.objects.create(
                logical_run=r3,
                stage="claim",
                started_at=_beijing(2026, 12, 23, 12, 11 + seq),
                finished_at=_beijing(2026, 12, 23, 12, 12 + seq),
                error_class="ABANDONED_LOCK_BUSY",
            )
        orm_3b, _ = _compare_orm_and_http()
        by_src_3b = {g["source"]: g for g in orm_3b["gaps"]}
        self.assertEqual(by_src_3b["spu_daily"]["retryAt"], "13:15")

        # Case 4a: trialPausedToday=True -> retryAt=""
        r3.plan_summary = {**r3.plan_summary, "trialPausedToday": True}
        r3.save(update_fields=["plan_summary"])
        orm_4a, _ = _compare_orm_and_http()
        self.assertTrue(all(g["retryAt"] == "" and not g["fetching"] for g in orm_4a["gaps"]))

        # Case 4b: countedAttemptCount >= maxAttempts (2) -> retryAt=""
        r3.overall_status = "failed"
        r3.plan_summary = {"ruleKey": rule["ruleKey"], "finalOutcome": "failed"}
        r3.save(update_fields=["overall_status", "plan_summary"])
        AutomationAttempt.objects.create(
            logical_run=r3,
            stage="claim",
            started_at=_beijing(2026, 12, 23, 12, 20),
            finished_at=_beijing(2026, 12, 23, 12, 25),
            error_class="TEMP_TIMEOUT",
        )
        orm_4b, _ = _compare_orm_and_http()
        self.assertTrue(all(g["retryAt"] == "" and not g["fetching"] for g in orm_4b["gaps"]))

        # Case 5: running -> fetching=True, retryAt=""
        r3.overall_status = "running"
        r3.save(update_fields=["overall_status"])
        orm_5, _ = _compare_orm_and_http()
        self.assertTrue(all(g["fetching"] and g["retryAt"] == "" for g in orm_5["gaps"]))
        self.assertIn("正在取：", orm_5["dailyText"])

        # Case 6: needs_human -> fetching=False, retryAt=""
        r3.overall_status = "needs_human"
        r3.plan_summary = {"ruleKey": rule["ruleKey"], "needsHumanReason": "JD_PRODUCTS_LOGIN_MANUAL_ACTION"}
        r3.save(update_fields=["overall_status", "plan_summary"])
        orm_6, _ = _compare_orm_and_http()
        self.assertTrue(all((not g["fetching"]) and g["retryAt"] == "" for g in orm_6["gaps"]))

        # Case 7a: next retry time reaches/exceeds retry.until (22:15 + 60m = 23:15 >= 23:00) -> retryAt=""
        AutomationLogicalRun.objects.all().delete()
        r7 = AutomationLogicalRun.objects.create(
            chain_key="jd_products",
            subject_key="jd-yiyong-director",
            plan_date=self.CHECK,
            trigger_source="schedule",
            overall_status="failed",
            plan_summary={"ruleKey": rule["ruleKey"], "finalOutcome": "failed"},
        )
        att7 = AutomationAttempt.objects.create(
            logical_run=r7,
            stage="claim",
            started_at=_beijing(2026, 12, 23, 22, 10),
            finished_at=_beijing(2026, 12, 23, 22, 15),
            error_class="TEMP_TIMEOUT",
        )
        for src in ("sku_daily", "spu_daily"):
            AutomationModuleResult.objects.create(
                logical_run=r7, module_key=f"jd_products.{src}", subject_key="jd-yiyong-director",
                dataset=src, date_range=self.CHECK.isoformat(),
                import_status="failed", business_state="gap_remaining",
            )
        orm_7a, _ = _compare_orm_and_http(now=_beijing(2026, 12, 23, 22, 30))
        self.assertTrue(all((not g["fetching"]) and g["retryAt"] == "" for g in orm_7a["gaps"]))

        # Case 7b: next retry time crosses midnight (23:30 + 60m = 2026-12-24 00:30, local.date() != plan_date) -> retryAt=""
        att7.finished_at = _beijing(2026, 12, 23, 23, 30)
        att7.save(update_fields=["finished_at"])
        orm_7b, _ = _compare_orm_and_http(now=_beijing(2026, 12, 23, 23, 40))
        self.assertTrue(all((not g["fetching"]) and g["retryAt"] == "" for g in orm_7b["gaps"]))

    def test_workflow_paginated_items_fetches_multiple_pages_and_fails_closed_on_truncation(self):
        calls: list[dict] = []

        def _fake_get(domain, path, query_params=None):
            calls.append(dict(query_params or {}))
            page = int((query_params or {}).get("page") or "1")
            if page == 1:
                return {"items": [{"id": "1"}], "pagination": {"truncated": True}}
            return {"items": [{"id": "2"}], "pagination": {"truncated": False}}

        with patch.object(autoimport_daily_gap, "_get_reader_json", side_effect=_fake_get):
            rows = autoimport_daily_gap._get_workflow_paginated_items("/api/workflow/automation-runs", max_pages=3)
        self.assertEqual(rows, [{"id": "1"}, {"id": "2"}])
        self.assertEqual([c["page"] for c in calls], ["1", "2"])

        with patch.object(
            autoimport_daily_gap,
            "_get_reader_json",
            return_value={"items": [{"id": "x"}], "pagination": {"truncated": True}},
        ):
            with self.assertRaises(RuntimeError):
                autoimport_daily_gap._get_workflow_paginated_items("/api/workflow/automation-runs", max_pages=2)


class AutoimportLoopbackNoProxyTests(SimpleTestCase):
    def test_loopback_requests_bypass_poisoned_http_proxy(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading

        seen_paths: list[str] = []

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, body: dict) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                seen_paths.append(f"GET {self.path}")
                self._send_json({"ok": True, "items": [{"id": "run-1"}]})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                _ = self.rfile.read(length)
                seen_paths.append(f"POST {self.path}")
                if self.path == "/api/ai/dataset-records":
                    self._send_json({"rows": [{"id": "row-1"}], "hasMore": False})
                else:
                    self._send_json({"data": {"ok": True, "truncated": False}})

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://127.0.0.1:1",
                    "http_proxy": "http://127.0.0.1:1",
                    "ALL_PROXY": "http://127.0.0.1:1",
                    "TERUISI_DJANGO_INTERNAL_SECRET": TEST_SECRET,
                    "TERUISI_DJANGO_WORKFLOW_READER_BASE_URL": base,
                    "TERUISI_DJANGO_NETSHOP_READER_BASE_URL": base,
                    "TERUISI_DJANGO_SALES_READER_BASE_URL": base,
                },
            ):
                got = autoimport_daily_gap._get_reader_json("workflow", "/api/workflow/automation-runs", {"page": "1"})
                rows = autoimport_daily_gap._query_dataset_records_all(
                    "netshop",
                    "rows_netshop_import_batches",
                    columns=["id"],
                )
                ns = autoimport_daily_gap._post_netshop_consumer({"operation": "ping"})
                sl = autoimport_daily_gap._post_sales_consumer({"operation": "ping"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertEqual(got["items"], [{"id": "run-1"}])
        self.assertEqual(rows, [{"id": "row-1"}])
        self.assertTrue(ns["ok"])
        self.assertTrue(sl["ok"])
        self.assertEqual(
            seen_paths,
            [
                "GET /api/workflow/automation-runs?page=1",
                "POST /api/ai/dataset-records",
                "POST /api/netshop/consumers/query",
                "POST /api/sales/consumers/query",
            ],
        )
        self.assertFalse(hasattr(autoimport_daily_gap, "_is_split_workflow_role"))
        self.assertEqual(
            autoimport_daily_gap._owning_roles_for_domain("sales"),
            {"development", "reader", "sales_writer"},
        )
