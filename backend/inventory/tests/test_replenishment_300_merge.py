"""300 款跨供应商合单与大批量防回归/对抗测试套件。"""
from __future__ import annotations

from datetime import date
from unittest.mock import patch
import uuid

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from inventory import arrivals, dingtalk_group_message as group_msg
from inventory import replenishment_image as image
from inventory import replenishment_reply as reply
from inventory import replenishment_review as review
from inventory import replenishment_run as run
from inventory import replenishment_submit as submit
from inventory.errors import InventoryApiError
from inventory.models import (
    InventoryArrivalState,
    InventoryImportScopeHead,
    ReplenishmentGroupDelivery,
    ReplenishmentPlanItem,
    ReplenishmentSubmission,
)
from inventory.tests.test_dingtalk_group_message import FakeGroupGateway
from inventory.tests.test_replenishment_image import Cells, item as image_item, snapshot as image_snapshot
from inventory.tests.test_replenishment_review import ReviewCase
from inventory.tests.test_replenishment_run import ACTOR, RunCase
from sales.auth import Principal


class FormatAndImageTierTests(SimpleTestCase):
    def test_format_suppliers_and_compact_plan_lines_three_tiers(self):
        self.assertEqual(submit.format_suppliers([]), "")
        self.assertEqual(submit.format_suppliers(["  ", ""]), "")
        self.assertEqual(submit.format_suppliers(["工厂A", "工厂A"]), "工厂A")
        self.assertEqual(submit.format_suppliers(["工厂A", "工厂B"]), "工厂A、工厂B（共 2 家）")
        self.assertEqual(submit.format_suppliers(["工厂A", "工厂B", "工厂C", "工厂D"]), "工厂A、工厂B 等 4 家")

        # 档 1：原样逐行
        small = [(f"P{i:02d}", 10, "") for i in range(1, 6)]
        t1 = submit.compact_plan_lines(small, budget=1100)
        self.assertEqual(t1[0], "  P01｜10 件")
        self.assertEqual(len(t1), 5)

        # 档 2：全量紧凑折行（78 款原样 > 1100 字，紧凑折行 <= 1100 字）
        med = [(f"SKU-{i:03d}", 10, "") for i in range(1, 79)]
        t2 = submit.compact_plan_lines(med, budget=1100)
        t2_text = "\n".join(t2)
        self.assertLessEqual(len(t2_text), 1100)
        self.assertIn("SKU-001×10件", t2_text)
        self.assertIn("SKU-078×10件", t2_text)
        self.assertNotIn("…", t2_text)

        # 档 3：保留全部 tail 非空项 + 核验码 + 严守 budget
        large = [(f"LONG-SKU-{i:03d}", 5, "｜已到 2 件" if i in (7, 199) else "") for i in range(1, 301)]
        t3 = submit.compact_plan_lines(large, budget=1100, digest_hex="abcdef0123456789")
        t3_text = "\n".join(t3)
        self.assertLessEqual(len(t3_text), 1100)
        self.assertIn("LONG-SKU-007", t3_text)
        self.assertIn("LONG-SKU-199", t3_text)
        self.assertIn("已到 2 件", t3_text)
        self.assertIn("LONG-SKU-300×5件", t3_text)
        self.assertIn("共 300 个货品，合计 1500 件，核验码 abcdef012345", t3_text)

    def test_image_dynamic_paging_and_multi_supplier_column(self):
        for count, per_page, pages_expected in (
            (1, 15, 0), (2, 15, 1), (15, 15, 1), (16, 15, 2), (30, 15, 2),
            (31, 30, 2), (60, 30, 2), (120, 30, 4), (121, 40, 4), (300, 40, 8),
        ):
            with self.subTest(count=count):
                self.assertEqual(image.rows_per_image(count), per_page)
                self.assertEqual(image.page_count(count), pages_expected)

        # 单供应商不显示供应商列
        single_rows = [image_item(i, supplier="工厂A") for i in range(3)]
        (single_page,) = image.pages(image_snapshot(rows=single_rows, supplier="工厂A"), "2026-12-30 12:00")
        self.assertNotIn("供应商", Cells(single_page.html).rows[0][1])

        # 300 款跨 4 厂 -> 8 张图，每张含供应商列且高度安全
        suppliers = ("工厂A", "工厂B", "工厂C", "工厂D")
        rows_300 = [image_item(i, supplier=suppliers[i % 4]) for i in range(300)]
        pages = image.pages(
            image_snapshot(rows=rows_300, supplier="工厂A、工厂B 等 4 家"), "2026-12-30 12:00",
        )
        self.assertEqual(len(pages), 8)
        header = Cells(pages[0].html).rows[0][1]
        self.assertEqual(header[header.index("货品名称") + 1], "供应商")
        self.assertIn("td.c-productName,td.c-supplier,td.c-notes{text-align:left}", pages[0].html)
        shown = [cells for page in pages for cells in Cells(page.html).body()]
        self.assertEqual(len(shown), 300)
        for page in pages:
            self.assertLess(page.height, 16_384 // 2)

        # 40 行超长供应商+备注也保持在渲染高度上限内
        long_rows = [image_item(i, supplier=f"很长的供应商名字{i % 2}" * 8, notes="长" * 500) for i in range(121)]
        long_pages = image.pages(image_snapshot(rows=long_rows, supplier="多厂"), "2026-12-30 12:00")
        self.assertEqual(len(long_pages), 4)
        for page in long_pages:
            self.assertLess(page.height, 16_384 // 2)


class GroupMessageThreeTiersTests(RunCase):
    def _make_plans(self, count: int, *, suppliers: tuple[str, ...], code_prefix: str = "P"):
        plans = []
        for idx in range(count):
            plans.append(ReplenishmentPlanItem.objects.create(
                id=str(uuid.uuid4()),
                source_batch_id="batch-1",
                product_code=f"{code_prefix}-{idx + 1:03d}",
                product_name=f"货品名称{idx + 1}",
                brand="志高",
                category="净水设备",
                supplier=suppliers[idx % len(suppliers)],
                warehouse="广东仓",
                buyer="梁家明",
                operator_name="胡博",
                department="志高项目组",
                plan_type="日常备货",
                order_date=date(2026, 12, 30),
                expected_arrival_date=date(2027, 1, 10),
                requires_inspection=False,
                current_stock_quantity=5,
                sales_30d_quantity=10,
                suggested_quantity=10,
                planned_quantity=10,
                coverage_days_tenths=300,
                notes="",
                reason="测试",
                status="confirmed",
            ))
        return plans

    def test_default_limit_stays_50_while_explicit_300_uses_tier2_and_tier3(self):
        gw = FakeGroupGateway()
        plans_51 = self._make_plans(51, suppliers=("工厂A",))
        with self.assertRaisesMessage(InventoryApiError, "1 到 50"):
            group_msg.build_group_preview(
                [p.id for p in plans_51],
                group_msg.APPROVED_GROUP_NAME,
                group_msg.APPROVED_ROBOT_NAME,
                gateway=gw,
            )

        # 档 2：250 款常规短编码跨 4 厂 -> 原样超 4600 字，退档 2 全量紧凑且不省略
        plans_250 = self._make_plans(250, suppliers=("工厂A", "工厂B", "工厂C", "工厂D"), code_prefix="S")
        preview_t2 = group_msg.build_group_preview(
            [p.id for p in plans_250],
            group_msg.APPROVED_GROUP_NAME,
            group_msg.APPROVED_ROBOT_NAME,
            gateway=gw,
            footer="审批：备货3021（250 个货品），审批中，通过后再下单",
            max_plan_count=300,
        )
        msg2, prov2 = str(preview_t2["message"]), str(preview_t2["_providerMessage"])
        self.assertLessEqual(len(msg2), group_msg.GROUP_MARKDOWN_MAX_CHARS)
        self.assertLessEqual(len(prov2), group_msg.GROUP_MARKDOWN_MAX_CHARS)
        self.assertLessEqual(len(msg2.encode("utf-8")), group_msg.GROUP_MARKDOWN_MAX_BYTES)
        self.assertLessEqual(len(prov2.encode("utf-8")), group_msg.GROUP_MARKDOWN_MAX_BYTES)
        self.assertIn("S-001×10台", msg2)
        self.assertIn("S-250×10台", msg2)
        self.assertNotIn("本厂其余", msg2)

        # 档 3：300 款 40 字符超长编码跨 4 厂 -> 展示版与实发版严格同档同 K，严守字符和字节双上限
        long_prefix = "ULTRA-LONG-PRODUCT-CODE-20261230-XYZ"
        plans_300 = self._make_plans(300, suppliers=("工厂甲", "工厂乙", "工厂丙", "工厂丁"), code_prefix=long_prefix)
        preview_t3 = group_msg.build_group_preview(
            [p.id for p in plans_300],
            group_msg.APPROVED_GROUP_NAME,
            group_msg.APPROVED_ROBOT_NAME,
            gateway=gw,
            header="重新提交，以这条为准",
            footer="审批：备货3021（300 个货品），审批中，通过后再下单",
            max_plan_count=300,
        )
        msg3, prov3 = str(preview_t3["message"]), str(preview_t3["_providerMessage"])
        for text in (msg3, prov3):
            self.assertLessEqual(len(text), group_msg.GROUP_MARKDOWN_MAX_CHARS)
            self.assertLessEqual(len(text.encode("utf-8")), group_msg.GROUP_MARKDOWN_MAX_BYTES)
            self.assertIn("重新提交，以这条为准", text)
            self.assertIn("审批：备货3021（300 个货品），审批中，通过后再下单", text)
            for sup in ("工厂甲", "工厂乙", "工厂丙", "工厂丁"):
                self.assertIn(f"**▸ {sup}（75 条，合计 750 台）**", text)
            self.assertIn("本厂其余", text)
        self.assertEqual(msg3.count("×10台"), prov3.count("×10台"))

        # 极端多供应商：120 家独立供应商仍严守上限
        extreme_suppliers = tuple(f"超长名称合作供应商有限公司第{i:03d}号" for i in range(120))
        plans_ext = self._make_plans(120, suppliers=extreme_suppliers, code_prefix="EXT-LONG-CODE-1234567890")
        preview_ext = group_msg.build_group_preview(
            [p.id for p in plans_ext],
            group_msg.APPROVED_GROUP_NAME,
            group_msg.APPROVED_ROBOT_NAME,
            gateway=gw,
            footer="审批：备货3021（120 个货品），审批中，通过后再下单",
            max_plan_count=300,
        )
        for text in (str(preview_ext["message"]), str(preview_ext["_providerMessage"])):
            self.assertLessEqual(len(text), group_msg.GROUP_MARKDOWN_MAX_CHARS)
            self.assertLessEqual(len(text.encode("utf-8")), group_msg.GROUP_MARKDOWN_MAX_BYTES)


class EndToEnd300AndAdversarialTests(ReviewCase):
    def _create_300_plans(self, *, count: int = 300, prefix: str = "P"):
        suppliers = ("工厂A", "工厂B", "工厂C", "工厂D")
        plans = []
        for idx in range(count):
            plans.append(ReplenishmentPlanItem.objects.create(
                id=str(uuid.uuid4()),
                source_batch_id="batch-1",
                product_code=f"{prefix}{idx + 1:03d}",
                product_name=f"测试货品{idx + 1}",
                brand="特睿思",
                category="净水设备",
                supplier=suppliers[idx % 4],
                warehouse="广东仓",
                buyer="梁家明",
                operator_name="胡博",
                department="志高项目组",
                plan_type="日常备货",
                order_date=date(2026, 9, 3),
                expected_arrival_date=date(2026, 9, 10),
                requires_inspection=True,
                current_stock_quantity=3,
                sales_30d_quantity=1,
                suggested_quantity=3,
                planned_quantity=3,
                coverage_days_tenths=1800,
                notes="测试备注",
                reason="人工创建",
                status="confirmed",
            ))
        return plans

    def test_300_items_across_4_suppliers_end_to_end_and_608_step_resubmit(self):
        plans = self._create_300_plans(count=300)
        submission = self.submit(plans)
        (approval,) = self.approvals(submission)
        # 300 款跨 4 厂合并为 1 张审批；一次 drive(limit=1000) 直接推到 waiting_click
        submission = self.drive(submission)
        approval.refresh_from_db()
        self.assertEqual((submission.status, approval.status), ("waiting_click", "waiting_click"))
        self.assertEqual(approval.snapshot["common"]["supplier"], "工厂A、工厂B 等 4 家")
        self.assertEqual(approval.snapshot["common"]["suppliers"], ["工厂A", "工厂B", "工厂C", "工厂D"])
        self.assertEqual(len(self.rendered), 8)  # 300 / 40 = 8 张附图

        # 确认 _records 按 100 分片，没有单次请求超 100 个 record-ids
        query_cmds = [cmd for cmd in self.fake.commands if cmd[:3] == ["aitable", "record", "query"] and "--record-ids" in cmd]
        for cmd in query_cmds:
            ids = cmd[cmd.index("--record-ids") + 1].split(",")
            self.assertLessEqual(len(ids), 100)

        # 点主行后完成全部 299 随行回标并发送 1 条群消息
        main_rec = self.main_record(approval)
        self.fake.click(main_rec)
        submission = self.drive(submission)
        approval.refresh_from_db()
        self.assertEqual((submission.status, submission.group_status, approval.status),
                         ("completed", "sent", "launched"))
        self.assertEqual(len(self.group.sends), 1)
        self.assertLessEqual(len(self.group.sends[0]["message"]), group_msg.GROUP_MARKDOWN_MAX_CHARS)
        self.assertEqual(self.fake.cell(self.records(approval)[-1], "approvalStatus"),
                         f"已随 {run.main_no(approval)} 一起提交")

        # 驳回后重新提交：预览卡 <= 1800 字，且 300 clear + 300 sync + 其余步 (~608 步) 一次 drive 跑完！
        self.answer(approval, "审批拒绝")
        self.tick(31)
        resubmit_preview = self.preview({"step": "resubmit", "approvalId": approval.id})
        self.assertLessEqual(len("\n".join(resubmit_preview)), 1800)
        self.assertIn("核验码", "\n".join(resubmit_preview))

        self.act({"step": "resubmit", "approvalId": approval.id}, source_key="resubmit-300")
        again = ReplenishmentSubmission.objects.exclude(id=submission.id).get()
        again = self.drive(again)  # 默认 limit=1000 覆盖 608 步！
        self.assertEqual(again.status, "waiting_click", again.error)

    def test_examine_300_rows_uses_at_most_6_sql_queries(self):
        # 先写入一批已有计划让历史检测真正走完所有表
        existing = self._create_300_plans(count=10, prefix="OLD")
        self.submit(existing, key="old-sub")
        payloads = [
            {
                "productCode": f"OLD{i + 1:03d}" if i < 10 else f"NEW{i + 1:03d}",
                "productName": f"货品{i + 1}", "brand": "特睿思", "supplier": f"工厂{i % 4}",
                "warehouse": "广东仓", "buyer": "梁家明", "operatorName": "胡博",
                "department": "志高项目组", "planType": "日常备货", "orderDate": "2026-12-30",
                "requiresInspection": False, "currentStockQuantity": 5, "sales30dQuantity": 10,
                "plannedQuantity": 10, "coverageDays": 30.0, "status": "confirmed", "notes": "",
            }
            for i in range(300)
        ]
        with patch.object(run, "switches", return_value={"enabled": True, "systemLaunch": False}), \
                patch.object(run, "approval_table", return_value=self.table), \
                CaptureQueriesContext(connection) as ctx:
            result = run.examine(payloads, allow_repeat=True)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(len(result["approvals"]), 1)
        self.assertEqual(len(result["approvals"][0]["suppliers"]), 4)
        self.assertLessEqual(len(ctx.captured_queries), 6, f"Expected <=6 SQL queries, got {len(ctx.captured_queries)}")

    def test_mismatched_plans_avoids_n_plus_1_and_detects_single_tampered_row(self):
        plans = self._create_300_plans(count=250, prefix="M")
        submission = self.drive(self.submit(plans))
        (approval,) = self.approvals(submission)
        items = run.items_of(approval)
        plans = run._plans_of(items)
        target_rec = items[248].record_id
        self.fake.set_cell(target_rec, "plannedQuantity", 999)

        self.fake.commands.clear()
        engine = self.engine()
        hint = engine.restore_hint(plans)
        query_calls = [cmd for cmd in self.fake.commands if cmd[:3] == ["aitable", "record", "query"]]
        self.assertEqual(len(query_calls), 3)  # ceil(250 / 100) = 3 次，不是 250 次！
        self.assertIn("M249 的数改回 3", hint)

        self.fake.commands.clear()
        diff = engine._differences(approval, items)
        query_calls_diff = [cmd for cmd in self.fake.commands if cmd[:3] == ["aitable", "record", "query"]]
        self.assertLessEqual(len(query_calls_diff), 6)  # read_rows(3) + mismatched_plans(3)
        self.assertIn("M249", diff)

    def test_legacy_snapshot_without_row_supplier_stays_compatible(self):
        submission = self.drive(self.submit(self.plans("P1", "P2")))
        (approval,) = self.approvals(submission)
        items = run.items_of(approval)
        # 模拟升级前存量快照：rows 里没有 "supplier" 键，且附图是按老快照生成的
        legacy_snapshot = {
            **approval.snapshot,
            "common": {k: v for k, v in approval.snapshot["common"].items() if k != "suppliers"},
            "rows": [{k: v for k, v in row.items() if k != "supplier"} for row in approval.snapshot["rows"]],
        }
        approval.snapshot = legacy_snapshot
        approval.save(update_fields=["snapshot"])
        engine = self.engine()
        legacy_names = engine._page_names(approval)
        self.fake.set_cell(items[0].record_id, "attachments", [{"filename": name, "size": 10} for name in legacy_names])
        engine._verify(approval, items)  # 不得误判 DataChanged
        self.assertEqual(engine._differences(approval, items), "")

    def test_300_item_followup_previews_fit_1800_and_cancel_batches_arrivals(self):
        plans = self._create_300_plans(count=300, prefix="F")
        submission = self.drive(self.submit(plans))
        (approval,) = self.approvals(submission)

        # rebuild 预览（模拟未叫人点前的 preparing 状态）<= 1800 字
        run._save(approval, status="preparing", progress={**approval.progress, "askedClick": False})
        rebuild_lines = reply.followup_preview("rebuild", approval.id, ACTOR, engine=self.engine())["lines"]
        self.assertLessEqual(len("\n".join(rebuild_lines)), 1800)
        self.assertIn("核验码", "\n".join(rebuild_lines))

        # relaunch 预览 <= 1800 字
        run._save(approval, status="uncertain")
        relaunch_lines = reply.followup_preview("relaunch", approval.id, ACTOR, engine=self.engine())["lines"]
        self.assertLessEqual(len("\n".join(relaunch_lines)), 1800)

        # 走完发起与发群，测 cancel_plans 预览（只调 1 次 arrivals.describe）与取消（调 refresh_many_before_closing）
        run._save(approval, status="waiting_click", progress={**approval.progress, "askedClick": True})
        self.fake.click(self.main_record(approval))
        submission = self.drive(submission)
        self.answer(approval, "审批拒绝")
        self.tick(31)

        with patch("inventory.arrivals.describe", wraps=arrivals.describe) as spy_desc:
            cancel_lines = self.preview({"step": "cancel_plans", "approvalId": approval.id})
        self.assertEqual(spy_desc.call_count, 1)
        self.assertLessEqual(len("\n".join(cancel_lines)), 1800)
        self.assertIn("核验码", "\n".join(cancel_lines))

        with patch("inventory.arrivals.refresh_many_before_closing") as spy_refresh:
            self.act({"step": "cancel_plans", "approvalId": approval.id})
        spy_refresh.assert_called_once()
        self.assertEqual(len(spy_refresh.call_args.args[1]), 300)

        # resend_group 预览折叠超长群消息 <= 1800 字并保留尾行与核验码
        delivery = ReplenishmentGroupDelivery.objects.get(id=submission.group_delivery_id)
        long_msg = "\n".join([f"SKU-{i:03d} 测试货品，× 10台" for i in range(120)] + ["审批：备货3021（300 个货品），审批中"])
        delivery.message_text = long_msg
        delivery.save(update_fields=["message_text"])
        run._save(submission, status="uncertain", group_status="uncertain")
        resend_lines = reply.followup_preview("resend_group", approval.id, ACTOR, engine=self.engine())["lines"]
        resend_text = "\n".join(resend_lines)
        self.assertLessEqual(len(resend_text), 1800)
        self.assertIn("中间省略", resend_text)
        self.assertIn(delivery.message_sha256[:12], resend_text)
        self.assertIn("审批：备货3021（300 个货品），审批中", resend_text)

    def test_followers_chunk_fallback_and_completed_text_folding(self):
        plans = self._create_300_plans(count=30, prefix="FL")
        submission = self.drive(self.submit(plans))
        (approval,) = self.approvals(submission)
        self.fake.click(self.main_record(approval))
        items = run.items_of(approval)
        engine = self.engine()
        real_mark_many = self.table.mark_many
        calls = {"n": 0}

        def flaky_mark_many(entries):
            calls["n"] += 1
            if calls["n"] == 1:
                raise InventoryApiError("bulk fail", status=503)
            return real_mark_many(entries)

        with patch.object(self.table, "mark_many", side_effect=flaky_mark_many):
            engine.drive(submission.id)
        submission = ReplenishmentSubmission.objects.get(id=submission.id)
        self.assertEqual(submission.status, "completed")
        self.assertEqual(calls["n"], 3)  # 1 整批失败 + 2 子分片 (25 + 4)

        # _completed_text 对超 15 个 unmarked 折叠
        approval.refresh_from_db()
        approval.progress = {**approval.progress, "unmarked": [f"U{i:02d}" for i in range(1, 21)]}
        text = run._completed_text(submission, [approval])
        self.assertIn("U12 等 20 行", text)
        self.assertNotIn("U13", text)

    def test_refresh_many_before_closing_batches_by_25_through_real_sales_validator(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from inventory.models import InventoryImportBatch, InventoryStockLine
        from sales.consumers import validate_consumer_request

        for b_id, snap_date, h_char in (("batch-1", date(2026, 12, 29), "1"), ("batch-2", date(2026, 12, 30), "2")):
            InventoryImportBatch.objects.create(
                id=b_id, dataset="stock", source="test", file_name=f"{b_id}.xlsx",
                file_size_bytes=128, file_hash=h_char * 64, raw_file_hash=h_char * 64,
                content_hash=h_char * 64, scope_key="stock", sheet_name="Sheet1",
                status="completed", snapshot_date=snap_date,
                completed_at=datetime(snap_date.year, snap_date.month, snap_date.day, 0, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
                totals_json={"sourceExportedAt": f"{snap_date.isoformat()}T00:05:00+08:00"},
            )
        InventoryImportScopeHead.objects.update_or_create(
            dataset="stock", defaults={"status": "ready", "current_batch_id": "batch-2", "generation": 1},
        )
        plans = self._create_300_plans(count=30, prefix="ARR")
        for plan in plans:
            plan.order_date = date(2026, 12, 29)
            plan.save(update_fields=["order_date"])
        InventoryStockLine.objects.bulk_create([
            InventoryStockLine(
                batch_id=b_id, row_key=f"广东仓:{p.product_code}", source_row_number=idx + 1,
                snapshot_date=snap_date, warehouse="广东仓", product_code=p.product_code,
                on_hand_quantity=5,
            )
            for b_id, snap_date in (("batch-1", date(2026, 12, 29)), ("batch-2", date(2026, 12, 30)))
            for idx, p in enumerate(plans)
        ])
        # 让所有 30 个货品都处于 stale（InventoryArrivalState 存在且 source_token 过期）
        InventoryArrivalState.objects.create(
            warehouse="广东仓", product_code="ARR001", status="ok",
            rule_version=arrivals.RULE_VERSION, plans_digest="old", source_token="stale-token",
        )
        seen_batch_sizes: list[int] = []

        def fake_execute(principal, req):
            # req 已通过真实 sales.consumers.validate_consumer_request 校验（maximum_items=25）
            seen_batch_sizes.append(len(req["productCodes"]))
            return {"rows": [], "asOfDate": "2026-12-29", "truncated": False}

        principal = Principal(ACTOR, "运营", "operator", None)
        with patch("inventory.arrivals.validate_consumer_request", wraps=validate_consumer_request) as spy_val, \
                patch("inventory.arrivals.execute_consumer_query", side_effect=fake_execute), \
                patch("inventory.arrivals._sales_revision", return_value="rev-1"):
            arrivals.refresh_many_before_closing(principal, plans)

        self.assertEqual(seen_batch_sizes, [25, 5])
        self.assertEqual(spy_val.call_count, 2)
        self.assertEqual(
            InventoryArrivalState.objects.filter(warehouse="广东仓", product_code__startswith="ARR", status="ok").count(),
            30,
        )

    def test_group_message_50_buyers_300_plans_stays_within_char_and_byte_limits(self):
        gw = FakeGroupGateway()
        plans = []
        for idx in range(300):
            plans.append(ReplenishmentPlanItem.objects.create(
                id=str(uuid.uuid4()),
                source_batch_id="batch-1",
                product_code=f"BUY50-LONG-CODE-{idx + 1:03d}",
                product_name=f"大批量跨采购货品{idx + 1}",
                brand="志高",
                category="净水设备",
                supplier=f"战略协作供应商厂第{(idx % 40) + 1:02d}号",
                warehouse="广东仓",
                buyer=f"采购员{(idx % 50) + 1:02d}",
                operator_name="胡博",
                department="志高项目组",
                plan_type="日常备货",
                order_date=date(2026, 12, 30),
                expected_arrival_date=date(2027, 1, 10),
                requires_inspection=False,
                current_stock_quantity=5,
                sales_30d_quantity=10,
                suggested_quantity=10,
                planned_quantity=10,
                coverage_days_tenths=300,
                notes="",
                reason="测试",
                status="confirmed",
            ))
        preview = group_msg.build_group_preview(
            [p.id for p in plans],
            group_msg.APPROVED_GROUP_NAME,
            group_msg.APPROVED_ROBOT_NAME,
            gateway=gw,
            header="备货3021 重新提交，以这条为准",
            footer="审批：备货3021（300 个货品），审批中，通过后再下单",
            max_plan_count=300,
        )
        for text in (str(preview["message"]), str(preview["_providerMessage"])):
            self.assertLessEqual(len(text), group_msg.GROUP_MARKDOWN_MAX_CHARS)
            self.assertLessEqual(len(text.encode("utf-8")), group_msg.GROUP_MARKDOWN_MAX_BYTES)
        self.assertIn("@采购员01", str(preview["message"]))
        self.assertIn("@采购员50", str(preview["message"]))

    def test_resubmit_preview_with_50_sibling_approvals_stays_within_1800(self):
        from inventory.models import ReplenishmentApproval, ReplenishmentApprovalItem

        plans = self._create_300_plans(count=300, prefix="SIB")
        submission = self.drive(self.submit(plans))
        (approval,) = self.approvals(submission)
        self.fake.click(self.main_record(approval))
        submission = self.drive(submission)
        # 在同一 submission 下补充 50 张已发起的兄弟审批以压测 resubmit_header + preview 总长
        sibling_plans = self._create_300_plans(count=50, prefix="OTH")
        for idx, sp in enumerate(sibling_plans, start=2):
            rec_id = f"rec{4000 + idx}"
            self.fake.records[rec_id] = {
                "fldNo": f"备货{4000 + idx}",
                "fldState": "审批通过",
                "fldLink": {"text": "审批单", "link": f"https://example.invalid/{rec_id}"},
            }
            sib = ReplenishmentApproval.objects.create(
                submission_id=submission.id, sequence=idx, main_plan_id=sp.id, mode="click",
                status="launched", approval_status="审批通过", launched_at=self.clock,
                snapshot={"mainNo": f"备货{4000 + idx}", "common": {"supplier": "工厂A"}, "rows": [{"planId": sp.id, "productCode": sp.product_code, "quantity": 3}]},
            )
            ReplenishmentApprovalItem.objects.create(approval_id=sib.id, plan_id=sp.id, position=1, record_id=rec_id, record_no=f"备货{4000 + idx}")
        self.answer(approval, "审批拒绝")
        self.tick(31)
        lines = self.preview({"step": "resubmit", "approvalId": approval.id})
        text = "\n".join(lines)
        self.assertLessEqual(len(text), 1800)
        self.assertIn("等 50 张 不变", text)

    def test_image_render_scales_down_to_1x_when_page_height_exceeds_4096(self):
        scales: list[tuple[int, int]] = []

        def fake_renderer(_html, *, width, height, scale_factor, **_kwargs):
            scales.append((height, scale_factor))
            return b"png", {}

        # 普通页（<= 4096）保持 scale_factor=2
        image.render(image_snapshot(10), "2026-12-30 12:00", renderer=fake_renderer)
        self.assertEqual(len(scales), 1)
        self.assertLessEqual(scales[0][0], 4096)
        self.assertEqual(scales[0][1], 2)

        # 40 行超长备注页（height > 4096）自动降为 scale_factor=1，物理 PNG 高度 <= 8192
        scales.clear()
        tall_rows = [image_item(i, supplier=f"工厂{i % 2}", notes="长" * 600) for i in range(121)]
        image.render(image_snapshot(rows=tall_rows, supplier="工厂0、工厂1（共 2 家）"), "2026-12-30 12:00", renderer=fake_renderer)
        self.assertTrue(any(h > 4096 and s == 1 for h, s in scales), scales)
        for h, s in scales:
            self.assertLessEqual(h * s, 8192)

    def test_group_message_250_buyers_with_28char_user_ids_stays_within_limits(self):
        class LongIdGroupGateway(FakeGroupGateway):
            def preflight(self, group_name, robot_name, buyers):
                return "cid-group-1", "bot-code-1", [f"dinguser_{i:019d}" for i in range(len(buyers))]

        gw = LongIdGroupGateway()
        plans = []
        for idx in range(300):
            plans.append(ReplenishmentPlanItem.objects.create(
                id=str(uuid.uuid4()),
                source_batch_id="batch-1",
                product_code=f"B250-{idx + 1:03d}",
                product_name=f"货品{idx + 1}",
                brand="志高",
                category="净水设备",
                supplier=f"协作厂{(idx % 30) + 1:02d}",
                warehouse="广东仓",
                buyer=f"采购员{(idx % 250) + 1:03d}",
                operator_name="胡博",
                department="志高项目组",
                plan_type="日常备货",
                order_date=date(2026, 12, 30),
                expected_arrival_date=date(2027, 1, 10),
                requires_inspection=False,
                current_stock_quantity=5,
                sales_30d_quantity=10,
                suggested_quantity=10,
                planned_quantity=10,
                coverage_days_tenths=300,
                notes="",
                reason="测试",
                status="confirmed",
            ))
        preview = group_msg.build_group_preview(
            [p.id for p in plans],
            group_msg.APPROVED_GROUP_NAME,
            group_msg.APPROVED_ROBOT_NAME,
            gateway=gw,
            header="备货3021 重新提交，以这条为准",
            footer="审批：备货3021（300 个货品），审批中，通过后再下单",
            max_plan_count=300,
        )
        msg, prov = str(preview["message"]), str(preview["_providerMessage"])
        for text in (msg, prov):
            self.assertLessEqual(len(text), group_msg.GROUP_MARKDOWN_MAX_CHARS)
            self.assertLessEqual(len(text.encode("utf-8")), group_msg.GROUP_MARKDOWN_MAX_BYTES)
        self.assertEqual(len(preview["_userIds"]), 250)
        self.assertIn("等 250 名采购", msg)
        self.assertIn("等 250 名采购", prov)
