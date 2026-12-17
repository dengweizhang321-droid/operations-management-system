"""Normal signed entrypoints with isolated provider replies and synthetic inputs."""
import base64
import hashlib
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from . import capability_probes as probes, chat, configuration, models as m, output_schemas, provider, space, transport
from . import tests as support
from .control_models import AiWriteReceipt
from .policy import AiError, canonical, mutation
from .test_provider_responses import message, reply


def request_identity(path, principal, client_id):
    binding = "\n".join((path, principal.email.lower(), client_id))
    return "w10-probe-" + hashlib.sha256(binding.encode()).hexdigest()


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ModelAdmissionTests(TestCase):
    setUp = support.AiDomainTests.setUp
    user = support.AiDomainTests.user
    call = support.AiDomainTests.call
    image_bytes = support.AiDomainTests.image_bytes

    def probe_call(self, path, fields, *, principal=support.ADMIN, key=None):
        key = key or str(uuid.uuid4())
        return self.call(path, {"action": "test", "clientRequestId": key, **fields}, principal=principal,
                         request_id=request_identity(path, principal, key))

    def enable_schema_declaration(self, protocol="openai_compatible", **generation_options):
        self.model.protocol = protocol
        self.model.generation_options_json = canonical({"structuredOutputSupport": "json_schema", **generation_options})
        self.model.save(update_fields=["protocol", "generation_options_json"])
        return {"id": self.model.id, "expectedVersion": self.model.version, "testMode": "structured_output"}

    def native_reply(self, url, body, *_args, **_kwargs):
        self.assertNotIn("tools", body)
        if url.endswith("/responses"):
            native = body["text"]["format"]
            self.assertIs(native["strict"], True)
        elif url.endswith("/messages"):
            native = body["output_config"]["format"]
        else:
            self.assertEqual(body["response_format"]["type"], "json_schema")
            native = {"type": "json_schema", **body["response_format"]["json_schema"]}
            self.assertIs(native["strict"], True)
        self.assertEqual(native["type"], "json_schema")
        schema = native["schema"]
        nonce = schema["properties"]["goal"]["enum"][0]
        self.assertNotIn(nonce, canonical({k: v for k, v in body.items()
                                           if k in {"messages", "system", "input", "instructions"}}))
        self.assertEqual(set(schema["required"]), set(output_schemas.SKILL_CANDIDATE_V1["required"]))
        value = {key: [] for key in schema["required"]}
        value.update(goal=nonce, body="synthetic method",
                     steps=[{"order": 1, "action": "inspect", "toolName": "", "missingDataBranch": "stop"}])
        content = canonical(value)
        if url.endswith("/responses"):
            return reply([message(content)])
        if url.endswith("/messages"):
            return {"content": [{"type": "text", "text": content}], "stop_reason": "end_turn"}
        return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}

    def test_native_schema_requests_on_three_existing_adapters(self):
        contract = output_schemas.resolve(probes.STRUCTURED_CONTRACT)
        for protocol, options, suffix in (
            ("openai_compatible", {}, "/chat/completions"),
            ("openai_compatible", {"openaiApiMode": "responses"}, "/responses"),
            ("anthropic", {}, "/messages"),
        ):
            with self.subTest(suffix=suffix):
                body = self.enable_schema_declaration(protocol, **options)
                key = str(uuid.uuid4())
                with (patch.object(provider, "decrypt", return_value="synthetic"),
                      patch.object(provider, "bounded_json", side_effect=self.native_reply) as paid):
                    outcome = self.probe_call("/api/ai/models", body, key=key)
                    self.assertEqual(outcome.status_code, 200, outcome.content)
                    self.assertTrue(outcome.json()["ok"])
                    replay = self.probe_call("/api/ai/models", body, key=key)
                    self.assertEqual(replay["X-Teruisi-Write-Replay"], "1")
                    self.assertEqual(paid.call_count, 1)
                    self.assertTrue(paid.call_args.args[0].endswith(suffix))
                self.model.refresh_from_db()
                probes.require_structured(self.model, contract)
                self.assertNotIn("SCHEMA_OK_", self.model.last_test_result)
                self.assertNotIn("synthetic method", self.model.last_test_result)
                with self.assertRaisesRegex(AiError, "尚未通过"):
                    probes.require_structured(self.model, {**contract, "schemaDigest": "different"})
        self.model.version += 1
        self.assertEqual(probes.record(self.model)["structuredOutput"]["status"], "expired")
        with self.assertRaisesRegex(AiError, "尚未通过"):
            probes.require_structured(self.model, contract)

    def test_declaration_json_and_tool_success_do_not_qualify(self):
        body = self.enable_schema_declaration()
        path = "/api/ai/models"
        contract = output_schemas.resolve(probes.STRUCTURED_CONTRACT)
        with patch.object(probes, "tool_roundtrip"):
            probes.run(self.model, support.ADMIN, "synthetic-tool-probe", "tool_roundtrip_json")
        self.model.refresh_from_db()
        self.assertEqual(probes.record(self.model)["nonStreaming"]["status"], "passed")
        with self.assertRaisesRegex(AiError, "尚未通过"):
            probes.require_structured(self.model, contract)
        for content in ('{"goal":"ordinary JSON"}', "READY"):
            with (patch.object(provider, "decrypt", return_value="synthetic"),
                  patch.object(provider, "bounded_json", return_value={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}) as paid):
                denied = self.probe_call(path, body, principal=self.owner)
                self.assertEqual(denied.status_code, 403, denied.content)
                paid.assert_not_called()
                result = self.probe_call(path, body)
                self.assertEqual(result.status_code, 200, result.content)
                self.assertFalse(result.json()["ok"])
                self.assertEqual(result.json()["capabilityProbe"]["structuredOutput"]["status"], "failed")
                paid.assert_called_once()

    def test_unknown_native_result_retains_receipt_and_cannot_replay(self):
        body = self.enable_schema_declaration()
        path = "/api/ai/models"
        key = str(uuid.uuid4())
        other_admin = self.user("second-admin@example.invalid", "admin", None)

        def timeout_while_other_admin_tries(*_args, **_kwargs):
            # The first dispatch reservation must already fence another key
            # before the original provider response is known.
            self.assert_pending(self.probe_call(path, body, principal=other_admin))
            raise transport.ProviderTransportError(stage="response_headers", reason="timeout", request_started=True)

        with (patch.object(provider, "decrypt", return_value="synthetic"),
              patch.object(provider, "bounded_json", side_effect=timeout_while_other_admin_tries) as paid):
            self.assertEqual(self.probe_call(path, body, key=key).status_code, 503)
            self.assertEqual(self.probe_call(path, body, key=key).status_code, 409)
            self.model.refresh_from_db()
            before = self.model.last_test_result
            self.assert_pending(self.probe_call(path, body))
            self.model.refresh_from_db()
            self.assertEqual(self.model.last_test_result, before)
            paid.assert_called_once()
        self.assertEqual(probes.record(self.model)["structuredOutput"]["status"], "inconclusive")
        self.assertEqual(AiWriteReceipt.objects.get(request_id=request_identity(path, support.ADMIN, key)).status, "processing")
        self.assertEqual(AiWriteReceipt.objects.filter(status="processing").count(), 1)
        self.assertEqual(m.AiToolAuditLogs.objects.filter(tool_name="model_probe", status="started").count(), 1)

    def assert_pending(self, response):
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["code"], "conflict")
        self.assertIn("同项测试已受理或结果未知", response.json()["error"])

    def image_profile(self):
        return m.AiSpaceModelProfiles.objects.create(id="image-profile", name="Synthetic images",
            model_name="fixture", base_url="https://api.openai.com/v1", api_key_encrypted="fixture")

    def image_reply(self, url, body, *_args, **_kwargs):
        self.assertEqual(url, "https://api.openai.com/v1/images/generations")
        self.assertEqual(body["n"], 1)
        width, height = map(int, body["size"].split("x"))
        raw = self.image_bytes(width, height)
        return {"data": [{"b64_json": base64.b64encode(raw).decode()}]}

    def test_image_scenes_and_sizes_are_admitted_independently_in_normal_jobs(self):
        profile = self.image_profile()
        path = "/api/ai/space/profiles"
        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", side_effect=self.image_reply) as paid):
            for index, scene_spec in enumerate(space.SCENES):
                scene, size = scene_spec["id"], scene_spec["defaultSize"]
                with self.subTest(scene=scene):
                    template = m.AiSpaceTemplates.objects.create(id=f"template-{scene}", scene=scene,
                        name="fixture", prompt_template="{product_name}", size=size,
                        model_profile_id=profile.id, updated_by=support.ADMIN.email)
                    job_body = {"clientRequestId": f"image-job-{scene}", "scene": scene,
                                "templateId": template.id, "productName": "合成夹具", "count": 1}
                    probe_body = {"id": profile.id, "expectedVersion": profile.version, "scene": scene, "size": size}
                    blocked = self.call("/api/ai/space/jobs", job_body)
                    self.assertEqual(blocked.json()["code"], "image_capability_unverified")
                    self.assertEqual(paid.call_count, index * 2)
                    key = str(uuid.uuid4())
                    passed = self.probe_call(path, probe_body, key=key)
                    self.assertEqual(passed.status_code, 200, passed.content)
                    self.assertTrue(passed.json()["ok"])
                    self.assertIn(scene_spec["description"], paid.call_args.args[1]["prompt"])
                    self.assertEqual(self.probe_call(path, probe_body, key=key)["X-Teruisi-Write-Replay"], "1")
                    self.assertEqual(m.AiSpaceAssets.objects.count(), index)
                    profile.refresh_from_db()
                    with self.assertRaisesRegex(AiError, "尚未通过"):
                        space.require_image_admission(profile, scene, next(other for other in space.SIZES if other != size))
                    meta = self.call("/api/ai/space/meta", method="GET").json()
                    self.assertTrue(next(t for t in meta["templates"] if t["id"] == template.id)["isEnabled"])
                    self.assertEqual(len(meta["profiles"][0]["imageAdmissions"]), index + 1)
                    self.assertEqual(self.call("/api/ai/space/jobs", job_body).status_code, 201)
                    self.assertEqual(space.tick()["status"], "succeeded")
                    self.assertEqual(paid.call_args.args[1]["size"], size)
                    self.assertIn("合成夹具", paid.call_args.args[1]["prompt"])
            self.assertEqual(paid.call_count, len(space.SCENES) * 2)
        self.assertEqual(m.AiSpaceAssets.objects.count(), len(space.SCENES))
        profile.refresh_from_db()
        self.assertEqual(len(space.image_admissions(profile)), len(space.SCENES))
        self.assertEqual(configuration.profile_record(profile)["lastSuccessResult"], "真实图片生成成功")
        with mutation(support.ADMIN):
            configuration.save_model({"id": profile.id, "expectedVersion": profile.version,
                "name": profile.name, "modelName": "candidate-model"}, support.ADMIN, image=True)
        profile.refresh_from_db()
        self.assertEqual(space.image_admissions(profile), [])
        self.assertEqual(m.AiSpaceAssets.objects.count(), len(space.SCENES))

    def test_wrong_size_and_unknown_images_never_open_admission(self):
        profile = self.image_profile()
        profile.last_success_result = "真实图片生成成功"
        profile.save(update_fields=["last_success_result"])
        path = "/api/ai/space/profiles"
        body = {"id": profile.id, "expectedVersion": profile.version, "scene": "promotion", "size": "1536x1024"}
        wrong = {"data": [{"b64_json": base64.b64encode(self.image_bytes(1, 1)).decode()}]}
        other_admin = self.user("second-admin@example.invalid", "admin", None)

        def invalid_then_unknown(*_args, **_kwargs):
            if paid.call_count == 1:
                return wrong
            self.assertEqual(paid.call_count, 2)
            self.assert_pending(self.probe_call(path, body, principal=other_admin))
            raise transport.ProviderTransportError(stage="response_headers", reason="timeout", request_started=True)

        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", side_effect=invalid_then_unknown) as paid):
            self.assertEqual(self.probe_call(path, body, principal=self.owner).status_code, 403)
            self.assertEqual(self.probe_call(path, {**body, "size": "4096x4096"}).status_code, 400)
            self.assertEqual(self.probe_call(path, {**body, "expectedVersion": 2}).status_code, 409)
            paid.assert_not_called()
            failed = self.probe_call(path, body)
            self.assertEqual(failed.status_code, 200, failed.content)
            self.assertFalse(failed.json()["ok"])
            key = str(uuid.uuid4())
            self.assertEqual(self.probe_call(path, body, key=key).status_code, 503)
            self.assertEqual(self.probe_call(path, body, key=key).status_code, 409)
            self.assert_pending(self.probe_call(path, body))
            self.assertEqual(paid.call_count, 2)
        profile.refresh_from_db()
        self.assertEqual(space.image_admissions(profile), [])
        self.assertEqual(profile.last_success_result, "真实图片生成成功")
        self.assertEqual(AiWriteReceipt.objects.filter(status="processing").count(), 1)
        self.assertEqual(m.AiToolAuditLogs.objects.filter(tool_name=space.IMAGE_PROBE_AUDIT, status="started").count(), 2)

    def test_known_terminal_probes_allow_explicit_new_attempts(self):
        with (patch.object(provider, "decrypt", return_value="synthetic"),
              patch.object(provider, "bounded_json", side_effect=self.native_reply) as paid):
            body = self.enable_schema_declaration()
            for _ in range(2):
                self.assertTrue(self.probe_call("/api/ai/models", body).json()["ok"])
            self.assertEqual(paid.call_count, 2)
        profile = self.image_profile()
        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", side_effect=self.image_reply) as paid):
            body = {"id": profile.id, "expectedVersion": profile.version, "scene": "promotion", "size": "1536x1024"}
            for _ in range(2):
                self.assertTrue(self.probe_call("/api/ai/space/profiles", body).json()["ok"])
            self.assertEqual(paid.call_count, 2)

    def test_old_unknown_receipts_remain_fenced_without_blocking_other_image_sizes(self):
        profile = self.image_profile()
        native = self.enable_schema_declaration()
        image = {"id": profile.id, "expectedVersion": profile.version, "scene": "promotion", "size": "1536x1024"}
        cases = [
            ("/api/ai/models", native, "model_probe", {"modelId": self.model.id, "mode": "structured_output"}),
            ("/api/ai/space/profiles", image, space.IMAGE_PROBE_AUDIT,
             {"modelId": profile.id, "profileVersion": profile.version, "scene": "promotion", "size": "1536x1024"}),
        ]
        for path, body, name, arguments in cases:
            old_id = request_identity(path, support.ADMIN, str(uuid.uuid4()))
            AiWriteReceipt.objects.create(request_id=old_id, path=path, method="POST", status="stale_manual_review",
                created_at=timezone.now() - timedelta(days=14))
            chat.audit(support.ADMIN, old_id, name, "started", arguments=arguments)
            with patch.object(provider, "bounded_json") as text_paid, patch.object(space.transport, "bounded_json") as image_paid:
                self.assert_pending(self.probe_call(path, body))
                text_paid.assert_not_called()
                image_paid.assert_not_called()
        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", side_effect=self.image_reply) as paid):
            self.assertTrue(self.probe_call("/api/ai/space/profiles", {**image, "size": "1024x1536"}).json()["ok"])
            paid.assert_called_once()

    def test_valid_png_with_relay_default_dimensions_is_accepted_and_records_actual_size(self):
        profile = self.image_profile()
        template = m.AiSpaceTemplates.objects.create(
            id="template-relay-size",
            scene="product_main",
            name="电商商品主图",
            prompt_template="{product_name}",
            size="1024x1024",
            model_profile_id=profile.id,
            updated_by=support.ADMIN.email,
        )
        relay_png = self.image_bytes(1536, 1024)
        relay_reply = {
            "data": [
                {
                    "b64_json": "data:image/png;base64," + base64.b64encode(relay_png).decode() + "\n",
                    "size": "1536x1024",
                }
            ]
        }
        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", return_value=relay_reply) as paid):
            passed = self.probe_call(
                "/api/ai/space/profiles",
                {"id": profile.id, "expectedVersion": profile.version, "scene": "product_main", "size": "1024x1024"},
            )
            self.assertEqual(passed.status_code, 200, passed.content)
            payload = passed.json()
            self.assertTrue(payload["ok"])
            self.assertIn("1536x1024", payload["message"])
            self.assertIn("strict 1:1 square aspect ratio", paid.call_args.args[1]["prompt"])
            created = self.call(
                "/api/ai/space/jobs",
                {
                    "clientRequestId": "relay-size-job-1",
                    "scene": "product_main",
                    "templateId": template.id,
                    "productName": "不锈钢切菜机",
                    "count": 1,
                },
            )
            self.assertEqual(created.status_code, 201, created.content)
            self.assertEqual(space.tick()["status"], "succeeded")
            self.assertIn("strict 1:1 square aspect ratio", paid.call_args.args[1]["prompt"])
        asset = m.AiSpaceAssets.objects.get()
        self.assertEqual((asset.width, asset.height), (1536, 1024))
        downloaded = space.download(asset.id, self.owner)
        self.assertEqual(base64.b64decode(downloaded["base64"]), relay_png)

    def test_palette_png_jpeg_normalization_and_tick_diagnostic_error_message(self):
        import os
        import struct
        import subprocess
        import tempfile
        import zlib

        def chunk(kind, data):
            return (
                struct.pack(">I", len(data))
                + kind
                + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
            )

        # 1) 8-bit indexed palette PNG (color=3 + PLTE) passes png() directly
        palette_png = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 128, 128, 8, 3, 0, 0, 0))
            + chunk(b"PLTE", b"\xff\xff\xff\x10\x20\x30")
            + chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * 128) * 128))
            + chunk(b"IEND", b"")
        )
        self.assertEqual(space.png(palette_png), (128, 128))

        # 2) Valid JPEG returned by relay normalizes to bounded PNG via sips on macOS
        if os.path.isfile("/usr/bin/sips"):
            with tempfile.TemporaryDirectory() as tmpdir:
                p_in = os.path.join(tmpdir, "src.png")
                j_out = os.path.join(tmpdir, "src.jpg")
                with open(p_in, "wb") as f:
                    f.write(self.image_bytes(1254, 1254))
                subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", p_in, "--out", j_out], capture_output=True, check=True)
                with open(j_out, "rb") as f:
                    valid_jpeg = f.read()
            norm_png, nw, nh = space._normalize_image_to_bounded_png(valid_jpeg)
            self.assertEqual((nw, nh), (1254, 1254))
            self.assertEqual(space.png(norm_png), (1254, 1254))

        # 3) tick() surfaces controlled AiError message instead of swallowing cause
        profile = self.image_profile()
        template = m.AiSpaceTemplates.objects.create(
            id="template-tick-err",
            scene="product_main",
            name="电商商品主图",
            prompt_template="{product_name}",
            size="1024x1024",
            model_profile_id=profile.id,
            updated_by=support.ADMIN.email,
        )
        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", side_effect=self.image_reply)):
            self.assertTrue(
                self.probe_call(
                    "/api/ai/space/profiles",
                    {"id": profile.id, "expectedVersion": profile.version, "scene": "product_main", "size": "1024x1024"},
                ).json()["ok"]
            )
        created = self.call(
            "/api/ai/space/jobs",
            {
                "clientRequestId": "tick-err-job-1",
                "scene": "product_main",
                "templateId": template.id,
                "productName": "不锈钢保温桶",
                "count": 1,
            },
        )
        self.assertEqual(created.status_code, 201)
        with (patch.object(space, "decrypt", return_value="synthetic"),
              patch.object(space.transport, "bounded_json", return_value={"data": [{"url": "https://cdn.example.invalid/x.png"}]})):
            self.assertEqual(space.tick()["status"], "failed")
        item = m.AiSpaceJobItems.objects.get(job_id=created.json()["item"]["id"])
        self.assertIn("仅返回图片链接", item.error_message)
        self.assertIn("已禁止自动重复付费", item.error_message)

    def test_url_only_and_non_png_image_responses_report_specific_diagnostic_errors(self):
        profile = self.image_profile()
        cases = [
            ({"data": [{"url": "https://cdn.example.invalid/out.png"}]}, "仅返回图片链接"),
            ({"data": [{"b64_json": base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 64).decode()}]}, "JPEG"),
            ({"data": [{"b64_json": base64.b64encode(b"RIFF\x20\x00\x00\x00WEBP" + b"\x00" * 32).decode()}]}, "WebP"),
        ]
        for reply_body, expected_fragment in cases:
            with self.subTest(expected_fragment=expected_fragment):
                with (patch.object(space, "decrypt", return_value="synthetic"),
                      patch.object(space.transport, "bounded_json", return_value=reply_body)):
                    failed = self.probe_call(
                        "/api/ai/space/profiles",
                        {"id": profile.id, "expectedVersion": profile.version, "scene": "product_main", "size": "1024x1024"},
                    )
                    self.assertEqual(failed.status_code, 200, failed.content)
                    self.assertFalse(failed.json()["ok"])
                    self.assertIn(expected_fragment, failed.json()["message"])
