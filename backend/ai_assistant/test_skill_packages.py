from __future__ import annotations

import re
import tempfile
from pathlib import Path

from django.test import TestCase

from ai_assistant import skill_packages
from ai_assistant.skill_package_models import AiSkillPackage, AiSkillPackageFile

EXPECTED_SKILL_SLUGS = frozenset({
    # 15 existing skills
    "douyin-competitor-analysis",
    "finance-expense-analysis",
    "inventory-replenishment-analysis",
    "jd-multi-store-pipeline-review",
    "jd-multi-store-switch",
    "jd-negative-review-collection",
    "jd-shop-sku-export",
    "jdsz-product-detail-sku-daily",
    "jdsz-product-detail-spu-daily-import",
    "market-industry-competitor-analysis",
    "planning-report",
    "promotion-diagnosis",
    "sales-category-analysis",
    "tmall-n8n-daily-operations",
    "weekly-report-table-fill",
    # 12 newly absorbed standalone skills
    "cs-inquiry-conversion",
    "deep-research",
    "deliverable-spec",
    "docx",
    "jd-batch-publish",
    "jd-selfop-restock",
    "jd-sku-search-adviser",
    "pdf",
    "pptx",
    "sku-compare-report",
    "spu-color-naming",
    "xlsx",
})

FORBIDDEN_COLLEAGUE_TOOLS = (
    "query_sales",
    "query_shop_daily",
    "query_top_skus",
    "query_traffic_source",
    "query_search_terms",
    "query_price_history",
    "query_profit_estimate",
    "query_market_analysis",
    "query_market_benchmark",
    "query_market_compare",
    "query_market_rank",
    "query_market_sku",
    "query_hot_keywords",
    "query_sku_keyword_rank",
    "query_sku_attrs",
    "query_pricing",
    "query_ad_keywords",
    "query_ad_spend",
    "query_jzt_promotion",
    "query_jzt_breakeven",
    "query_cs_stats",
    "query_cs_funnel",
    "query_cs_chat_insights",
    "query_cs_chat_transcripts",
    "query_jd_selfop_inventory",
    "query_selfop_bulk_monitor",
    "query_own_stock",
    "query_product_monitor",
    "list_shops",
    "resolve_business_term",
    "query_metric_dict",
    "query_unified_category",
    "query_product_knowledge",
    "export_dataset",
    "describe_dataset",
    "sku_media",
    "search_memory",
    "sync_sys",
)

FORBIDDEN_TOOLS_RE = re.compile(r"\b(" + "|".join(FORBIDDEN_COLLEAGUE_TOOLS) + r")\b")
FORBIDDEN_COLLEAGUE_DATASETS_RE = re.compile(
    r"\b("
    r"selfop_stock|selfop_bulk_monitor|sku_attrs|own_stock|stock_age|erp_sales|"
    r"market_month|market_brand_month|market_segment_month|market_rank|"
    r"ad_keywords|shop_daily|pi_netshop_\w+|netshop_sku_attributes"
    r")\b"
)
FORBIDDEN_PARQUET_OR_COMMON_RE = re.compile(
    r"(?:read_parquet|to_parquet|\.parquet\b|\bparquet\b|\bpyarrow\b|common\.xlsx_safe)",
    re.IGNORECASE,
)
FALSE_PREINSTALL_CLAIMS = (
    "`docx` is preinstalled",
    "`pptxgenjs` is preinstalled",
    "Agent 环境里有 `pandoc` 与 `poppler-utils`",
    "from common.xlsx_safe import safe_cell",
)
SECRET_OR_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])sk-[A-Za-z0-9]{16,}|/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+)"
)


class LocalSkillPackagesAlignmentTests(TestCase):
    def test_discover_all_27_local_skills_within_limits(self):
        packages = skill_packages.discover_local_skill_packages(strict=True)
        slugs = {pkg["slug"] for pkg in packages}
        self.assertEqual(len(packages), 27)
        self.assertEqual(slugs, EXPECTED_SKILL_SLUGS)
        self.assertNotIn("pe", slugs)

        for pkg in packages:
            entries = pkg["entries"]
            self.assertLessEqual(len(entries), skill_packages.MAX_PACKAGE_FILES, pkg["slug"])
            self.assertLessEqual(pkg["totalBytes"], skill_packages.MAX_PACKAGE_TOTAL_BYTES, pkg["slug"])
            for entry in entries:
                self.assertLessEqual(entry["sizeBytes"], skill_packages.MAX_SINGLE_FILE_BYTES, entry["relativePath"])
            self.assertTrue(pkg["frontmatter"].get("name"), f"{pkg['slug']} missing frontmatter name")
            self.assertTrue(pkg["frontmatter"].get("description"), f"{pkg['slug']} missing frontmatter description")

        by_slug = {pkg["slug"]: pkg for pkg in packages}
        docx_paths = {e["relativePath"]: e["fileRole"] for e in by_slug["docx"]["entries"]}
        self.assertEqual(docx_paths.get("NOTICE"), "reference")
        self.assertEqual(docx_paths.get("scripts/templates/comments.xml"), "data")
        self.assertEqual(docx_paths.get("scripts/office/schemas/ISO-IEC29500-4_2016/wml.xsd"), "data")

        spec_paths = {e["relativePath"]: e["fileRole"] for e in by_slug["deliverable-spec"]["entries"]}
        self.assertEqual(spec_paths.get("scripts/vendor/echarts.min.js"), "script")
        self.assertEqual(spec_paths.get("scripts/report_kit.py"), "script")
        self.assertEqual(spec_paths.get("references/report_kit_metrics.json"), "data")

        batch_scripts = sorted(
            e["relativePath"] for e in by_slug["jd-batch-publish"]["entries"] if e["fileRole"] == "script"
        )
        self.assertEqual(
            batch_scripts,
            [
                "scripts/build_pkg.py",
                "scripts/inspect_template.py",
                "scripts/jdpub.py",
                "scripts/scan_images.py",
                "scripts/unpack.py",
                "scripts/verify_pkg.py",
            ],
        )

    def test_sync_local_skills_and_materialize_all_27(self):
        first = skill_packages.sync_local_skills(actor_email="admin@teruisi.local", dry_run=False)
        self.assertEqual(first["found"], 27)
        self.assertEqual(first["created"], 27)
        self.assertEqual(AiSkillPackage.objects.count(), 27)

        second = skill_packages.sync_local_skills(actor_email="admin@teruisi.local", dry_run=False)
        self.assertEqual(second["unchanged"], 27)
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["updated"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            manifest = skill_packages.materialize_enabled_packages(Path(tmp))
            self.assertEqual(manifest["packageCount"], 27)
            self.assertTrue((Path(tmp) / "docx" / "NOTICE").is_file())
            self.assertTrue((Path(tmp) / "docx" / "scripts" / "templates" / "comments.xml").is_file())
            self.assertTrue(
                (Path(tmp) / "docx" / "scripts" / "office" / "schemas" / "ISO-IEC29500-4_2016" / "wml.xsd").is_file()
            )
            self.assertTrue((Path(tmp) / "deliverable-spec" / "scripts" / "vendor" / "echarts.min.js").is_file())
            self.assertGreater(AiSkillPackageFile.objects.filter(file_role="data").count(), 0)

    def test_no_forbidden_colleague_tools_or_secrets_in_skills_tree(self):
        skills_root = skill_packages.REPO_ROOT / ".agents" / "skills"
        for path in sorted(skills_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(skills_root).as_posix()
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            tool_hits = sorted(set(FORBIDDEN_TOOLS_RE.findall(text)))
            self.assertEqual(tool_hits, [], f"{rel} contains forbidden colleague tool names: {tool_hits}")
            secret_hits = sorted(set(SECRET_OR_PATH_RE.findall(text)))
            self.assertEqual(secret_hits, [], f"{rel} contains secret/private path: {secret_hits}")
            if "echarts.min.js" in path.name or path.suffix in {".xsd", ".png", ".jpg", ".jpeg", ".webp"}:
                continue
            dataset_hits = sorted(set(FORBIDDEN_COLLEAGUE_DATASETS_RE.findall(text)))
            self.assertEqual(dataset_hits, [], f"{rel} contains colleague dataset names: {dataset_hits}")
            if rel not in {
                "deliverable-spec/scripts/report_kit.py",
                "deliverable-spec/references/report_kit_metrics.json",
            }:
                self.assertNotIn("ad_spend", text, f"{rel} still references colleague dataset ad_spend")
            pq_hits = sorted(set(FORBIDDEN_PARQUET_OR_COMMON_RE.findall(text)))
            self.assertEqual(pq_hits, [], f"{rel} contains parquet/pyarrow/common.xlsx_safe assumptions: {pq_hits}")
            for claim in FALSE_PREINSTALL_CLAIMS:
                self.assertNotIn(claim, text, f"{rel} contains false container preinstall claim: {claim}")

    def test_report_kit_autoloads_bundled_metrics_and_blocks_blind_uv_or_empty_agg(self):
        import importlib.util
        import os
        from unittest import mock

        rk_path = (
            skill_packages.REPO_ROOT
            / ".agents"
            / "skills"
            / "deliverable-spec"
            / "scripts"
            / "report_kit.py"
        )
        spec = importlib.util.spec_from_file_location("test_deliverable_report_kit", rk_path)
        assert spec is not None and spec.loader is not None
        rk = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REPORT_KIT_METRICS_PATH", None)
            spec.loader.exec_module(rk)
            loaded = rk.metrics()
            self.assertIn("defs", loaded)
            self.assertGreater(len(loaded["defs"]), 50)
            self.assertIn("uv", loaded.get("columns", {}))
            self.assertIn("buyers", loaded.get("columns", {}))
            self.assertIn("on_hand_qty", loaded.get("columns", {}))
            self.assertEqual(loaded["defs"][loaded["columns"]["uv"]]["additive"], "distinct")
            self.assertEqual(loaded["defs"][loaded["columns"]["buyers"]]["additive"], "distinct")
            self.assertEqual(loaded["defs"][loaded["columns"]["on_hand_qty"]]["additive"], "snapshot")
            self.assertTrue(rk._UNREGISTERED_NON_ADDITIVE_RE.search("my_custom_uv"))
            self.assertTrue(rk._UNREGISTERED_NON_ADDITIVE_RE.search("stock_age_days"))

            # Sibling ./common/xlsx_safe.py loader works without top-level common package
            safe_cell = rk._load_safe_cell()
            self.assertEqual(safe_cell("=CMD|' /C calc'!A0"), "'=CMD|' /C calc'!A0")
            self.assertEqual(safe_cell(123.5), 123.5)

            if importlib.util.find_spec("pandas") is not None:
                import pandas as pd

                # Additive sum & ratio recomputation work out-of-the-box
                valid_df = pd.DataFrame([
                    {"shop": "A店", "sales": 100.0, "qty": 2, "unit_price": 50.0},
                    {"shop": "A店", "sales": 300.0, "qty": 2, "unit_price": 150.0},
                ])
                summed = rk.agg(valid_df, by="shop", values=["sales", "qty", "unit_price"])
                self.assertEqual(float(summed.loc[0, "sales"]), 400.0)
                self.assertEqual(float(summed.loc[0, "unit_price"]), 100.0)

                # Distinct UV / buyers MUST NOT be silently summed
                uv_df = pd.DataFrame([
                    {"shop": "A店", "uv": 120, "buyers": 10, "sales": 500.0},
                    {"shop": "A店", "uv": 150, "buyers": 12, "sales": 600.0},
                ])
                with self.assertRaises(rk.ReportKitError):
                    rk.agg(uv_df, by="shop")

                # Cross-day snapshot stock MUST NOT be silently summed
                stock_df = pd.DataFrame([
                    {"snapshot_date": "2026-12-01", "sku": "1001", "on_hand_qty": 50},
                    {"snapshot_date": "2026-12-02", "sku": "1001", "on_hand_qty": 50},
                ])
                with self.assertRaises(rk.ReportKitError):
                    rk.agg(stock_df, by="sku", values=["on_hand_qty"])

                if importlib.util.find_spec("openpyxl") is not None:
                    with tempfile.TemporaryDirectory() as tmp:
                        out_xlsx = Path(tmp) / "安全导出.xlsx"
                        rk.excel(
                            str(out_xlsx),
                            {"明细": pd.DataFrame([{"SKU": "=CMD|' /C calc'!A0", "销售额(元)": 100.0}])},
                        )
                        self.assertTrue(out_xlsx.is_file())

        # Broken REPORT_KIT_METRICS_PATH MUST fail closed instead of silently summing
        with mock.patch.dict(os.environ, {"REPORT_KIT_METRICS_PATH": "/nonexistent/metrics.json"}):
            with self.assertRaises(rk.ReportKitError):
                rk._require_loaded_metric_defs()

        # Empty defs JSON MUST fail closed instead of silently summing
        with tempfile.TemporaryDirectory() as tmp:
            empty_json = Path(tmp) / "empty.json"
            empty_json.write_text('{"defs": {}, "columns": {}}', encoding="utf-8")
            with mock.patch.dict(os.environ, {"REPORT_KIT_METRICS_PATH": str(empty_json)}):
                with self.assertRaises(rk.ReportKitError):
                    rk._require_loaded_metric_defs()

        # Empty METRICS dictionary MUST fail closed instead of silently summing
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REPORT_KIT_METRICS_PATH", None)
            rk._load_metrics_file()
            rk.METRICS = {}
            with self.assertRaises(rk.ReportKitError):
                rk._require_loaded_metric_defs()

    def test_pruned_xsd_schemas_and_bounded_detail_api_payload(self):
        from django.utils import timezone
        from access_control.models import AppUser
        from ai_assistant.policy import Principal, canonical

        now = timezone.now()
        AppUser.objects.get_or_create(
            email="admin@teruisi.local",
            defaults={"display_name": "Admin", "role_id": "admin", "status": "active", "created_at": now, "updated_at": now},
        )
        admin = Principal(email="admin@teruisi.local", display_name="Admin", role="admin", scope=None)

        skills_root = skill_packages.REPO_ROOT / ".agents" / "skills"
        self.assertFalse((skills_root / "docx/scripts/office/schemas/ISO-IEC29500-4_2016/sml.xsd").exists())
        self.assertFalse((skills_root / "docx/scripts/office/schemas/ISO-IEC29500-4_2016/pml.xsd").exists())
        self.assertFalse((skills_root / "pptx/scripts/office/schemas/ISO-IEC29500-4_2016/sml.xsd").exists())
        self.assertFalse((skills_root / "pptx/scripts/office/schemas/ISO-IEC29500-4_2016/wml.xsd").exists())
        self.assertTrue((skills_root / "docx/scripts/office/schemas/ISO-IEC29500-4_2016/wml.xsd").is_file())
        self.assertTrue((skills_root / "pptx/scripts/office/schemas/ISO-IEC29500-4_2016/pml.xsd").is_file())

        skill_packages.sync_local_skills(actor_email="admin@teruisi.local", dry_run=False)
        for pkg in AiSkillPackage.objects.all():
            detail = skill_packages.handle_get({"id": pkg.id}, admin)
            payload_bytes = len(canonical(detail).encode("utf-8"))
            self.assertLess(payload_bytes, 100_000, f"{pkg.slug} detail payload too large: {payload_bytes} B")
            files = detail["item"]["files"]
            skill_md = next(f for f in files if f["relativePath"] == "SKILL.md")
            self.assertTrue(skill_md["contentText"])
            for other in files:
                if other["relativePath"] != "SKILL.md":
                    self.assertIsNone(other["contentText"])

        spec_pkg = AiSkillPackage.objects.get(slug="deliverable-spec")
        single = skill_packages.handle_get(
            {"id": spec_pkg.id, "filePath": "scripts/common/xlsx_safe.py"},
            admin,
        )
        self.assertIn("def safe_cell", single["file"]["contentText"])

    def test_chat_system_prompt_injects_enabled_skill_packages_context(self):
        from unittest import mock
        from django.utils import timezone
        from access_control.models import AppUser
        from ai_assistant import chat, models as m
        from ai_assistant.policy import Principal

        # Empty table -> zero injection
        empty_prompt, empty_ev = skill_packages.skill_packages_prompt_context("哪些京东自营 SKU 该补货")
        self.assertEqual(empty_prompt, "")
        self.assertEqual(empty_ev, {})

        skill_packages.sync_local_skills(actor_email="admin@teruisi.local", dry_run=False)
        prompt_block, evidence = skill_packages.skill_packages_prompt_context(
            "帮我按四道周转闸判断京东自营入仓 SKU 该不该补货"
        )
        self.assertEqual(evidence["enabledCount"], 27)
        matched_slugs = [item["slug"] for item in evidence["matched"]]
        self.assertIn("jd-selfop-restock", matched_slugs)
        self.assertIn("<enabled_skill_packages>", prompt_block)
        self.assertIn("四道周转闸", prompt_block)

        # End-to-end check through chat.answer -> provider.turn receives injected skill guidance
        now = timezone.now()
        AppUser.objects.get_or_create(
            email="admin@teruisi.local",
            defaults={"display_name": "Admin", "role_id": "admin", "status": "active", "created_at": now, "updated_at": now},
        )
        admin = Principal(email="admin@teruisi.local", display_name="Admin", role="admin", scope=None)
        model_row = m.AiModels.objects.create(
            id="model-skill-test",
            name="TestModel",
            model_name="gpt-test",
            protocol="openai_compatible",
            model_type="text",
            base_url="https://api.openai.com/v1",
            api_key_encrypted="enc",
            status="enabled",
            is_default_text_model=1,
            max_tokens=4096,
            max_tool_rounds=3,
            max_total_tool_calls=6,
        )
        captured_systems: list[str] = []

        def _fake_turn(model, frames, turn_system, offered_tools, **kwargs):
            captured_systems.append(turn_system)
            return {
                "text": "按四道周转闸核对完毕。",
                "calls": [],
                "frame": {"role": "assistant", "content": "按四道周转闸核对完毕。"},
                "usage": {"inputTokens": 100, "outputTokens": 20},
                "truncated": False,
                "stopReason": "completed",
            }

        with mock.patch("ai_assistant.transport.catalog", return_value=[]), mock.patch(
            "ai_assistant.provider.turn", side_effect=_fake_turn
        ):
            res = chat.answer(
                {
                    "clientRequestId": "req-skill-pkg-inject-001",
                    "modelId": model_row.id,
                    "message": "帮我按四道周转闸判断京东自营 SKU 该不该补货",
                },
                admin,
                "req-skill-pkg-inject-001",
            )
        self.assertEqual(len(captured_systems), 1)
        self.assertIn("<enabled_skill_packages>", captured_systems[0])
        self.assertIn("jd-selfop-restock", captured_systems[0])
        self.assertEqual(res["execution"]["skillPackages"]["enabledCount"], 27)
        self.assertIn(
            "jd-selfop-restock",
            [item["slug"] for item in res["execution"]["skillPackages"]["matched"]],
        )

    def test_strict_discovery_rejects_unsupported_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            bad_skill = repo / ".agents" / "skills" / "bad-skill"
            bad_skill.mkdir(parents=True)
            (bad_skill / "SKILL.md").write_text("---\nname: bad-skill\ndescription: demo\n---\n", encoding="utf-8")
            (bad_skill / "payload.exe").write_bytes(b"MZ")
            with self.assertRaises(skill_packages.AiError):
                skill_packages.discover_local_skill_packages(repo_root=repo, strict=True)
