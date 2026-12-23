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
            text = path.read_text(encoding="utf-8", errors="ignore")
            tool_hits = sorted(set(FORBIDDEN_TOOLS_RE.findall(text)))
            self.assertEqual(tool_hits, [], f"{rel} contains forbidden colleague tool names: {tool_hits}")
            secret_hits = sorted(set(SECRET_OR_PATH_RE.findall(text)))
            self.assertEqual(secret_hits, [], f"{rel} contains secret/private path: {secret_hits}")

    def test_strict_discovery_rejects_unsupported_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            bad_skill = repo / ".agents" / "skills" / "bad-skill"
            bad_skill.mkdir(parents=True)
            (bad_skill / "SKILL.md").write_text("---\nname: bad-skill\ndescription: demo\n---\n", encoding="utf-8")
            (bad_skill / "payload.exe").write_bytes(b"MZ")
            with self.assertRaises(skill_packages.AiError):
                skill_packages.discover_local_skill_packages(repo_root=repo, strict=True)
