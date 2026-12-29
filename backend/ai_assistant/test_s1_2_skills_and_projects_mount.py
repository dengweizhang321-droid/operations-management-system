from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from access_control.models import AppUser
from ai_assistant import (
    codex_artifacts,
    codex_guidance,
    pi_codex,
    pi_gateway,
    pi_native,
    pi_service,
    pi_worker,
    projects,
    skill_packages,
)
from ai_assistant.models import AiModels
from ai_assistant.pi_models import PiOperation, PiSession
from ai_assistant.policy import AiError, Principal, canonical
from ai_assistant.project_models import AiProject, AiProjectFile, AiProjectThread
from ai_assistant.secrets import encrypt
from ai_assistant.skill_package_models import AiSkillPackage, AiSkillPackageFile
from pi_runner import artifacts as runner_artifacts


class S12SkillsAndProjectsMountTests(TestCase):
    def setUp(self):
        self._old_key = os.environ.get("AI_SECRET_ENCRYPTION_KEY")
        self._old_art_write = os.environ.get("TERUISI_CODEX_ARTIFACT_WRITE")
        os.environ["AI_SECRET_ENCRYPTION_KEY"] = "teruisi-s1-2-unit-test-secret-key-32bytes!"
        os.environ["TERUISI_CODEX_ARTIFACT_WRITE"] = "true"
        now = timezone.now()
        AppUser.objects.create(
            email="admin@teruisi.local",
            display_name="Admin",
            role_id="admin",
            status="active",
            created_at=now,
            updated_at=now,
        )
        AppUser.objects.create(
            email="analyst@teruisi.local",
            display_name="Analyst",
            role_id="analyst",
            status="active",
            created_at=now,
            updated_at=now,
        )
        AppUser.objects.create(
            email="viewer@teruisi.local",
            display_name="Viewer",
            role_id="viewer",
            status="active",
            created_at=now,
            updated_at=now,
        )
        self.admin = Principal("admin@teruisi.local", "Admin", "admin", None)
        self.analyst = Principal("analyst@teruisi.local", "Analyst", "analyst", None)
        self.viewer = Principal("viewer@teruisi.local", "Viewer", "viewer", None)

        self.pi_model = AiModels.objects.create(
            id="model-pi-s1-2",
            name="Pi Test Model",
            protocol="openai_compatible",
            model_type="text",
            reasoning_mode="auto",
            base_url="https://api.openai.com/v1",
            model_name="gpt-4o",
            api_key_encrypted=encrypt("sk-test-pi-key-123456"),
            api_key_suffix="3456",
            status="enabled",
            max_tokens=4096,
            generation_options_json=canonical({
                "openaiApiMode": "chat_completions",
                "contextWindowTokens": 128000,
                "taskTimeoutMs": 120000,
            }),
        )
        self.codex_model = AiModels.objects.create(
            id="model-codex-s1-2",
            name="Codex Responses Model",
            protocol="openai_compatible",
            model_type="text",
            reasoning_mode="auto",
            base_url="https://api.openai.com/v1",
            model_name="gpt-5.4",
            api_key_encrypted=encrypt("sk-test-codex-key-123456"),
            api_key_suffix="3456",
            status="enabled",
            max_tokens=8192,
            generation_options_json=canonical({
                "openaiApiMode": "responses",
                "contextWindowTokens": 200000,
                "taskTimeoutMs": 120000,
            }),
        )

    def tearDown(self):
        if self._old_key is None:
            os.environ.pop("AI_SECRET_ENCRYPTION_KEY", None)
        else:
            os.environ["AI_SECRET_ENCRYPTION_KEY"] = self._old_key
        if self._old_art_write is None:
            os.environ.pop("TERUISI_CODEX_ARTIFACT_WRITE", None)
        else:
            os.environ["TERUISI_CODEX_ARTIFACT_WRITE"] = self._old_art_write

    def _create_project_with_files(self, owner: Principal, *, name: str = "净水器双12攻坚"):
        proj = projects.handle_post(
            {
                "action": "create",
                "name": name,
                "description": "复盘核心净水器SKU毛利与关键词转化",
                "instructions": "所有毛利核算按38%底线校验，禁止把<script>当正文输出。",
            },
            owner,
        )["item"]
        projects.handle_post(
            {
                "action": "add_note",
                "projectId": proj["id"],
                "title": "价格红线",
                "content": "主推款直饮机到手价不低于1299元",
                "pinned": True,
            },
            owner,
        )
        md1 = "# 复盘底稿\n净销售额目标 500 万元。\n".encode("utf-8")
        projects.handle_post(
            {
                "action": "upload_file",
                "projectId": proj["id"],
                "fileName": "review_plan.md",
                "mimeType": "text/markdown",
                "base64": base64.b64encode(md1).decode("ascii"),
            },
            owner,
        )
        return proj["id"]

    # ------------------------------------------------------------------
    # 1. Real 27 local skills sync, domain pruning, zip size & security
    # ------------------------------------------------------------------
    def test_27_local_skills_materialize_domain_pruning_and_deterministic_zip(self):
        synced = skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        self.assertEqual(synced["found"], 27)

        # Admin (unrestricted): gets all 27 including admin_ops
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            m1 = skill_packages.materialize_enabled_packages(
                Path(tmp1),
                allowed_domains=skill_packages.allowed_skill_domains_for_principal(self.admin),
                max_total_bytes=4 * 1024 * 1024,
            )
            m2 = skill_packages.materialize_enabled_packages(
                Path(tmp2),
                allowed_domains=skill_packages.allowed_skill_domains_for_principal(self.admin),
                max_total_bytes=4 * 1024 * 1024,
            )
            self.assertEqual(m1["packageCount"], 27)
            self.assertFalse(m1["truncated"])
            self.assertLess(m1["totalBytes"], 4 * 1024 * 1024)
            zip1 = skill_packages.build_deterministic_zip(Path(tmp1))
            zip2 = skill_packages.build_deterministic_zip(Path(tmp2))
            self.assertEqual(zip1, zip2)
            self.assertGreater(len(zip1), 100_000)
            self.assertLess(len(zip1), 2 * 1024 * 1024)
            with zipfile.ZipFile(io.BytesIO(zip1), "r") as zf:
                names = set(zf.namelist())
                self.assertIn("manifest.json", names)
                self.assertIn("jd-batch-publish/SKILL.md", names)
                self.assertIn("deliverable-spec/SKILL.md", names)

        # Analyst: excludes all admin_ops skills (7 skills) -> 20 skills
        with tempfile.TemporaryDirectory() as tmp_analyst:
            m_analyst = skill_packages.materialize_enabled_packages(
                Path(tmp_analyst),
                allowed_domains=skill_packages.allowed_skill_domains_for_principal(self.analyst),
                max_total_bytes=4 * 1024 * 1024,
            )
            analyst_slugs = {s["id"] for s in m_analyst["skills"]}
            self.assertNotIn("jd-batch-publish", analyst_slugs)
            self.assertNotIn("tmall-n8n-daily-operations", analyst_slugs)
            self.assertIn("sales-category-analysis", analyst_slugs)
            self.assertIn("deliverable-spec", analyst_slugs)
            self.assertEqual(m_analyst["packageCount"], 20)

        # Viewer (no extra pages): only general skills (7 skills)
        with tempfile.TemporaryDirectory() as tmp_viewer:
            m_viewer = skill_packages.materialize_enabled_packages(
                Path(tmp_viewer),
                allowed_domains=skill_packages.allowed_skill_domains_for_principal(self.viewer),
                max_total_bytes=4 * 1024 * 1024,
            )
            viewer_slugs = {s["id"] for s in m_viewer["skills"]}
            self.assertEqual(
                viewer_slugs,
                {"deep-research", "deliverable-spec", "docx", "pdf", "planning-report", "pptx", "xlsx"},
            )

        # Byte budget truncation
        with tempfile.TemporaryDirectory() as tmp_small:
            m_small = skill_packages.materialize_enabled_packages(Path(tmp_small), max_total_bytes=2048)
            self.assertTrue(m_small["truncated"])
            self.assertLessEqual(m_small["totalBytes"], 2048)

    def test_materialize_enabled_packages_blocks_symlinks_and_path_traversal(self):
        pkg = AiSkillPackage.objects.create(
            id="pkg-safe-1",
            slug="safe-skill",
            name="Safe Skill",
            description="ok",
            version=1,
            source_kind="local_sync",
            enabled=True,
            content_sha256="a" * 64,
        )
        AiSkillPackageFile.objects.create(
            id="psf-1",
            package=pkg,
            relative_path="SKILL.md",
            file_role="instructions",
            mime_type="text/markdown",
            content_text="# Safe\n",
            size_bytes=7,
            sha256=hashlib.sha256(b"# Safe\n").hexdigest(),
        )

        # 1) Target dir itself is a symlink
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            sym_target = Path(tmp) / "sym_target"
            sym_target.symlink_to(real_dir)
            with self.assertRaises(AiError) as ctx:
                skill_packages.materialize_enabled_packages(sym_target)
            self.assertEqual(ctx.exception.code, "invalid_skill_package")

        # 2) Existing ancestor is a symlink
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            sym_parent = Path(tmp) / "sym_parent"
            sym_parent.symlink_to(real_dir)
            with self.assertRaises(AiError) as ctx:
                skill_packages.materialize_enabled_packages(sym_parent / "nested")
            self.assertEqual(ctx.exception.code, "invalid_skill_package")

        # 3) Existing internal symlink inside target_dir
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            (out_dir / "safe-skill").mkdir(parents=True)
            outside = Path(tmp) / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            (out_dir / "safe-skill" / "SKILL.md").symlink_to(outside)
            with self.assertRaises(AiError) as ctx:
                skill_packages.materialize_enabled_packages(out_dir)
            self.assertEqual(ctx.exception.code, "invalid_skill_package")

        # 4) Malicious relative_path in DB (../escape.py) is skipped safely with zero partial residue
        bad_file = AiSkillPackageFile.objects.create(
            id="psf-bad-path",
            package=pkg,
            relative_path="../escape.py",
            file_role="script",
            mime_type="text/plain",
            content_text="print(1)\n",
            size_bytes=9,
            sha256="b" * 64,
        )
        with tempfile.TemporaryDirectory() as tmp:
            m_bad = skill_packages.materialize_enabled_packages(Path(tmp))
            self.assertEqual(m_bad["packageCount"], 0)
            self.assertFalse((Path(tmp) / "safe-skill").exists())
            self.assertFalse((Path(tmp) / "escape.py").exists())
        bad_file.delete()

        # 5) Malicious FORBIDDEN_PATH_PARTS (.git/config.md) is skipped safely with zero partial residue
        bad_git = AiSkillPackageFile.objects.create(
            id="psf-bad-git",
            package=pkg,
            relative_path=".git/config.md",
            file_role="reference",
            mime_type="text/markdown",
            content_text="x",
            size_bytes=1,
            sha256="c" * 64,
        )
        with tempfile.TemporaryDirectory() as tmp:
            m_git = skill_packages.materialize_enabled_packages(Path(tmp))
            self.assertEqual(m_git["packageCount"], 0)
            self.assertFalse((Path(tmp) / "safe-skill").exists())
        bad_git.delete()

    # ------------------------------------------------------------------
    # 2. materialize_project_files security, collisions & archived check
    # ------------------------------------------------------------------
    def test_materialize_project_files_security_collisions_and_ownership(self):
        proj_id = self._create_project_with_files(self.admin)
        project = AiProject.objects.get(pk=proj_id)

        # Add duplicate name & malicious names directly
        AiProjectFile.objects.create(
            id="pf-dup-1",
            project=project,
            file_name="review_plan.md",
            file_kind="text",
            size_bytes=20,
            sha256="1" * 64,
            parsed_text="第二份同名文件正文",
        )
        AiProjectFile.objects.create(
            id="pf-trav-1",
            project=project,
            file_name="../../.git",
            file_kind="text",
            size_bytes=12,
            sha256="2" * 64,
            parsed_text="隐藏名回退",
        )
        AiProjectFile.objects.create(
            id="pf-win-1",
            project=project,
            file_name="C:\\evil\\dir\\a:b\x00c.md",
            file_kind="text",
            size_bytes=12,
            sha256="3" * 64,
            parsed_text="清洗后安全名",
        )

        # Other user rejected
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(AiError) as ctx:
                projects.materialize_project_files(proj_id, Path(tmp), self.analyst)
            self.assertIn(ctx.exception.status, (403, 404))

        # Symlink target rejected
        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            sym = Path(tmp) / "sym"
            sym.symlink_to(real_dir)
            with self.assertRaises(AiError):
                projects.materialize_project_files(proj_id, sym, self.admin)

        # Normal materialization: collision disambiguation & sanitized names
        with tempfile.TemporaryDirectory() as tmp:
            written = projects.materialize_project_files(proj_id, Path(tmp), self.admin)
            self.assertEqual(len(written), 4)
            mat_names = [item["materializedName"] for item in written]
            self.assertEqual(mat_names[0], "review_plan.md.parsed.txt")
            self.assertEqual(mat_names[1], "review_plan.md__2.parsed.txt")
            self.assertEqual(mat_names[2], "pf-trav-1.parsed.txt")
            self.assertEqual(mat_names[3], "abc.md.parsed.txt")
            for item in written:
                p = Path(item["materializedPath"])
                self.assertTrue(p.is_file())
                self.assertTrue(p.resolve().is_relative_to(Path(tmp).resolve()))
                self.assertFalse(item["truncated"])

        # Byte budget UTF-8 safe truncation
        with tempfile.TemporaryDirectory() as tmp:
            written = projects.materialize_project_files(proj_id, Path(tmp), self.admin, max_total_bytes=10)
            self.assertEqual(len(written), 1)
            self.assertTrue(written[0]["truncated"])
            self.assertLessEqual(written[0]["sizeBytes"], 10)
            # Must still decode as valid UTF-8
            Path(written[0]["materializedPath"]).read_text(encoding="utf-8")

        # Archived project rejected (409)
        projects.handle_patch({"id": proj_id, "status": "archived"}, self.admin)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(AiError) as ctx:
                projects.materialize_project_files(proj_id, Path(tmp), self.admin)
            self.assertEqual(ctx.exception.status, 409)

    # ------------------------------------------------------------------
    # 3. Pi/Codex session project binding, ephemeral & single-shop gates
    # ------------------------------------------------------------------
    def test_pi_session_project_binding_ephemeral_and_single_shop_gates(self):
        proj1 = self._create_project_with_files(self.admin, name="项目一")
        proj2 = self._create_project_with_files(self.admin, name="项目二")
        other_proj = self._create_project_with_files(self.analyst, name="他人项目")

        # Invalid ephemeral type -> 400
        with self.assertRaises(AiError) as ctx:
            pi_service.create_session({"clientRequestId": secrets.token_hex(8), "ephemeral": "true"}, self.admin)
        self.assertEqual(ctx.exception.status, 400)

        # ephemeral=True + projectId -> 409
        with self.assertRaises(AiError) as ctx:
            pi_service.create_session(
                {"clientRequestId": secrets.token_hex(8), "ephemeral": True, "projectId": proj1},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 409)

        # shopSelection + projectId -> 403
        with self.assertRaises(AiError) as ctx:
            pi_service.create_session(
                {
                    "clientRequestId": secrets.token_hex(8),
                    "shopSelection": {"platform": "京东", "shop": "志高旗舰店"},
                    "projectId": proj1,
                },
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 403)

        # Cross-owner projectId -> 403/404
        with self.assertRaises(AiError) as ctx:
            pi_service.create_session(
                {"clientRequestId": secrets.token_hex(8), "projectId": other_proj},
                self.admin,
            )
        self.assertIn(ctx.exception.status, (403, 404))

        # Ephemeral session created -> cannot bind project in prompt or link_thread, cannot flip ephemeral=False
        eph_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "ephemeral": True},
            self.admin,
        )["session"]["id"]
        self.assertTrue(pi_service.is_session_ephemeral(eph_sid))
        with self.assertRaises(AiError) as ctx:
            pi_service.prompt(
                eph_sid,
                {"clientRequestId": secrets.token_hex(8), "message": "hi", "projectId": proj1},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(AiError) as ctx:
            pi_service.prompt(
                eph_sid,
                {"clientRequestId": secrets.token_hex(8), "message": "hi", "ephemeral": False},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(AiError) as ctx:
            projects.handle_post(
                {"action": "link_thread", "projectId": proj1, "threadKind": "agent", "threadId": eph_sid},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 409)

        # Prompt on ephemeral session freezes ephemeral=True into PiOperation.payload_json
        eph_res = pi_service.prompt(
            eph_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "临时分析", "modelId": self.pi_model.id},
            self.admin,
        )
        eph_op = PiOperation.objects.get(pk=eph_res["operation"]["id"])
        eph_payload = json.loads(eph_op.payload_json)
        self.assertTrue(eph_payload.get("ephemeral"))
        self.assertNotIn("projectId", eph_payload)

        # Single-shop session rejects link_thread (403) and prompt(projectId) (403)
        shop_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "shopSelection": {"platform": "京东", "shop": "志高旗舰店"}},
            self.admin,
        )["session"]["id"]
        with self.assertRaises(AiError) as ctx:
            projects.handle_post(
                {"action": "link_thread", "projectId": proj1, "threadKind": "agent", "threadId": shop_sid},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 403)
        with self.assertRaises(AiError) as ctx:
            pi_service.prompt(
                shop_sid,
                {"clientRequestId": secrets.token_hex(8), "message": "hi", "projectId": proj1},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 403)

        # Normal bound session: links via AiProjectThread, persists projectId in operation, blocks cross-project rebind
        bound_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj1, "engine": "codex"},
            self.admin,
        )["session"]["id"]
        self.assertTrue(
            AiProjectThread.objects.filter(project_id=proj1, thread_kind="agent", thread_id=bound_sid).exists()
        )
        with self.assertRaises(AiError) as ctx:
            pi_service.prompt(
                bound_sid,
                {"clientRequestId": secrets.token_hex(8), "message": "hijack", "projectId": proj2, "modelId": self.codex_model.id},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 409)
        with self.assertRaises(AiError) as ctx:
            projects.handle_post(
                {"action": "link_thread", "projectId": proj2, "threadKind": "agent", "threadId": bound_sid},
                self.admin,
            )
        self.assertEqual(ctx.exception.status, 409)

        # Subsequent prompt without explicit projectId automatically inherits proj1
        bound_res = pi_service.prompt(
            bound_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "请结合项目资料分析", "modelId": self.codex_model.id},
            self.admin,
        )
        bound_op = PiOperation.objects.get(pk=bound_res["operation"]["id"])
        self.assertEqual(json.loads(bound_op.payload_json).get("projectId"), proj1)

    # ------------------------------------------------------------------
    # 4. Pi v1 & Codex v2 worker materialization + Turn.commit contract
    # ------------------------------------------------------------------
    def test_worker_v1_and_v2_materialized_mounts_and_isolation(self):
        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        proj_id = self._create_project_with_files(self.admin)

        # --- Pi / v1 session bound to project ---
        pi_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj_id, "engine": "pi"},
            self.admin,
        )["session"]["id"]
        pi_op_id = pi_service.prompt(
            pi_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "分析", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        pi_op = PiOperation.objects.get(pk=pi_op_id)
        pi_op.status = "running"
        pi_op.save(update_fields=["status"])
        pi_payload = json.loads(pi_op.payload_json)

        v1_files: list[dict] = []
        pi_worker._append_system_materialized_files(pi_op, self.admin, pi_payload, v1_files, v2=False)
        self.assertEqual(len(v1_files), 2)
        self.assertTrue(v1_files[0]["id"].startswith("sys-skill-packages-"))
        self.assertEqual(v1_files[0]["id"], f"sys-skill-packages-{v1_files[0]['sha256'][:24]}")
        self.assertTrue(v1_files[1]["id"].startswith("sys-project-files-"))
        self.assertEqual(v1_files[1]["id"], f"sys-project-files-{v1_files[1]['sha256'][:24]}")
        self.assertEqual([f["fileName"] for f in v1_files], ["enabled_skill_packages.zip", "project_files.zip"])
        for item in v1_files:
            raw = base64.b64decode(item["base64"], validate=True)
            self.assertEqual(len(raw), item["sizeBytes"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), item["sha256"])
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(v1_files[1]["base64"])), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("review_plan.md.parsed.txt", names)

        # Ephemeral & single-shop skip project_files.zip
        eph_files: list[dict] = []
        pi_worker._append_system_materialized_files(
            pi_op, self.admin, {**pi_payload, "ephemeral": True}, eph_files, v2=False
        )
        self.assertEqual(len(eph_files), 1)
        self.assertTrue(eph_files[0]["id"].startswith("sys-skill-packages-"))

        shop_files: list[dict] = []
        pi_worker._append_system_materialized_files(
            pi_op,
            self.admin,
            {**pi_payload, "shopSelection": {"platform": "京东", "shop": "志高旗舰店"}},
            shop_files,
            v2=False,
        )
        self.assertEqual(len(shop_files), 1)
        self.assertTrue(shop_files[0]["id"].startswith("sys-skill-packages-"))

        # --- Codex v2 session bound to project: verify Turn.write + Turn.commit exact contract ---
        codex_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj_id, "engine": "codex"},
            self.admin,
        )["session"]["id"]
        codex_op_id = pi_service.prompt(
            codex_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "分析", "modelId": self.codex_model.id},
            self.admin,
        )["operation"]["id"]
        codex_op = PiOperation.objects.get(pk=codex_op_id)
        codex_op.status = "running"
        codex_op.save(update_fields=["status"])
        codex_payload = json.loads(codex_op.payload_json)

        # 4a) v2 capacity=False skips mounting cleanly without raising or freezing
        v2_skip_files: list[dict] = []
        with patch.object(codex_artifacts, "_command", return_value={"capacity": False}) as mock_cmd:
            pi_worker._append_system_materialized_files(
                codex_op, self.admin, codex_payload, v2_skip_files, v2=True, quota_checked=False
            )
            self.assertEqual(v2_skip_files, [])
            mock_cmd.assert_called_once()
            self.assertEqual(mock_cmd.call_args.args[1]["action"], "quota")

        # 4b) v2 capacity=True drives real runner_artifacts.Turn.write + Turn.commit (no file_manifest_changed!)
        job = {**pi_worker.identity(codex_op)}
        fake_broker = SimpleNamespace(
            limits={"workspaceBytes": 512 * 1024 * 1024, "workspaceFiles": 10000},
            transfer=lambda _sess, req: (
                {"exceeded": False}
                if req["action"] == "quota"
                else {"created": True}
                if req["action"] == "artifact_begin"
                else {"written": True}
                if req["action"] == "artifact_write"
                else {"files": req.get("files", [])}
                if req["action"] == "artifact_commit"
                else {"files": []}
            ),
        )
        fake_runner_session = SimpleNamespace(broker=fake_broker)
        turn = runner_artifacts.Turn(fake_runner_session, job)
        received_parts: dict[str, bytearray] = {}

        def fake_v2_command(_op, req):
            action = req["action"]
            if action == "quota":
                return {"capacity": True}
            if action == "write_part":
                res = turn.write(fake_runner_session, req)
                received_parts.setdefault(req["id"], bytearray()).extend(
                    base64.b64decode(req["base64"], validate=True)
                )
                return res
            raise AssertionError(f"unexpected action: {action}")

        v2_files: list[dict] = []
        with patch.object(codex_artifacts, "_command", side_effect=fake_v2_command):
            pi_worker._append_system_materialized_files(
                codex_op, self.admin, codex_payload, v2_files, v2=True, quota_checked=False
            )

        self.assertEqual(len(v2_files), 2)
        self.assertTrue(v2_files[0]["id"].startswith("sys-skill-packages-"))
        self.assertEqual(v2_files[0]["id"], f"sys-skill-packages-{v2_files[0]['sha256'][:24]}")
        self.assertTrue(v2_files[1]["id"].startswith("sys-project-files-"))
        self.assertEqual(v2_files[1]["id"], f"sys-project-files-{v2_files[1]['sha256'][:24]}")
        for f in v2_files:
            self.assertEqual(set(f.keys()), set(runner_artifacts.INPUT_FIELDS))
            raw = bytes(received_parts[f["id"]])
            self.assertEqual(len(raw), f["sizeBytes"])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), f["sha256"])

        # Real Runner Turn.commit MUST accept v2_files without raising file_manifest_changed
        committed = turn.commit(fake_runner_session, v2_files)
        self.assertEqual(len(committed["files"]), 2)

        # codex_artifacts.stage_outputs MUST NOT try to look up sys-* IDs in DB
        with tempfile.TemporaryFile() as staging:
            staged = codex_artifacts.stage_outputs(codex_op, [], staging)
            self.assertEqual(staged, [])

    # ------------------------------------------------------------------
    # 5. Context injection, ephemeral memory tool strip & guidance budget
    # ------------------------------------------------------------------
    def test_context_injection_ephemeral_memory_gate_and_codex_guidance_budget(self):
        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        proj_id = self._create_project_with_files(self.admin)

        # Activate a real CodexGuidanceRevision to verify codex_guidance.apply() compatibility
        draft = codex_guidance.save(
            self.admin,
            {
                "action": "draft",
                "requestId": "req-s1-2-guide-draft",
                "expectedVersion": 0,
                "config": codex_guidance.STARTER,
            },
        )
        codex_guidance.save(
            self.admin,
            {
                "action": "activate",
                "requestId": "req-s1-2-guide-act",
                "expectedVersion": draft["version"],
                "version": draft["version"],
            },
        )

        # Bound Codex session
        codex_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj_id, "engine": "codex"},
            self.admin,
        )["session"]["id"]
        codex_op_id = pi_service.prompt(
            codex_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "帮我复盘净水器", "modelId": self.codex_model.id},
            self.admin,
        )["operation"]["id"]
        codex_op = PiOperation.objects.get(pk=codex_op_id)
        codex_op.status = "running"
        codex_op.save(update_fields=["status"])

        main_appendix = projects.build_agent_context_appendix(codex_op, self.admin, is_subagent_or_reviewer=False)
        self.assertIn("<project_context>", main_appendix)
        self.assertIn("净水器双12攻坚", main_appendix)
        self.assertIn("\\u003cscript>", main_appendix)
        self.assertIn("project_files.zip", main_appendix)
        self.assertIn("<enabled_skill_packages>", main_appendix)
        self.assertIn("enabled_skill_packages.zip", main_appendix)
        self.assertIn("read_skill_reference", main_appendix)

        # Subagent / readonly reviewer receives empty appendix
        self.assertEqual(
            projects.build_agent_context_appendix(codex_op, self.admin, is_subagent_or_reviewer=True),
            "",
        )

        # Verify codex_guidance.apply() succeeds with full appendix + all 27 skill catalog
        relayed = {
            "model": self.codex_model.model_name,
            "stream": True,
            "store": False,
            "instructions": pi_gateway.PI_REPORTING_RULES + main_appendix,
            "input": [{"role": "user", "content": "帮我复盘净水器"}],
        }
        trace = codex_guidance.apply(codex_op, self.codex_model, relayed, subagent=False)
        self.assertIsInstance(trace, dict)
        self.assertGreater(trace["tokens"], 0)
        self.assertIn("<project_context>", relayed["instructions"])
        self.assertIn("<enabled_skill_packages>", relayed["instructions"])

        # Ephemeral session strips all 4 memory tools from both pi_gateway.catalog and pi_codex.mcp_catalog
        eph_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "ephemeral": True, "engine": "codex"},
            self.admin,
        )["session"]["id"]
        eph_op_id = pi_service.prompt(
            eph_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "无痕分析", "modelId": self.codex_model.id},
            self.admin,
        )["operation"]["id"]
        eph_op = PiOperation.objects.get(pk=eph_op_id)
        eph_op.status = "running"
        eph_op.save(update_fields=["status"])

        fake_catalog = [
            {
                "name": tool_name,
                "risk": "read_only",
                "allowedRoles": ["admin", "analyst"],
                "scopePolicy": "principal_scope",
                "execution": {"mode": "direct", "allowedSurfaces": ["pi_agent"]},
            }
            for tool_name in (
                "search_personal_memory",
                "save_personal_memory",
                "delete_personal_memory",
                "archive_personal_memory",
                "read_skill_reference",
                "get_jd_cs_manager",
            )
        ]
        with patch.object(pi_gateway.transport, "catalog", return_value=fake_catalog):
            _, pi_admitted = pi_gateway.catalog(self.admin, eph_op)
            pi_names = {item["name"] for item in pi_admitted}
            self.assertIn("read_skill_reference", pi_names)
            self.assertIn("get_jd_cs_manager", pi_names)
            for mem_tool in pi_gateway.EPHEMERAL_EXCLUDED_TOOLS:
                self.assertNotIn(mem_tool, pi_names)

            codex_admitted = pi_codex.mcp_catalog(self.admin, eph_op)
            codex_names = {item["name"] for item in codex_admitted}
            self.assertIn("read_skill_reference", codex_names)
            self.assertIn("get_jd_cs_manager", codex_names)
            for mem_tool in pi_gateway.EPHEMERAL_EXCLUDED_TOOLS:
                self.assertNotIn(mem_tool, codex_names)

        # Single-shop session hides project_context and omits read_skill_reference hint
        shop_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "shopSelection": {"platform": "京东", "shop": "志高旗舰店"}},
            self.admin,
        )["session"]["id"]
        shop_op_id = pi_service.prompt(
            shop_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "单店分析", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        shop_op = PiOperation.objects.get(pk=shop_op_id)
        shop_appendix = projects.build_agent_context_appendix(shop_op, self.admin, is_subagent_or_reviewer=False)
        self.assertNotIn("<project_context>", shop_appendix)
        self.assertNotIn("project_files.zip", shop_appendix)
        self.assertIn("enabled_skill_packages.zip", shop_appendix)
        self.assertNotIn("亦可直接调用只读工具 `read_skill_reference`", shop_appendix)

    # ------------------------------------------------------------------
    # 6. [P1-1] Ephemeral spawn inheritance, subagent no-project-bind & no main appendix
    # ------------------------------------------------------------------
    def test_ephemeral_pi_spawn_subagent_inheritance_and_no_project_bind(self):
        from ai_assistant.policy import mutation

        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        proj_id = self._create_project_with_files(self.admin, name="子代理隔离测试项目")

        # 1) Ephemeral Pi root session spawns both normal subagent & readOnlyReviewer subagent
        eph_root_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "ephemeral": True, "engine": "pi"},
            self.admin,
        )["session"]["id"]
        eph_root_op_id = pi_service.prompt(
            eph_root_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "临时主任务", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        eph_root_sess = PiSession.objects.get(pk=eph_root_sid)
        eph_root_op = PiOperation.objects.get(pk=eph_root_op_id)
        eph_root_op.status = "running"
        eph_root_op.save(update_fields=["status"])

        fake_catalog = [
            {
                "name": tool_name,
                "risk": "read_only",
                "allowedRoles": ["admin", "analyst"],
                "scopePolicy": "principal_scope",
                "execution": {"mode": "direct", "allowedSurfaces": ["pi_agent"]},
            }
            for tool_name in (
                "search_personal_memory",
                "save_personal_memory",
                "delete_personal_memory",
                "archive_personal_memory",
                "read_skill_reference",
                "get_jd_cs_manager",
            )
        ]

        for ro_flag in (False, True):
            with mutation(self.admin):
                spawned = pi_native.spawn(
                    eph_root_sess,
                    {"task": f"子任务 ro={ro_flag}", "readOnlyReview": ro_flag},
                    eph_root_op,
                    self.admin,
                )
            child_sid = spawned["agentId"]
            child_sess = PiSession.objects.get(pk=child_sid)
            child_op = PiOperation.objects.filter(session=child_sess).order_by("-seq").first()
            self.assertIsNotNone(child_op)
            self.assertTrue(pi_service.is_subagent_session(child_sess))
            self.assertTrue(pi_service.is_session_ephemeral(child_sess))
            self.assertTrue(pi_gateway.is_operation_ephemeral(child_op))
            self.assertTrue(json.loads(child_op.payload_json).get("ephemeral"))

            with patch.object(pi_gateway.transport, "catalog", return_value=fake_catalog):
                _, admitted = pi_gateway.catalog(self.admin, child_op)
                names = {item["name"] for item in admitted}
                for mem_tool in pi_gateway.EPHEMERAL_EXCLUDED_TOOLS:
                    self.assertNotIn(mem_tool, names)

            # link_thread on child session MUST be refused with 400 subagent_session_cannot_bind_project
            with self.assertRaises(AiError) as ctx:
                projects.handle_post(
                    {"action": "link_thread", "projectId": proj_id, "threadKind": "agent", "threadId": child_sid},
                    self.admin,
                )
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, "subagent_session_cannot_bind_project")

        # 2) Ordinary (non-ephemeral) Pi subagent under a project-bound root does NOT get main appendix in _model
        bound_root_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj_id, "engine": "pi"},
            self.admin,
        )["session"]["id"]
        bound_root_op_id = pi_service.prompt(
            bound_root_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "主任务", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        bound_root_sess = PiSession.objects.get(pk=bound_root_sid)
        bound_root_op = PiOperation.objects.get(pk=bound_root_op_id)
        bound_root_op.status = "running"
        bound_root_op.save(update_fields=["status"])

        with mutation(self.admin):
            normal_spawn = pi_native.spawn(
                bound_root_sess,
                {"task": "普通子代理任务", "readOnlyReview": False},
                bound_root_op,
                self.admin,
            )
        normal_child_sid = normal_spawn["agentId"]
        normal_child_sess = PiSession.objects.get(pk=normal_child_sid)
        normal_child_op = PiOperation.objects.filter(session=normal_child_sess).order_by("-seq").first()
        normal_child_op.status = "running"
        normal_child_op.save(update_fields=["status"])

        self.assertIsNone(projects.resolve_agent_bound_project_id(normal_child_sid, self.admin, explicit_project_id=proj_id))

        captured_system: list[str] = []

        def fake_turn(model, messages, system, tools, **kwargs):
            captured_system.append(system)
            return {"text": "ok", "calls": [], "usage": {}, "frame": {}, "providerRequestId": "req-1"}

        with (
            patch.object(pi_gateway.transport, "catalog", return_value=fake_catalog),
            patch.object(pi_gateway.provider, "turn", side_effect=fake_turn),
            patch.object(pi_gateway, "remaining_seconds", return_value=60.0),
            patch.object(pi_native, "authorize", return_value=None),
        ):
            pi_gateway._model(
                {"requestId": "req-sub-1", "messages": [{"role": "user", "content": "hi"}], "tools": []},
                normal_child_op,
                self.admin,
            )
        self.assertEqual(len(captured_system), 1)
        self.assertNotIn("<project_context>", captured_system[0])
        self.assertNotIn("<enabled_skill_packages>", captured_system[0])

    # ------------------------------------------------------------------
    # 7. [P1-2] Symlink TMPDIR allowed while nested symlink dir still blocked
    # ------------------------------------------------------------------
    def test_symlink_tmpdir_supported_while_nested_symlink_dir_still_rejected(self):
        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        pi_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "engine": "pi"},
            self.admin,
        )["session"]["id"]
        pi_op_id = pi_service.prompt(
            pi_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "测试软链TMPDIR", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        pi_op = PiOperation.objects.get(pk=pi_op_id)
        pi_payload = json.loads(pi_op.payload_json)

        with tempfile.TemporaryDirectory() as outer:
            real_tmp = Path(outer) / "real_tmp"
            real_tmp.mkdir()
            sym_tmp = Path(outer) / "sym_tmp"
            sym_tmp.symlink_to(real_tmp)

            old_tempdir = tempfile.tempdir
            try:
                with patch.dict(os.environ, {"TMPDIR": str(sym_tmp)}):
                    tempfile.tempdir = None
                    # 1) Worker materialization under symlink TMPDIR succeeds cleanly
                    files: list[dict] = []
                    pi_worker._append_system_materialized_files(pi_op, self.admin, pi_payload, files, v2=False)
                    self.assertEqual(len(files), 1)
                    self.assertTrue(files[0]["id"].startswith("sys-skill-packages-"))

                    # 2) Direct materialize_enabled_packages into a real subdir under symlink TMPDIR succeeds
                    direct_sub = Path(tempfile.mkdtemp(prefix="direct-ok-"))
                    try:
                        m_ok = skill_packages.materialize_enabled_packages(direct_sub / "skills")
                        self.assertEqual(m_ok["packageCount"], 27)
                    finally:
                        import shutil
                        shutil.rmtree(direct_sub, ignore_errors=True)

                    # 3) Direct nested symlink dir inside TMPDIR is STILL strictly rejected!
                    nested_real = Path(outer) / "nested_real"
                    nested_real.mkdir()
                    nested_sym = sym_tmp / "evil_sym_dir"
                    nested_sym.symlink_to(nested_real)
                    with self.assertRaises(AiError) as ctx:
                        skill_packages.materialize_enabled_packages(nested_sym / "nested")
                    self.assertEqual(ctx.exception.code, "invalid_skill_package")
            finally:
                tempfile.tempdir = old_tempdir

    # ------------------------------------------------------------------
    # 8. [P1-2] Corrupted DB skill package skipped with cleanup & worker degrades safely
    # ------------------------------------------------------------------
    def test_corrupted_skill_package_skipped_with_cleanup_and_worker_degrades_safely(self):
        good = AiSkillPackage.objects.create(
            id="pkg-good-1",
            slug="good-skill",
            name="Good Skill",
            description="ok",
            version=1,
            source_kind="local_sync",
            enabled=True,
            content_sha256="a" * 64,
        )
        AiSkillPackageFile.objects.create(
            id="psf-good-1",
            package=good,
            relative_path="SKILL.md",
            file_role="instructions",
            mime_type="text/markdown",
            content_text="# Good\n",
            size_bytes=7,
            sha256=hashlib.sha256(b"# Good\n").hexdigest(),
        )

        # Corrupted base64 package (SKILL.md sorts before z_broken.png so SKILL.md writes first!)
        bad_b64 = AiSkillPackage.objects.create(
            id="pkg-bad-b64",
            slug="bad-b64-skill",
            name="Bad B64",
            description="broken",
            version=1,
            source_kind="zip_import",
            enabled=True,
            content_sha256="b" * 64,
        )
        AiSkillPackageFile.objects.create(
            id="psf-bad-b64-1",
            package=bad_b64,
            relative_path="SKILL.md",
            file_role="instructions",
            mime_type="text/markdown",
            content_text="# Half written\n",
            size_bytes=15,
            sha256=hashlib.sha256(b"# Half written\n").hexdigest(),
        )
        AiSkillPackageFile.objects.create(
            id="psf-bad-b64-2",
            package=bad_b64,
            relative_path="z_broken.png",
            file_role="asset",
            mime_type="image/png",
            content_text="",
            content_bytes_b64="!!!NOT-VALID-BASE64!!!",
            size_bytes=10,
            sha256="c" * 64,
        )

        # Corrupted path traversal package
        bad_path = AiSkillPackage.objects.create(
            id="pkg-bad-path",
            slug="bad-path-skill",
            name="Bad Path",
            description="traversal",
            version=1,
            source_kind="zip_import",
            enabled=True,
            content_sha256="d" * 64,
        )
        AiSkillPackageFile.objects.create(
            id="psf-bad-path-1",
            package=bad_path,
            relative_path="SKILL.md",
            file_role="instructions",
            mime_type="text/markdown",
            content_text="# Bad\n",
            size_bytes=6,
            sha256=hashlib.sha256(b"# Bad\n").hexdigest(),
        )
        AiSkillPackageFile.objects.create(
            id="psf-bad-path-2",
            package=bad_path,
            relative_path="../escape.py",
            file_role="script",
            mime_type="text/plain",
            content_text="print(1)\n",
            size_bytes=9,
            sha256="e" * 64,
        )

        with tempfile.TemporaryDirectory() as tmp:
            manifest = skill_packages.materialize_enabled_packages(Path(tmp))
            self.assertEqual(manifest["packageCount"], 1)
            self.assertEqual([s["id"] for s in manifest["skills"]], ["good-skill"])
            self.assertTrue((Path(tmp) / "good-skill" / "SKILL.md").is_file())
            self.assertFalse((Path(tmp) / "bad-b64-skill").exists())
            self.assertFalse((Path(tmp) / "bad-path-skill").exists())
            self.assertFalse((Path(tmp) / "escape.py").exists())

        # Even if materialize_enabled_packages raises AiError, worker degrades safely without freezing session
        proj_id = self._create_project_with_files(self.admin, name="降级验证项目")
        pi_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj_id, "engine": "pi"},
            self.admin,
        )["session"]["id"]
        pi_op_id = pi_service.prompt(
            pi_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "测试降级", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        pi_op = PiOperation.objects.get(pk=pi_op_id)
        pi_payload = json.loads(pi_op.payload_json)

        files: list[dict] = []
        with patch.object(
            skill_packages,
            "materialize_enabled_packages",
            side_effect=AiError("simulated target failure", "invalid_skill_package", 400),
        ):
            pi_worker._append_system_materialized_files(pi_op, self.admin, pi_payload, files, v2=False)
        # Skill bundle skipped without raising, while project_files.zip still mounts!
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0]["id"].startswith("sys-project-files-"))

        # Also verify [P2-1]: when pkg_dir ALREADY existed before materialize_enabled_packages,
        # partial files written by a failing package are unlinked cleanly (no half-written residue).
        with tempfile.TemporaryDirectory() as tmp:
            pre_existing = Path(tmp) / "bad-b64-skill"
            pre_existing.mkdir()
            manifest = skill_packages.materialize_enabled_packages(Path(tmp))
            self.assertEqual(manifest["packageCount"], 1)
            self.assertFalse((pre_existing / "SKILL.md").exists())

    # ------------------------------------------------------------------
    # 9. [Round-2 P1-1] Multi-turn V1 persistent volume import never hits file_collision
    # ------------------------------------------------------------------
    def test_v1_multi_turn_persistent_volume_content_addressed_no_file_collision(self):
        import re
        import stat

        skill_packages.sync_local_skills(actor_email=self.admin.email, dry_run=False)
        proj_id = self._create_project_with_files(self.admin, name="多轮V1项目")
        pi_sid = pi_service.create_session(
            {"clientRequestId": secrets.token_hex(8), "projectId": proj_id, "engine": "pi"},
            self.admin,
        )["session"]["id"]
        pi_op_id = pi_service.prompt(
            pi_sid,
            {"clientRequestId": secrets.token_hex(8), "message": "第一轮", "modelId": self.pi_model.id},
            self.admin,
        )["operation"]["id"]
        pi_op = PiOperation.objects.get(pk=pi_op_id)
        pi_payload = json.loads(pi_op.payload_json)

        # Mirror containers/pi-agent/file-transfer.py action=="import" verbatim against a persistent workspace dir
        def simulate_v1_import(workspace_root: Path, import_files: list[dict]) -> list[dict]:
            assert len(import_files) <= 20
            total, results, seen = 0, [], set()
            for item in import_files:
                assert re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item["id"])
                name = item["fileName"]
                assert 1 <= len(name) <= 180 and "/" not in name and "\\" not in name and ":" not in name
                target_dir = workspace_root / "inputs" / item["id"]
                target_dir.mkdir(parents=True, exist_ok=True)
                target = target_dir / name
                assert str(target) not in seen, "file_collision"
                seen.add(str(target))
                data = base64.b64decode(item["base64"], validate=True)
                total += len(data)
                digest_hex = hashlib.sha256(data).hexdigest()
                assert total <= 8 * 1024 * 1024 and len(data) == item["sizeBytes"] and digest_hex == item["sha256"]
                if target.exists():
                    info = target.lstat()
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or hashlib.sha256(target.read_bytes()).hexdigest() != digest_hex
                    ):
                        raise ValueError("file_collision")
                results.append((target, data, digest_hex))
            for target, data, digest_hex in results:
                if not target.exists():
                    with open(target, "xb") as handle:
                        os.chmod(target, 0o600)
                        handle.write(data)
            return [{"path": str(p), "sha256": h, "sizeBytes": len(d)} for p, d, h in results]

        with tempfile.TemporaryDirectory() as ws:
            ws_root = Path(ws)

            # Turn 1: materialize & import into persistent /workspace
            t1_files: list[dict] = []
            pi_worker._append_system_materialized_files(pi_op, self.admin, pi_payload, t1_files, v2=False)
            self.assertEqual(len(t1_files), 2)
            t1_imported = simulate_v1_import(ws_root, t1_files)
            self.assertEqual(len(t1_imported), 2)

            # Between Turn 1 and Turn 2: add a new project file AND edit an enabled skill package file
            extra_md = "# 补充资料\n第二轮新增口径。\n".encode("utf-8")
            projects.handle_post(
                {
                    "action": "upload_file",
                    "projectId": proj_id,
                    "fileName": "turn2_extra.md",
                    "mimeType": "text/markdown",
                    "base64": base64.b64encode(extra_md).decode("ascii"),
                },
                self.admin,
            )
            skill_file = AiSkillPackageFile.objects.filter(
                package__slug="planning-report", relative_path="SKILL.md"
            ).first()
            self.assertIsNotNone(skill_file)
            skill_file.content_text += "\n<!-- turn2 update -->\n"
            skill_file.sha256 = hashlib.sha256(skill_file.content_text.encode("utf-8")).hexdigest()
            skill_file.size_bytes = len(skill_file.content_text.encode("utf-8"))
            skill_file.save(update_fields=["content_text", "sha256", "size_bytes"])

            # Turn 2: re-materialize & import into the SAME persistent /workspace -> zero file_collision!
            t2_files: list[dict] = []
            pi_worker._append_system_materialized_files(pi_op, self.admin, pi_payload, t2_files, v2=False)
            self.assertEqual(len(t2_files), 2)
            self.assertNotEqual(t2_files[0]["sha256"], t1_files[0]["sha256"])
            self.assertNotEqual(t2_files[1]["sha256"], t1_files[1]["sha256"])
            self.assertNotEqual(t2_files[0]["id"], t1_files[0]["id"])
            self.assertNotEqual(t2_files[1]["id"], t1_files[1]["id"])
            t2_imported = simulate_v1_import(ws_root, t2_files)
            self.assertEqual(len(t2_imported), 2)
            self.assertEqual(t2_imported[0]["sha256"], t2_files[0]["sha256"])
            self.assertEqual(t2_imported[1]["sha256"], t2_files[1]["sha256"])
            # Both old & new content-addressed paths coexist cleanly without collision
            for entry in (*t1_imported, *t2_imported):
                self.assertTrue(Path(entry["path"]).is_file())

            # Turn 3: unchanged content re-import is 100% idempotent with identical bundle_id & sha256
            t3_files: list[dict] = []
            pi_worker._append_system_materialized_files(pi_op, self.admin, pi_payload, t3_files, v2=False)
            self.assertEqual([f["id"] for f in t3_files], [f["id"] for f in t2_files])
            self.assertEqual([f["sha256"] for f in t3_files], [f["sha256"] for f in t2_files])
            t3_imported = simulate_v1_import(ws_root, t3_files)
            self.assertEqual(t3_imported, t2_imported)
