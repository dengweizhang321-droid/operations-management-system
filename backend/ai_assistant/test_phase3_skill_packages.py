from __future__ import annotations

import base64
import io
import json
import tempfile
import zipfile
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from access_control.models import AppUser
from ai_assistant import skill_packages
from ai_assistant.candidate_models import AiSkillCandidate
from ai_assistant.policy import AiError, Principal
from ai_assistant.pi_models import PiOperation, PiSession
from ai_assistant.skill_package_models import AiSkillPackage, AiSkillPackageFile


def _make_zip_bytes(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data if isinstance(data, bytes) else data.encode("utf-8"))
    return buf.getvalue()


class Phase3SkillPackagesTests(TestCase):
    def setUp(self):
        now = timezone.now()
        AppUser.objects.create(
            email="admin@teruisi.local",
            display_name="Admin",
            role_id="admin",
            status="active",
            created_at=now,
            updated_at=now,
        )
        self.admin = Principal(
            email="admin@teruisi.local",
            display_name="Admin",
            role="admin",
            scope=None,
        )

    def test_multiline_yaml_frontmatter_parser(self):
        md = (
            "---\n"
            "name: sales-demo-skill\n"
            "description: >\n"
            "  第一行说明，支持多行折叠。\n"
            "  第二行继续补充口径要求。\n"
            "category: operations\n"
            "---\n\n"
            "# 正文\n执行步骤一\n"
        )
        fm, body = skill_packages.parse_skill_frontmatter(md)
        self.assertEqual(fm["name"], "sales-demo-skill")
        self.assertIn("第一行说明", fm["description"])
        self.assertIn("第二行继续补充口径要求", fm["description"])
        self.assertEqual(fm["category"], "operations")
        self.assertIn("# 正文", body)

    def test_zip_preview_import_export_roundtrip_and_safety(self):
        good_zip = _make_zip_bytes({
            "demo-pkg/SKILL.md": "---\nname: demo-pkg\ndescription: 示例技能包\n---\n\n# Demo\n",
            "demo-pkg/scripts/calc.py": "def run():\n    return 42\n",
            "demo-pkg/references/guide.md": "# 口径参考\n净销售额 = 发货 - 退货\n",
        })
        preview = skill_packages.preview_zip_import(good_zip)
        self.assertEqual(preview["slug"], "demo-pkg")
        self.assertEqual(preview["fileCount"], 3)
        self.assertFalse(preview["conflict"])

        committed = skill_packages.commit_zip_import(good_zip, self.admin, overwrite=False)
        self.assertEqual(committed["outcome"], "created")
        pkg_id = committed["item"]["id"]
        self.assertEqual(committed["item"]["scriptCount"], 1)
        self.assertEqual(committed["item"]["fileCount"], 3)

        # Conflict rejected without overwrite
        with self.assertRaises(AiError) as ctx:
            skill_packages.commit_zip_import(good_zip, self.admin, overwrite=False)
        self.assertEqual(ctx.exception.status, 409)

        # Export round-trip
        file_name, exported_bytes = skill_packages.export_skill_zip(pkg_id)
        self.assertEqual(file_name, "demo-pkg-v1.zip")
        with zipfile.ZipFile(io.BytesIO(exported_bytes), "r") as zf:
            names = sorted(zf.namelist())
        self.assertEqual(
            names,
            ["demo-pkg/SKILL.md", "demo-pkg/references/guide.md", "demo-pkg/scripts/calc.py"],
        )

        # Reject path traversal and disallowed executable extension
        bad_zip = _make_zip_bytes({
            "bad/SKILL.md": "---\nname: bad\n---\n",
            "bad/../escape.py": "print('nope')",
        })
        with self.assertRaises(AiError):
            skill_packages.preview_zip_import(bad_zip)

        exe_zip = _make_zip_bytes({
            "bad/SKILL.md": "---\nname: bad\n---\n",
            "bad/scripts/run.exe": b"MZ...",
        })
        with self.assertRaises(AiError):
            skill_packages.preview_zip_import(exe_zip)

    def test_sync_local_skills_and_materialize_manifest(self):
        first = skill_packages.sync_local_skills(actor_email="admin@teruisi.local", dry_run=False)
        self.assertGreaterEqual(first["found"], 10)
        self.assertEqual(first["created"], first["found"])
        self.assertEqual(first["updated"], 0)

        # Idempotent second run
        second = skill_packages.sync_local_skills(actor_email="admin@teruisi.local", dry_run=False)
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["updated"], 0)
        self.assertEqual(second["unchanged"], first["found"])

        # Management command dry-run JSON output
        out = io.StringIO()
        call_command("sync_local_skills", "--dry-run", "--json", stdout=out)
        parsed = json.loads(out.getvalue())
        self.assertTrue(parsed["dryRun"])
        self.assertEqual(parsed["unchanged"], first["found"])

        # Materialize enabled packages + SHA-256 manifest
        with tempfile.TemporaryDirectory() as tmp:
            manifest = skill_packages.materialize_enabled_packages(Path(tmp))
            self.assertEqual(manifest["schemaVersion"], 2)
            self.assertEqual(manifest["packageCount"], first["found"])
            manifest_path = Path(tmp) / "manifest.json"
            self.assertTrue(manifest_path.exists())
            sample_skill = manifest["skills"][0]
            self.assertTrue((Path(tmp) / sample_skill["id"] / "SKILL.md").exists())

    def test_distillation_v2_publish_candidate_to_package(self):
        now = timezone.now()
        sess = PiSession.objects.create(
            id="pi-sess-phase3-001",
            owner_email="admin@teruisi.local",
            client_request_id="req-sess-1",
            request_digest="d1",
            actor_role="admin",
        )
        op = PiOperation.objects.create(
            id="pi-op-phase3-001",
            session=sess,
            client_request_id="req-op-1",
            request_digest="d2",
            status="succeeded",
            epoch=1,
            generation=1,
            seq=1,
            actor_role="admin",
        )
        cand = AiSkillCandidate.objects.create(
            id="cand-phase3-001",
            operation=op,
            owner_email="admin@teruisi.local",
            report_version_digest="rv-digest-1",
            report_version_json="{}",
            content_json=json.dumps(
                {
                    "name": "推广异常归因方法",
                    "slug": "promo-anomaly-attribution",
                    "summary": "结合投产比与关键词点击率排查推广浪费",
                    "instructions": "## 执行步骤\n1. 按SKU计算花费占比\n2. 识别低ROI高消耗词",
                },
                ensure_ascii=False,
            ),
            content_digest="c-digest-1",
            schema_ref="method-v1",
            schema_digest="s-digest-1",
            attached_files_json=json.dumps(
                [
                    {
                        "relativePath": "scripts/check_roi.py",
                        "content": "def flag_low_roi(spend, gmv):\n    return spend > 500 and gmv < spend\n",
                    },
                    {
                        "relativePath": "references/thresholds.md",
                        "content": "# 阈值\n高消费低投产阈值：近30天花费 > 500 且 ROI < 1.0\n",
                    },
                ],
                ensure_ascii=False,
            ),
            status="approved",
            reviewed_by="admin@teruisi.local",
            reviewed_at=now,
            created_at=now,
            updated_at=now,
        )
        res = skill_packages.handle_post(
            {"action": "publish_candidate", "candidateId": cand.id},
            self.admin,
        )
        self.assertEqual(res["outcome"], "created")
        item = res["item"]
        self.assertEqual(item["slug"], "promo-anomaly-attribution")
        self.assertEqual(item["sourceKind"], "distilled")
        self.assertEqual(item["fileCount"], 3)
        self.assertEqual(item["scriptCount"], 1)

        # Toggle & delete via handlers
        toggled = skill_packages.handle_post(
            {"action": "toggle", "id": item["id"], "enabled": False},
            self.admin,
        )
        self.assertFalse(toggled["item"]["enabled"])

        listing = skill_packages.handle_get({}, self.admin)
        self.assertEqual(listing["total"], 1)

        zip_resp = skill_packages.handle_get({"id": item["id"], "export": "zip"}, self.admin)
        self.assertTrue(len(base64.b64decode(zip_resp["base64"])) > 0)

        deleted = skill_packages.handle_delete({"id": item["id"]}, self.admin)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(AiSkillPackage.objects.count(), 0)
        self.assertEqual(AiSkillPackageFile.objects.count(), 0)
