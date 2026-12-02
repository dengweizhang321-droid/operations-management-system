"""Multimodal image attachment support for web AI Chat."""
import base64
import json
import struct
import zlib
from unittest.mock import patch

from django.test import TestCase, override_settings

from . import chat, models as m
from .model_capabilities import estimate_tokens, fit_context
from .policy import AiError, digest
from . import tests as fixtures

REPLY = {"text": "图片已识别。", "calls": [], "frame": {"role": "assistant", "content": "图片已识别。"}}


def _tiny_png_base64() -> str:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\x20\x20" * 2) * 2))
        + chunk(b"IEND", b"")
    )
    return base64.b64encode(raw).decode("ascii")


@override_settings(DJANGO_PROCESS_ROLE="development", DJANGO_ENVIRONMENT="test")
class ChatImageAttachmentTests(TestCase):
    user = fixtures.AiDomainTests.user

    def setUp(self):
        fixtures.AiDomainTests.setUp(self)

    def _ask(self, client_id: str, **extra):
        body = {"clientRequestId": client_id, "message": extra.pop("message", "请分析这张图"), **extra}
        captured = []

        def fake_turn(model, frames, system, tools, **kwargs):
            captured.append(json.loads(json.dumps(frames)))
            return REPLY

        with patch.object(chat.transport, "catalog", return_value=fixtures.CATALOG), \
                patch.object(chat.provider, "turn", side_effect=fake_turn) as turn:
            result = chat.answer(body, self.owner, client_id)
        return result, turn, captured

    def test_openai_compatible_chat_attaches_image_url_block_and_persists_metadata(self):
        b64 = _tiny_png_base64()
        result, _, captured = self._ask("img-openai", images=[{"name": "sales.png", "mimeType": "image/png", "base64": b64}])
        last_content = captured[0][-1]["content"]
        self.assertIsInstance(last_content, list)
        self.assertEqual(last_content[0]["type"], "text")
        self.assertIn("请分析这张图", last_content[0]["text"])
        self.assertEqual(last_content[1]["type"], "image_url")
        self.assertEqual(last_content[1]["image_url"]["url"], "data:image/png;base64," + b64)

        stored_user = m.AiConversationMessages.objects.filter(conversation_id=result["conversationId"], role="user").first()
        meta = json.loads(stored_user.execution_json)
        self.assertEqual(len(meta["attachments"]), 1)
        self.assertEqual(meta["attachments"][0]["name"], "sales.png")
        self.assertEqual(meta["attachments"][0]["mimeType"], "image/png")
        self.assertNotIn(b64, stored_user.execution_json)

    def test_anthropic_chat_attaches_base64_image_block_and_allows_empty_text(self):
        self.model.protocol = "anthropic"
        self.model.save(update_fields=["protocol"])
        b64 = _tiny_png_base64()
        result, _, captured = self._ask("img-anthropic", message="", images=[{"name": "chart.png", "mimeType": "image/png", "base64": b64}])
        last_content = captured[0][-1]["content"]
        self.assertIsInstance(last_content, list)
        self.assertEqual(last_content[0]["type"], "image")
        self.assertEqual(last_content[0]["source"]["media_type"], "image/png")
        self.assertEqual(last_content[0]["source"]["data"], b64)
        self.assertEqual(last_content[1]["type"], "text")
        self.assertIn("请查看并分析附带的图片", last_content[1]["text"])
        self.assertEqual(result["outcome"], "answered")

    def test_invalid_mime_magic_or_count_rejected_without_receipt(self):
        b64 = _tiny_png_base64()
        for bad in (
            [{"name": "fake.jpg", "mimeType": "image/jpeg", "base64": b64}],
            [{"name": "bad.gif", "mimeType": "image/gif", "base64": b64}],
            [{"name": f"img{i}.png", "mimeType": "image/png", "base64": b64} for i in range(5)],
            "not-a-list",
        ):
            with self.subTest(bad=bad), self.assertRaises(AiError) as caught:
                self._ask("bad-img-" + str(abs(hash(str(bad)))), images=bad)
            self.assertEqual(caught.exception.status, 400)
        self.assertEqual(m.AiChatRequestReceipts.objects.count(), 0)

    def test_empty_images_list_keeps_legacy_request_digest(self):
        result, _, _ = self._ask("img-empty-digest", message="查询数据水位", images=[])
        receipt = m.AiChatRequestReceipts.objects.get(client_request_id="img-empty-digest")
        legacy = json.dumps([None, None, "查询数据水位", None], ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(receipt.request_digest, digest(legacy))
        self.assertEqual(result["outcome"], "answered")

    def test_token_estimation_uses_bounded_image_cost(self):
        fake_large_b64 = "A" * 300_000
        frame = {"role": "user", "content": [
            {"type": "text", "text": "看图"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + fake_large_b64}},
        ]}
        tokens = estimate_tokens({"system": "sys", "messages": [frame], "tools": []})
        self.assertLess(tokens, 3000)
        fitted, info = fit_context(self.model, [frame], "sys", [])
        self.assertEqual(len(fitted), 1)
        self.assertLess(info["estimatedInputTokens"], 3000)
