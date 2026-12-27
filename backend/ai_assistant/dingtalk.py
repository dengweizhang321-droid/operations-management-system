"""Trusted Stream ingress, 3-tier RBAC, multimodal parsing, in-DingTalk confirm loop & durable delivery."""
from __future__ import annotations

import base64
from contextlib import nullcontext
from datetime import timedelta, datetime, UTC
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from django.db import connection
from django.utils import timezone
from sales.auth import Principal
from . import models as m, chat, dingtalk_confirm, dingtalk_display, dingtalk_format, replenishment_actions, transport
from .policy import (
    AiError,
    EMPTY_BUSINESS_SCOPE,
    canonical,
    current_principal,
    digest,
    dingtalk_colleague_scope,
    fields,
    is_dingtalk_colleague_principal,
    mutation,
    text,
    valid_scope,
)

ACTIVE = ("queued", "running", "ready", "sending")
DINGTALK_REQUEST_BUDGET_SECONDS = 360
DINGTALK_MAX_ACTIVE_QUEUE = 48
_SUPPORTED_MSGTYPES = frozenset({"text", "audio", "picture", "file", "richText"})
_CONFIRM_CMD_RE = re.compile(r"^(?:确认|同意|执行)\s*#?([23456789A-HJ-NP-Z]{4,6})$", re.I)
_CANCEL_CMD_RE = re.compile(r"^(?:取消|驳回|拒绝)\s*#?([23456789A-HJ-NP-Z]{4,6})(?:\s+.*)?$", re.I)
_LEADING_BOT_MENTION_RE = re.compile(r"^(?:[\s\u2005\u00a0]*[@＠]志高助手[\s\u2005\u00a0]*|[\s\u2005\u00a0]*[@＠][^\s@＠\u2005\u00a0]+[\s\u2005\u00a0]+)+")
_TRAILING_BOT_MENTION_RE = re.compile(r"(?:[\s\u2005\u00a0]+[@＠][^\s@＠\u2005\u00a0]+[\s\u2005\u00a0]*)+$")


def _strip_at_mentions(prompt: str) -> str:
    cleaned = (prompt or "").replace("\u2005", " ").replace("\u00a0", " ").strip()
    cleaned = _LEADING_BOT_MENTION_RE.sub("", cleaned).strip()
    cleaned = _TRAILING_BOT_MENTION_RE.sub("", cleaned).strip()
    return cleaned


def _is_confirm_shortcut(prompt: str) -> bool:
    stripped = _strip_at_mentions(prompt)
    return bool(_CONFIRM_CMD_RE.match(stripped) or _CANCEL_CMD_RE.match(stripped))


def _bare_word(prompt: str, conversation_type: str) -> str:
    return dingtalk_confirm.bare_word(_strip_at_mentions(prompt) if conversation_type == "2" else prompt)


def _bare_word_with_pending(item) -> bool:
    session = item.session
    return bool(_bare_word(item.prompt, session.conversation_type)
                and dingtalk_confirm.listable(session, session.owner_email))


def opaque(value, name, maximum=160):
    if not isinstance(value, str) or not value or len(value) > maximum or "," in value or value.startswith("-") or value != value.strip() or any(ord(c) < 33 for c in value):
        raise AiError(name + " 无效")
    return value


def load_config(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32768:
        raise AiError("钉钉问数配置必须为有界普通文件")
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise AiError("钉钉配置包含重复字段")
            result[key] = value
        return result
    config = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    validate_config(config)
    return config


def validate_config(config):
    required = {"version", "enabled", "profile", "corpId", "unifiedAppId", "robotCode", "robotName", "groups", "bindings"}
    fields(config, required | {"policyVersion", "allowAllColleagues", "identitySource"}, required)
    if type(config["version"]) is not int or config["version"] not in (1, 2) or type(config["enabled"]) is not bool or config["robotName"] != "志高助手":
        raise AiError("钉钉问数配置版本或机器人名称无效")
    if "allowAllColleagues" in config and type(config["allowAllColleagues"]) is not bool:
        raise AiError("全员同事问答开关无效")
    if "identitySource" in config and config["identitySource"] not in ("config", "access_control"):
        raise AiError("钉钉授权来源配置无效")
    if config["version"] == 2 and (type(config.get("policyVersion")) is not int or config["policyVersion"] < 1):
        raise AiError("AI 群配置版本无效")
    for key in ("profile", "corpId", "unifiedAppId", "robotCode"):
        opaque(config[key], key)
    if config["profile"].split(":")[0] != config["corpId"]:
        raise AiError("钉钉组织与授权 profile 不一致")
    if not isinstance(config["groups"], list) or len(config["groups"]) > 30:
        raise AiError("最多允许 30 个指定群")
    group_ids = set()
    for group in config["groups"]:
        fields(group, {"id", "name"}, {"id", "name"})
        opaque(group["id"], "group", 256)
        text(group["name"], "群名称", 100)
        if group["id"] in group_ids:
            raise AiError("群 ID 不能重复")
        group_ids.add(group["id"])
    bindings = config["bindings"]
    if not isinstance(bindings, list) or not 0 <= len(bindings) <= 30:
        raise AiError("请配置 0–30 个钉钉账号绑定")
    if not bindings and config.get("identitySource") != "access_control":
        import os
        if os.getenv("TERUISI_DINGTALK_IDENTITY_SOURCE", "").strip() != "access_control":
            raise AiError("请配置 1–30 个钉钉账号绑定")
    senders = set()
    for item in bindings:
        fields(item, {"senderId", "ownerEmail", "role", "scope"}, {"senderId", "ownerEmail", "role", "scope"})
        sender = opaque(item["senderId"], "senderId")
        if sender in senders:
            raise AiError("钉钉用户绑定重复")
        senders.add(sender)
        email = opaque(item["ownerEmail"], "ownerEmail", 320)
        if "@" not in email or email != email.lower() or item["role"] not in {"analyst", "operator", "admin"} or not valid_scope(item["scope"]) or len(canonical(item["scope"]).encode()) > 16000:
            raise AiError("系统账号、角色或范围快照无效")
    return config


def use_account_directory(config) -> bool:
    import os
    return (
        config.get("identitySource") == "access_control"
        or os.getenv("TERUISI_DINGTALK_IDENTITY_SOURCE", "").strip() == "access_control"
    )


def lookup_bot_principal_from_accounts(corp_id: str, sender: str):
    """Always query access_control_login_identities fresh (no cache, no config fallback)."""
    from access_control.models import LoginIdentity

    row = (
        LoginIdentity.objects.select_related("user")
        .filter(provider="dingtalk", corp_id=corp_id, staff_id=sender)
        .first()
    )
    if row is None:
        return None
    user = row.user
    if row.status != "active" or user.status != "active":
        # Disabled accounts MUST be denied outright, never treated as unbound colleagues.
        raise AiError("账号已停用", "access_denied", 403)
    if not row.bot_enabled:
        # Active user with bot_enabled=False behaves like an unbound colleague.
        return None
    if user.role_id not in {"analyst", "operator", "admin"}:
        raise AiError("当前角色无权使用钉钉机器人", "access_denied", 403)
    if isinstance(user.scope, dict) and "stores" in user.scope:
        raise AiError("店铺账号无权使用钉钉机器人", "access_denied", 403)
    if not valid_scope(user.scope):
        raise AiError("账号数据范围不支持钉钉机器人", "access_denied", 403)
    return Principal(user.email, user.display_name, user.role_id, user.scope)


def _colleague_principal_for(sender: str):
    safe_sender = re.sub(r"[^a-z0-9._-]", "_", sender.lower())[:64] or "user"
    colleague = Principal(
        f"colleague-{safe_sender}@dingtalk.local",
        f"钉钉同事({sender[-4:]})",
        "viewer",
        dict(EMPTY_BUSINESS_SCOPE),
    )
    return current_principal(colleague, write=True, background=True)


def principal_for(config, sender):
    if not config["enabled"]:
        raise AiError("钉钉问数未启用", "access_denied", 403)
    if use_account_directory(config):
        principal = lookup_bot_principal_from_accounts(config["corpId"], sender)
        if principal is not None:
            return current_principal(principal, write=True, background=True)
        if config.get("allowAllColleagues") is True:
            return _colleague_principal_for(sender)
        raise AiError("钉钉用户尚未绑定", "dingtalk_sender_unbound", 403)
    binding = next((b for b in config["bindings"] if b["senderId"] == sender), None)
    if binding:
        principal = Principal(binding["ownerEmail"], binding["ownerEmail"], binding["role"], binding["scope"])
        return current_principal(principal, write=True, background=True)
    if config.get("allowAllColleagues") is True:
        return _colleague_principal_for(sender)
    raise AiError("钉钉用户尚未绑定", "dingtalk_sender_unbound", 403)


def _extract_inbound_message(data: dict) -> tuple[str, list[dict]]:
    """Extract normalized prompt and multimodal attachment descriptors from DingTalk Stream payload."""
    msgtype = data.get("msgtype")
    if msgtype not in _SUPPORTED_MSGTYPES:
        raise AiError("仅支持文本、语音、图片、文件和图文混排消息", "dingtalk_unsupported_message")
    attachments: list[dict] = []
    if msgtype == "text":
        if not isinstance(data.get("text"), dict):
            raise AiError("文本消息正文无效", "dingtalk_invalid_text")
        prompt = text(data["text"].get("content"), "消息", 4000)
        return prompt, attachments

    content = data.get("content")
    if not isinstance(content, dict):
        raise AiError("消息内容格式无效", "dingtalk_invalid_text")

    if msgtype == "audio":
        recognition = str(content.get("recognition") or "").strip()
        if not recognition:
            raise AiError("语音消息未包含可识别文字", "dingtalk_invalid_text")
        return text(recognition, "语音内容", 4000), attachments

    if msgtype == "picture":
        code = str(content.get("downloadCode") or "").strip()
        if not code:
            raise AiError("图片消息缺少 downloadCode", "dingtalk_invalid_text")
        attachments.append({"kind": "picture", "downloadCode": code, "fileName": "dingtalk-picture.png"})
        return "请查看并分析这张图片", attachments

    if msgtype == "file":
        code = str(content.get("downloadCode") or "").strip()
        file_name = str(content.get("fileName") or "attachment.bin").strip()[:120]
        if not code:
            raise AiError("文件消息缺少 downloadCode", "dingtalk_invalid_text")
        attachments.append({"kind": "file", "downloadCode": code, "fileName": file_name})
        return f"请阅读并分析附带文件：{file_name}", attachments

    # richText
    parts = content.get("richText")
    if not isinstance(parts, list) or not parts:
        raise AiError("图文消息内容为空", "dingtalk_invalid_text")
    texts = []
    for idx, part in enumerate(parts[:20]):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str) and part["text"].strip():
            texts.append(part["text"].strip())
        elif part.get("downloadCode"):
            attachments.append({
                "kind": "picture",
                "downloadCode": str(part["downloadCode"]).strip(),
                "fileName": f"richtext-{idx + 1}.png",
            })
    prompt_str = "\n".join(texts).strip()
    if not prompt_str and attachments:
        prompt_str = "请查看并分析附带的图片"
    if not prompt_str:
        raise AiError("图文消息正文无效", "dingtalk_invalid_text")
    return text(prompt_str, "消息", 4000), attachments[:4]


def accept(config, data):
    """Called only with SDK-authenticated application messages, never HTTP bodies."""
    validate_config(config)
    if not isinstance(data, dict) or len(canonical(data).encode()) > 32768:
        raise AiError("钉钉消息格式无效", "dingtalk_invalid_envelope")
    if data.get("robotCode") != config["robotCode"] or data.get("senderCorpId") != config["corpId"]:
        raise AiError("钉钉消息应用或组织不匹配", "dingtalk_identity_mismatch", 403)
    sender = opaque(data.get("senderStaffId"), "senderStaffId")
    principal = principal_for(config, sender)
    kind = data.get("conversationType")
    external = opaque(data.get("conversationId"), "conversationId", 256)
    if kind not in ("1", "2"):
        raise AiError("仅支持单聊和群内 @ 提问", "dingtalk_unsupported_message")
    if kind == "2" and (data.get("isInAtList") is not True or external not in {g["id"] for g in config["groups"]}):
        raise AiError("只接收指定群内 @ 机器人的提问", "dingtalk_group_not_allowed", 403)
    message_id = opaque(data.get("msgId"), "msgId", 256)
    prompt, attachments = _extract_inbound_message(data)
    body = data.get("text") if isinstance(data.get("text"), dict) else {}
    content = data.get("content") if isinstance(data.get("content"), dict) else {}
    # Only plain typed words count. Anything extra may be a quote of an older message.
    typed = (data.get("msgtype") == "text" and set(body) <= {"content"}
             and not (data.get("originalMsgId") or data.get("originalProcessQueryKey")
                      or content.get("isReplyMsg") or content.get("repliedMsg")))
    if not attachments and not typed and _bare_word(prompt, kind):
        # A transcription, or an answer to some quoted message we do not keep: it needs the code.
        attachments = [{"kind": "not_typed"}]
    config_sha = digest(config)
    session_key = digest([config_sha, sender, kind, external, principal.email, principal.scope])
    receipt_key = digest([config["corpId"], config["robotCode"], message_id])
    payload_sha = digest([session_key, prompt, attachments]) if attachments else digest([session_key, prompt])
    with dingtalk_colleague_scope(), mutation(principal):
        previous = m.AiDingTalkReceipt.objects.filter(pk=receipt_key).first()
        if previous:
            if previous.payload_digest != payload_sha:
                raise AiError("消息 ID 已绑定其他内容", "conflict", 409)
            return previous.id
        created = data.get("createAt")
        now_ms = int(timezone.now().timestamp() * 1000)
        if type(created) is not int or not now_ms - 600000 <= created <= now_ms + 60000:
            raise AiError("消息已过期或时间无效", "dingtalk_message_expired")
        if (m.AiDingTalkReceipt.objects.filter(status__in=ACTIVE).count() >= DINGTALK_MAX_ACTIVE_QUEUE or
                m.AiDingTalkReceipt.objects.filter(session__sender_id=sender, updated_at__gte=timezone.now()-timedelta(minutes=1)).count() >= 6):
            raise AiError("问数队列繁忙", "ai_chat_quota_exceeded", 429)
        session, _ = m.AiDingTalkSession.objects.get_or_create(pk=session_key, defaults={
            "config_digest": config_sha, "corp_id": config["corpId"], "robot_code": config["robotCode"],
            "sender_id": sender, "conversation_type": kind, "external_conversation_id": external,
            "owner_email": principal.email, "scope_json": canonical(principal.scope),
        })
        m.AiDingTalkReceipt.objects.create(
            id=receipt_key,
            session=session,
            payload_digest=payload_sha,
            prompt=prompt,
            attachments_json=canonical(attachments) if attachments else "[]",
            # The send time. A clock ahead of ours cannot put it after the moment it arrived.
            created_at=min(datetime.fromtimestamp(created / 1000, UTC), timezone.now()),
        )
    return receipt_key


def guard(session, config):
    validate_config(config)
    if session.config_digest != digest(config):
        raise AiError("问数配置已改变，旧请求停止", "access_denied", 403)
    principal = principal_for(config, session.sender_id)
    if principal.email != session.owner_email or canonical(principal.scope) != session.scope_json:
        raise AiError("问数身份或数据范围已改变", "access_denied", 403)
    return principal


def defuse(value):
    # Do not cause clients to fetch model-controlled images or links.
    value = re.sub(r"!\[[^\]]*\]\([^)]*\)", "[图片未外发]", value)
    value = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"(?:https?://|www\.)\S+", "[链接未外发]", value, flags=re.I)
    return value.replace("@", "＠").replace("<", "＜").replace(">", "＞")


def plain_reply(value, *, truncate=True):
    value = defuse(text(value, "回复", 48000))
    if len(value) > 3000:
        if not truncate:
            raise AiError("已校验的监控内容超过渠道容量，未截断投递", "schedule_content_too_large", 409)
        value = value[:2900] + "\n（回复较长，已截断；请缩小范围继续提问。）"
    return value


def mark(row, status, code=""):
    with mutation():
        row.status, row.error_code, row.updated_at = status, code, timezone.now()
        row.save(update_fields=["status", "error_code", "updated_at"])


def recover_interrupted():
    """Only run while holding the process singleton lock. Never replay paid calls."""
    with mutation():
        for row in m.AiDingTalkReceipt.objects.filter(status="running").select_related("session")[:24]:
            m.AiChatRequestReceipts.objects.filter(owner_email=row.session.owner_email, client_request_id="ding-"+row.id,
                status__in=["processing", "dispatched"]).update(status="unknown", error_code="ai_chat_result_unknown", completed_at=timezone.now())
        m.AiDingTalkReceipt.objects.filter(status__in=["running", "sending"]).update(
            status="unknown", error_code="interrupted_result_unknown", updated_at=timezone.now())
        m.AiDingTalkReceipt.objects.filter(ack_status="sending").update(ack_status="unknown")


def _detect_image_mime(raw: bytes) -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return "image/png"


def _load_inbound_attachments(config, attachments_json: str, media_downloader) -> tuple[list[dict], list[dict]]:
    try:
        items = json.loads(attachments_json or "[]")
    except ValueError:
        return [], []
    if not isinstance(items, list) or not items:
        return [], []
    from . import dingtalk_transport
    downloader = media_downloader or (lambda cfg, code: dingtalk_transport.download_robot_media(cfg, code))
    images: list[dict] = []
    documents: list[dict] = []
    for item in items[:4]:
        if not isinstance(item, dict) or not item.get("downloadCode"):
            continue
        raw = downloader(config, str(item["downloadCode"]))
        kind = item.get("kind")
        file_name = str(item.get("fileName") or "attachment")
        if kind == "picture":
            mime = _detect_image_mime(raw)
            images.append({
                "name": file_name,
                "mimeType": mime,
                "dataUrl": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}",
            })
        elif kind == "file":
            documents.append({
                "name": file_name,
                "dataBase64": base64.b64encode(raw).decode("ascii"),
            })
    return images, documents


def _handle_confirm_shortcut(
    prompt: str,
    principal,
    config_reader,
    *,
    session=None,
    claim_check=None,
) -> tuple[str, list[dict]] | None:
    """Handle in-DingTalk `确认 XXXX` / `取消 XXXX` (including `@志高助手 确认 XXXX` in groups)
    with exact per-draft RBAC enforcement via `action_drafts`."""
    stripped = _strip_at_mentions(prompt)
    m_confirm = _CONFIRM_CMD_RE.match(stripped)
    m_cancel = _CANCEL_CMD_RE.match(stripped)
    if not m_confirm and not m_cancel:
        return None
    if principal.role not in {"operator", "admin"} or principal.scope is not None:
        return "⚠️ 仅无数据范围限制的管理员或运营人员可在钉钉内确认或取消系统与业务操作草稿。", []

    conv_type = str(getattr(session, "conversation_type", "") or "")
    conv_id = str(getattr(session, "external_conversation_id", "") or "")
    from . import action_drafts, action_outcomes
    if m_confirm:
        code = m_confirm.group(1).upper()
        try:
            res = action_drafts.confirm_by_code(
                code,
                principal,
                config_reader=config_reader,
                conversation_type=conv_type,
                conversation_id=conv_id,
                claim_check=claim_check,
            )
            item = res["item"]
            deliveries = []
            seen_file_ids: set[str] = set()
            for pre_saved in res.get("deliveries") or []:
                if isinstance(pre_saved, dict) and pre_saved.get("fileId") and pre_saved["fileId"] not in seen_file_ids:
                    seen_file_ids.add(str(pre_saved["fileId"]))
                    deliveries.append({
                        "source": "generated_file",
                        "fileId": pre_saved["fileId"],
                        "fileName": pre_saved.get("fileName") or "attachment.xlsx",
                        "kind": pre_saved.get("kind") or "file",
                    })
            if res.get("delivery"):
                dlv = res["delivery"]
                if dlv.get("fileId") and dlv["fileId"] not in seen_file_ids:
                    seen_file_ids.add(str(dlv["fileId"]))
                    deliveries.append({
                        "source": "generated_file",
                        "fileId": dlv["fileId"],
                        "fileName": dlv.get("fileName") or "attachment",
                        "kind": dlv.get("kind") or "file",
                    })
                elif dlv.get("contentBase64"):
                    raw_dlv = base64.b64decode(dlv["contentBase64"])
                    stored = action_drafts.save_generated_file(
                        {
                            "fileName": dlv["fileName"],
                            "format": "png" if dlv.get("kind") == "image" else dlv["fileName"].rsplit(".", 1)[-1].lower(),
                            "mimeType": dlv.get("mimeType", "image/png"),
                            "contentBase64": dlv["contentBase64"],
                            "sha256": hashlib.sha256(raw_dlv).hexdigest(),
                        },
                        principal.email,
                    )
                    deliveries.append({
                        "source": "generated_file",
                        "fileId": stored["fileId"],
                        "fileName": stored["fileName"],
                        "kind": stored["kind"],
                    })
            spoken = replenishment_actions.confirmed_reply(item, code, res, principal)
            if spoken:
                return dingtalk_display.chat_lines(spoken), deliveries
            if res.get("reconciled"):
                status_note = "（查到了上次执行的实际结果，本次没有重做）"
            else:
                status_note = "（已执行过，幂等返回原回执）" if res.get("replayed") else ""
            attach_note = (
                f"\n已随消息附上生成文件：{', '.join(d['fileName'] for d in deliveries)}。"
                if deliveries
                else ""
            )
            missed = item.get("shortfall") or ""
            headline = (
                f"⚠️ 已确认【{item['title']}】（确认码 {code}）{status_note}，但没有全部成功：{missed}。"
                if missed else f"已确认并执行【{item['title']}】（确认码 {code}）{status_note}。"
            )
            state = "部分完成" if missed else dingtalk_display.status_name(item['status'])
            reply = (
                f"{headline}\n"
                f"动作类型：{dingtalk_display.kind_name(item['actionKind'])}\n"
                f"执行状态：{state}\n"
                f"确认人：{principal.email}。{attach_note}"
            )
            summary = action_outcomes.result_summary(item.get("receipt"))
            return dingtalk_display.chat_lines(f"{reply}\n{summary}" if summary else reply), deliveries
        except dingtalk_confirm.Refused:
            raise
        except AiError as err:
            if action_outcomes.is_unknown(err):
                return dingtalk_display.chat_lines(f"⚠️ 确认码 {code}：{err}"), []
            return dingtalk_display.chat_lines(f"⚠️ 确认码 {code} 执行未完成：{err}"), []

    code = m_cancel.group(1).upper()
    try:
        with mutation(principal) if claim_check else nullcontext():
            if claim_check:
                claim_check()
            res = action_drafts.reject_by_code(
                code,
                principal,
                reason=f"{principal.email} 在钉钉内回复取消",
                config_reader=config_reader,
                conversation_type=conv_type,
                conversation_id=conv_id,
            )
        item = res["item"]
        return f"📌 已取消待确认草稿【{item['title']}】（确认码 {code}），未执行任何外部或系统写入。", []
    except dingtalk_confirm.Refused:
        raise
    except AiError as err:
        return dingtalk_display.chat_lines(f"⚠️ 取消确认码 {code} 失败：{err}"), []


# Room left for the business summaries inside one message (plain_reply cuts at 3000).
_BUSINESS_FOOTER_LIMIT = 2600
_REPLY_LIMIT = 2900


def _business_drafts_footer(principal, session, since_dt, draft_ids=None) -> str:
    """Full server-written summaries of the drafts this conversation just asked for.

    Business drafts are tied to their conversation; the other cards are picked by
    ``draft_ids``, the drafts this answer created.
    """
    from . import action_cards, action_drafts, business_actions
    from .project_models import AiConfirmedActionDraft
    drafts = [
        row for row in AiConfirmedActionDraft.objects.filter(
            owner_email=principal.email.lower(), status="draft", source_channel="dingtalk",
            action_kind__in=business_actions.BUSINESS_KINDS | action_cards.CARD_KINDS, created_at__gte=since_dt,
        ).order_by("created_at")
        if (row.action_kind in action_cards.CARD_KINDS and (draft_ids is None or row.id in draft_ids))
        or business_actions.bound_to(row, session.external_conversation_id)
    ]
    prefix = "@志高助手 " if session.conversation_type == "2" else ""
    text_out, dropped = "", 0
    for row in drafts:
        one_word = len(drafts) == 1 and dingtalk_confirm.offers_one_word(row, session, principal.email)
        # Laid out before measuring: the limit is about what is actually sent.
        block = dingtalk_display.business_block(row, prefix, one_word)
        if len(text_out) + len(block) > _BUSINESS_FOOTER_LIMIT and row.action_kind in action_cards.CARD_KINDS:
            # Never a code under a shortened summary; the whole text is on the web card.
            text_out += "\n\n" + dingtalk_display.chat_lines(
                f"【{row.title}】内容太长，钉钉里放不下全文，这里不给确认码。"
                "请在 15 分钟内到网页 AI 助手的待确认动作里看完全文再确认。")
        elif len(text_out) + len(block) > _BUSINESS_FOOTER_LIMIT:
            # A draft whose summary was not shown must not stay confirmable.
            action_drafts.reject_draft(
                {"action": "reject", "id": row.id, "reason": "摘要放不进同一条钉钉消息，未展示"}, principal,
                conversation_type=session.conversation_type, conversation_id=session.external_conversation_id,
            )
            dropped += 1
        else:
            text_out += block
    if dropped:
        text_out += f"\n\n另有 {dropped} 张草稿放不下完整摘要，已作废，请分次下达。"
    return text_out


def _pending_drafts_footer(owner_email: str, since_dt, draft_ids=None, room: int | None = None) -> str:
    """The other drafts this DingTalk answer created; web drafts belong to the web page.

    Laid out as it is sent and appended after the model's text is formatted, so
    that shortening the text never loses a code. A draft that does not fit in
    ``room`` is named without one.
    """
    from .action_cards import CARD_KINDS
    from .business_actions import BUSINESS_KINDS
    from .project_models import AiConfirmedActionDraft
    pending = AiConfirmedActionDraft.objects.filter(
        owner_email=owner_email.lower(),
        status="draft",
        source_channel="dingtalk",
        created_at__gte=since_dt,
    ).exclude(action_kind__in=BUSINESS_KINDS | CARD_KINDS)
    if draft_ids is not None:
        pending = pending.filter(id__in=draft_ids)
    drafts = list(pending.order_by("created_at"))
    hidden, drafts = max(0, len(drafts) - 5), drafts[:5]
    if not drafts:
        return ""
    text_out = (f'\n\n---\n\n#### <font color="{dingtalk_format._COLOR_NAVY}">'
                '🔐 待确认动作（15 分钟内有效）</font>')
    # Room for the line about the drafts that are not listed.
    limit = None if room is None else room - 60
    for d in drafts:
        code = d.confirm_code
        title = " ".join(d.title.split())
        lines = []
        if d.action_kind in {"replenishment_dispatch_draft", "inventory_plan_action"}:
            # Orders: the system shows the whole summary itself (a stale-stock warning is its first line).
            lines.append(dingtalk_display.chat_lines(d.summary))
        lines.append(f"- {title}（确认码：{code}）")
        lines.append(f"**群内请回复「@志高助手 确认 {code}」（私聊直接回复「确认 {code}」）；取消请回复「@志高助手 取消 {code}」。**")
        # Paragraphs: DingTalk joins single newlines.
        block = "\n\n" + defuse("\n\n".join(lines))
        if limit is not None and len(text_out) + len(block) > limit:
            block = "\n\n" + defuse(f"- 【{title[:60]}】内容太长，钉钉里放不下，这里不给确认码。"
                                    "请在 15 分钟内到网页 AI 助手的待确认动作里处理。")
            if len(text_out) + len(block) > limit:
                hidden += 1
                continue
        text_out += block
    if hidden:
        text_out += f"\n\n另有 {hidden} 条待确认没有列出，请在 15 分钟内到网页 AI 助手的待确认动作里查看。"
    return text_out


_BODY_CUT = "\n\n（正文已缩短）"


def _shortened_body(body: str, room: int) -> str:
    """The model's text cut to ``room``, never inside a tag. What the system appends is not cut."""
    if len(body) <= room:
        return body
    head = body[:max(0, room - len(_BODY_CUT))]
    if head.rfind("<") > head.rfind(">"):
        head = head[:head.rfind("<")]
    if head.rfind("<font") > head.rfind("</font>"):
        head = head[:head.rfind("<font")]
    return head.rstrip() + _BODY_CUT


# A receipt or run in one of these states may have put its text in front of the person.
_MAY_HAVE_ARRIVED = ("ready", "sending", "sent", "unknown")


def _withhold_unshown_codes(owner_email: str, conversation_id: str, since_dt, draft_ids, shown: str,
                            *, receipt_id: str = "", run_id: str = "") -> None:
    """A draft made in this turn whose code the system did not put in what it sends was never given one.

    ``shown`` is what the system wrote; a code the model repeats does not count. A non-business
    draft does not say which chat asked for it: while another turn of this person is running, one
    the answer does not name may be that turn's, so it is left (the listing hides an unsent code).
    """
    from . import action_drafts, business_actions
    from .project_models import AiConfirmedActionDraft
    owner = owner_email.lower()
    rows = AiConfirmedActionDraft.objects.filter(
        owner_email=owner, status="draft", source_channel="dingtalk", created_at__gte=since_dt,
    ).exclude(confirm_code="")
    others_running = (
        m.AiDingTalkReceipt.objects.filter(session__owner_email__iexact=owner, status="running")
        .exclude(pk=receipt_id).exists()
        or m.AiDingTalkScheduleRun.objects.filter(schedule__owner_email__iexact=owner, status="running")
        .exclude(pk=run_id).exists())

    def of_this_turn(row) -> bool:
        if business_actions.bound_to(row, conversation_id) or row.id in (draft_ids or ()):
            return True
        # Never a business draft another chat asked for meanwhile.
        return row.action_kind not in business_actions.BUSINESS_KINDS and not others_running

    action_drafts.withhold_codes([
        row.id for row in rows
        if of_this_turn(row) and f"确认 {row.confirm_code}" not in shown
        and not dingtalk_confirm.code_was_sent(row, _MAY_HAVE_ARRIVED)])


def _deliver_queued_attachments(session, deliveries_json: str, principal, media_sender) -> None:
    if not media_sender:
        return
    try:
        items = json.loads(deliveries_json or "[]")
    except ValueError:
        return
    if not isinstance(items, list) or not items:
        return
    from . import action_drafts
    for item in items[:5]:
        if not isinstance(item, dict) or not item.get("fileId") or item.get("source") == "inline_chart":
            continue
        meta, raw = action_drafts.load_generated_file(str(item["fileId"]), principal)
        kind = "image" if meta.get("kind") == "image" else "file"
        media_sender(session, raw, meta["fileName"], kind)


def _extract_inline_chart(deliveries_json: str, principal) -> tuple[str, bytes | None]:
    try:
        items = json.loads(deliveries_json or "[]")
    except ValueError:
        return "志高助手经营汇报", None
    if not isinstance(items, list):
        return "志高助手经营汇报", None
    for item in items:
        if isinstance(item, dict) and item.get("source") == "inline_chart":
            title = str(item.get("title") or "志高助手经营汇报")
            fid = item.get("fileId")
            if fid:
                try:
                    from . import action_drafts
                    _, raw = action_drafts.load_generated_file(str(fid), principal)
                    return title, raw
                except AiError:
                    return title, None
            return title, None
    return "志高助手经营汇报", None


def _format_and_render_reply(raw_reply: str, principal, existing_deliveries: list[dict]) -> tuple[str, list[dict]]:
    formatted = dingtalk_format.format_executive_markdown(raw_reply)
    deliveries = list(existing_deliveries or [])
    chart_entry: dict = {"source": "inline_chart", "title": formatted["title"]}
    chart_rendered = False
    if formatted["hasChart"] and formatted["analysis"] is not None:
        try:
            png_bytes = dingtalk_format.render_executive_chart_png(formatted["title"], formatted["analysis"])
        except Exception:
            png_bytes = None
        if png_bytes:
            from . import action_drafts
            stored = action_drafts.save_generated_file(
                {
                    "fileName": "executive-chart.png",
                    "format": "png",
                    "mimeType": "image/png",
                    "contentBase64": base64.b64encode(png_bytes).decode("ascii"),
                    "sha256": hashlib.sha256(png_bytes).hexdigest(),
                },
                principal.email,
            )
            chart_entry["fileId"] = stored["fileId"]
            chart_rendered = True
    deliveries.insert(0, chart_entry)
    # When a Retina visual chart card is attached, deliver the concise executive summary
    # text right above the image so busy leaders grasp the core numbers in 5 seconds;
    # fall back to the full styled Markdown when no chart is rendered.
    chosen_markdown = formatted["conciseMarkdown"] if chart_rendered else formatted["markdown"]
    return chosen_markdown, deliveries


def _handle_bare_word(receipt, word, principal, config_reader, session):
    """「确认」/「取消」 with no code. None when nothing is or was lately waiting, so it stays an ordinary message."""
    if principal.role not in {"operator", "admin"} or principal.scope is not None:
        return None
    rows = dingtalk_confirm.listable(session, principal.email)
    if not rows:
        note = dingtalk_confirm.closed_note(word, session, principal.email)
        return (note, []) if note else None

    def check():
        current = dingtalk_confirm.listable(session, principal.email)
        reason = dingtalk_confirm.refusal(receipt, session, current)
        if not reason and current[0].id != rows[0].id:
            reason = "待确认的草稿刚刚变了"
        if reason:
            raise dingtalk_confirm.Refused(reason)

    try:
        check()
        return _handle_confirm_shortcut(f"{word} {rows[0].confirm_code}", principal, config_reader,
                                        session=session, claim_check=check)
    except dingtalk_confirm.Refused as error:
        prefix = "@志高助手 " if session.conversation_type == "2" else ""
        waiting = dingtalk_confirm.listable(session, principal.email)
        return dingtalk_confirm.refusal_reply(word, str(error), waiting, prefix), []


def _shortcut_reply(receipt, principal, config_reader, session):
    """The finished reply to 确认/取消, or None when the message is something else."""
    word = _bare_word(receipt.prompt, session.conversation_type)
    if word:
        result = _handle_bare_word(receipt, word, principal, config_reader, session)
    else:
        result = _handle_confirm_shortcut(receipt.prompt, principal, config_reader, session=session)
        if result is None:
            spoken = replenishment_actions.handle_reply(receipt, principal, session)
            if spoken is not None:  # 摘要已经排好版，不能再改写或截断
                return dingtalk_display.paragraphs(spoken), []
    if result is None:
        return None
    formatted, deliveries = _format_and_render_reply(result[0], principal, result[1])
    # After formatting, which puts its headline and quote lines together with single newlines.
    return dingtalk_display.paragraphs(formatted), deliveries


def _answer_turn(row, session, config_reader, principal, turn_started, images, documents) -> None:
    """Ask the model and save the finished reply on the receipt, ready to be sent."""
    check = lambda: guard(session, config_reader())
    chat_body = {
        "clientRequestId": "ding-" + row.id,
        "message": row.prompt,
        "conversationId": session.conversation_id,
        "workspaceModule": "ai",
        "title": "志高助手 · 钉钉问数",
    }
    if images:
        chat_body["images"] = images
    if documents:
        chat_body["documents"] = documents
    with transport.request_budget(DINGTALK_REQUEST_BUDGET_SECONDS):
        answer = chat.answer(
            chat_body,
            principal,
            "ding-" + row.id,
            dingtalk_session=session,
            dingtalk_unbounded_total=True,
            channel_guard=check,
            channel_time=row.created_at,
        )
    check()
    deliveries = answer.get("deliveries") or []
    formatted_reply, final_deliveries = _format_and_render_reply(answer["reply"], principal, deliveries)
    pending = business = ""
    if principal.role == "admin" and principal.scope is None:
        business = _business_drafts_footer(principal, session, turn_started, answer.get("draftIds"))
    if principal.role in {"admin", "operator"} and principal.scope is None:
        pending = _pending_drafts_footer(principal.email, turn_started, answer.get("draftIds"),
                                         room=_REPLY_LIMIT - len(business) - len(_BODY_CUT))
    # Appended after formatting so the drafts are never rewritten or cut.
    footers = pending + business
    if footers:
        formatted_reply = _shortened_body(formatted_reply, _REPLY_LIMIT - len(footers)) + footers
    _withhold_unshown_codes(principal.email, session.external_conversation_id, turn_started,
                            answer.get("draftIds"), footers, receipt_id=row.id)
    with mutation(principal):
        row.reply = formatted_reply
        row.prompt = ""  # Canonical user message is now in the AI conversation.
        row.deliveries_json = canonical(final_deliveries) if final_deliveries else "[]"
        row.status = "ready"
        row.save(update_fields=["reply", "prompt", "deliveries_json", "status"])


def _step_authorized(
    row,
    session,
    config,
    principal,
    config_reader,
    sender,
    media_sender,
    media_downloader,
    markdown_sender=None,
):
    if row.status == "running":
        shortcut = _shortcut_reply(row, principal, config_reader, session)
        if shortcut is not None:
            formatted_reply, final_deliveries = shortcut
            with mutation(principal):
                row.reply = formatted_reply
                row.prompt = ""
                row.deliveries_json = canonical(final_deliveries) if final_deliveries else "[]"
                row.status = "ready"
                row.save(update_fields=["reply", "prompt", "deliveries_json", "status"])
            return True

        if row.ack_status == "pending":
            with mutation(principal):
                row.ack_status = "sending"
                row.save(update_fields=["ack_status"])
            try:
                ack_msg = (
                    "收到，正在查询产品知识库；结果将在本群回复。"
                    if is_dingtalk_colleague_principal(principal) and session.conversation_type == "2"
                    else "收到，正在查询产品知识库；结果将在当前私聊回复。"
                    if is_dingtalk_colleague_principal(principal)
                    else "收到，正在查询系统数据；结果将在本群回复。"
                    if session.conversation_type == "2"
                    else "收到，正在查询系统数据；结果将在当前私聊回复。"
                )
                sender(session, ack_msg)
            except Exception:
                with mutation():
                    row.ack_status = "unknown"
                    row.save(update_fields=["ack_status"])
                raise AiError("钉钉发送通道不可用", "delivery_unknown", 503)
            with mutation(principal):
                row.ack_status = "sent"
                row.save(update_fields=["ack_status"])

        images, documents = _load_inbound_attachments(config, getattr(row, "attachments_json", "[]"), media_downloader)
        turn_started = timezone.now()
        try:
            _answer_turn(row, session, config_reader, principal, turn_started, images, documents)
        except Exception:
            # No reply of this turn will carry a code, so none was given.
            try:
                _withhold_unshown_codes(principal.email, session.external_conversation_id, turn_started,
                                        None, "", receipt_id=row.id)
            except Exception as error:
                logger.warning("dingtalk_code_withhold_failed error=%s", type(error).__name__)
            raise
        return True
    # Sending was durably reserved before the external effect. No retry on ambiguity.
    if markdown_sender is not None:
        card_title, chart_bytes = _extract_inline_chart(getattr(row, "deliveries_json", "[]"), principal)
        markdown_sender(session, card_title, row.reply, image_bytes=chart_bytes)
    else:
        sender(session, row.reply)
    _deliver_queued_attachments(session, getattr(row, "deliveries_json", "[]"), principal, media_sender)
    guard(session, config_reader())
    mark(row, "sent")
    return True


def _claim_receipt(mode: str = "any"):
    """Atomically claim one receipt under the AI mutation lock.

    Modes:
    - 'delivery': fast lane — prioritizes 'ready' replies, and also handles instant
      `确认/取消 XXXX` shortcuts so they never wait behind slow AI analysis.
    - 'work': AI analysis pool — claims one 'queued' receipt from a non-busy session
      so different users/groups execute in parallel while each session stays serial.
    - 'any': backward-compatible default ('ready' first, else 'queued').
    """
    if mode not in ("any", "delivery", "work"):
        raise ValueError(f"Unsupported step mode: {mode}")
    with mutation():
        qs = m.AiDingTalkReceipt.objects
        if connection.vendor == "postgresql":
            qs = qs.select_for_update(skip_locked=True)
        row = None
        if mode in ("any", "delivery"):
            row = qs.filter(status="ready").order_by("created_at").first()
            if row is not None:
                row.status = "sending"
                row.updated_at = timezone.now()
                row.save(update_fields=["status", "updated_at"])
                return row
        busy = m.AiDingTalkReceipt.objects.filter(status__in=["running", "ready", "sending"]).values("session_id")
        if mode == "delivery":
            candidates = qs.filter(status="queued").exclude(session_id__in=busy).order_by("created_at")[:12]
            row = next((item for item in candidates
                        if _is_confirm_shortcut(item.prompt) or _bare_word_with_pending(item)), None)
            if row is None:
                return None
            row.status = "running"
            row.updated_at = timezone.now()
            row.save(update_fields=["status", "updated_at"])
            return row
        if mode in ("any", "work"):
            row = qs.filter(status="queued").exclude(session_id__in=busy).order_by("created_at").first()
            if row is None:
                return None
            row.status = "running"
            row.updated_at = timezone.now()
            row.save(update_fields=["status", "updated_at"])
            return row
        return None


logger = logging.getLogger(__name__)
_STALE_SWEEP_SECONDS = 60
_next_stale_sweep = 0.0


def _close_stale_actions() -> None:
    """Confirmed actions whose process died are ended without waiting for a reply."""
    global _next_stale_sweep
    if time.monotonic() < _next_stale_sweep:
        return
    _next_stale_sweep = time.monotonic() + _STALE_SWEEP_SECONDS
    from . import action_outcomes
    try:
        action_outcomes.close_stale_confirmed()
    except Exception as error:
        logger.warning("stale_action_sweep_failed error=%s", type(error).__name__)


def step(config_reader, sender, *, media_sender=None, media_downloader=None, markdown_sender=None, mode="any"):
    """One durable work item. Sender receives a trusted session and plain text."""
    _close_stale_actions()
    row = _claim_receipt(mode=mode)
    if row is None:
        return False
    session = row.session
    try:
        config = config_reader()
        principal = guard(session, config)
        with dingtalk_colleague_scope():
            return _step_authorized(
                row,
                session,
                config,
                principal,
                config_reader,
                sender,
                media_sender,
                media_downloader,
                markdown_sender=markdown_sender,
            )
    except AiError as error:
        if row.status == "running" and error.status != 403 and error.code != "delivery_unknown":
            with mutation():
                row.status, row.error_code = "ready", error.code
                row.reply = "这次分析未完成，未能取得可确认的完整结果。没有自动重复调用模型；请缩小日期、店铺或货品范围后重新提问。"
                row.save(update_fields=["status", "error_code", "reply"])
        else:
            mark(row, "unknown" if row.status == "sending" or error.code == "delivery_unknown" else "denied", error.code)
    except Exception:
        if row.status == "running" and row.ack_status == "sent":
            with mutation():
                row.status, row.error_code = "ready", "analysis_result_unavailable"
                row.reply = "本次分析结果未能确认，没有自动重复分析。请稍后缩小问题范围重新提问。"
                row.save(update_fields=["status", "error_code", "reply"])
        else:
            mark(row, "unknown" if row.status == "sending" else "failed", "channel_unavailable")
    return True
