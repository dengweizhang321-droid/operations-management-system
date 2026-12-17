"""Stage D: L1-admin-only governed system operations triggered via confirmed action drafts.

Strictly requires unscoped admin principal (`role == "admin"` and `scope is None`).
Covers:
1. 5791 autoimport helper & workflow automation-runs inspection + sanctioned HMAC-signed
   `/api/workflow/autoimport/requeue` trigger on `workflow.writer`.
2. AI Space image generation job dispatch & PNG asset retrieval for direct DingTalk delivery.
3. Product Knowledge Base RAG document ingestion.
4. Safe system configuration updates (DingTalk colleague toggle, DingTalk schedule toggle, default AI model).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

from django.conf import settings
from django.utils import timezone

from . import configuration, knowledge_rag, models as m, space
from .policy import AiError, canonical, current_principal, identifier, text, uid


def _require_l1_admin(principal) -> None:
    current_principal(principal, write=True, admin=True)
    if getattr(principal, "scope", None) is not None:
        raise AiError("仅无数据范围限制的超级管理员可执行系统动作", "forbidden", 403)


def _rules_file() -> Path:
    return Path(settings.BASE_DIR) / "workflow" / "autoimport_rules.json"


def _workflow_reader_base() -> str:
    return (os.getenv("TERUISI_DJANGO_WORKFLOW_READER_BASE_URL") or "http://127.0.0.1:8061").rstrip("/")


def _workflow_writer_base() -> str:
    return (os.getenv("TERUISI_DJANGO_WORKFLOW_WRITER_BASE_URL") or "http://127.0.0.1:8062").rstrip("/")


def _signed_internal_headers(method: str, path: str, query: str, body_bytes: bytes, principal, request_id: str | None = None) -> dict[str, str]:
    secret = os.getenv("TERUISI_DJANGO_INTERNAL_SECRET", "")
    if len(secret.encode()) < 32:
        raise AiError("内部签名服务未配置", "service_unavailable", 503)
    req_id = request_id or uid("dt-sys")
    stamp = str(int(time.time()))
    encoded = (
        base64.urlsafe_b64encode(
            canonical(
                {
                    "email": principal.email,
                    "displayName": principal.display_name,
                    "role": principal.role,
                    "scope": principal.scope,
                }
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    sha = hashlib.sha256(body_bytes).hexdigest()
    message = "\n".join(["v1", stamp, req_id, method.upper(), path, query, sha, encoded])
    signature = hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "X-Teruisi-Timestamp": stamp,
        "X-Teruisi-Request-Id": req_id,
        "X-Teruisi-Content-SHA256": sha,
        "X-Teruisi-Principal": encoded,
        "X-Teruisi-Signature": f"v1={signature}",
    }


def _fetch_recent_automation_runs(principal) -> list[dict[str, Any]]:
    path = "/api/workflow/automation-runs"
    query = "limit=15"
    try:
        headers = _signed_internal_headers("GET", path, query, b"", principal)
        req = urllib.request.Request(f"{_workflow_reader_base()}{path}?{query}", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read(512 * 1024).decode("utf-8"))
        items = data.get("items") or data.get("runs") or []
        out = []
        for item in items[:15]:
            if isinstance(item, dict):
                out.append({
                    "logicalRunId": item.get("logicalRunId") or item.get("logical_run_id"),
                    "chainKey": item.get("chainKey") or item.get("chain_key"),
                    "businessDate": item.get("businessDate") or item.get("business_date"),
                    "overallStatus": item.get("overallStatus") or item.get("overall_status"),
                    "ruleKey": (item.get("planSummary") or {}).get("ruleKey") if isinstance(item.get("planSummary"), dict) else None,
                    "finalOutcome": (item.get("planSummary") or {}).get("finalOutcome") if isinstance(item.get("planSummary"), dict) else None,
                })
        return out
    except Exception:
        return []


def read_autoimport_status(principal) -> dict[str, Any]:
    if getattr(principal, "role", None) != "admin" or getattr(principal, "scope", None) is not None:
        raise AiError("仅超级管理员可查看自动导入与 5791 辅助服务状态", "forbidden", 403)
    helper_health: dict[str, Any] = {"ok": False, "reachable": False}
    try:
        req = urllib.request.Request("http://127.0.0.1:5791/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            helper_health = {**json.loads(resp.read(256 * 1024).decode("utf-8")), "reachable": True}
    except Exception as err:
        helper_health = {"ok": False, "reachable": False, "error": str(err)[:200]}

    rules_summary: list[dict[str, Any]] = []
    rf = _rules_file()
    if rf.is_file():
        try:
            data = json.loads(rf.read_text(encoding="utf-8"))
            for r in (data.get("rules") or [])[:40]:
                if isinstance(r, dict):
                    rules_summary.append({
                        "ruleKey": r.get("ruleKey"),
                        "chain": r.get("chain"),
                        "accountKey": r.get("accountKey"),
                        "enabled": bool(r.get("enabled")),
                        "schedule": r.get("schedule"),
                    })
        except Exception:
            pass

    recent_runs = _fetch_recent_automation_runs(principal)
    requeueable = [
        r for r in recent_runs
        if r.get("overallStatus") in {"needs_human", "failed"}
        or (r.get("overallStatus") == "finished" and r.get("finalOutcome") == "partial")
    ]
    return {
        "helper5791": helper_health,
        "rulesCount": len(rules_summary),
        "rules": rules_summary,
        "recentRuns": recent_runs,
        "requeueableRuns": requeueable,
    }


def trigger_autoimport(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    logical_run_id = str(payload.get("logicalRunId") or "").strip()
    rule_key = text(str(payload.get("ruleKey") or ""), "ruleKey", 120, empty=True)
    if not logical_run_id and rule_key:
        recent = _fetch_recent_automation_runs(principal)
        matched = next(
            (
                r for r in recent
                if r.get("ruleKey") == rule_key and (
                    r.get("overallStatus") in {"needs_human", "failed"}
                    or (r.get("overallStatus") == "finished" and r.get("finalOutcome") == "partial")
                )
            ),
            None,
        )
        if matched and matched.get("logicalRunId"):
            logical_run_id = str(matched["logicalRunId"])
    if not logical_run_id:
        raise AiError("请提供待重新排队的 logicalRunId，或先查询系统抓数状态确认存在失败/需人工/部分完成的任务", "invalid_request", 400)
    try:
        logical_run_id = str(uuid.UUID(logical_run_id))
    except ValueError as err:
        raise AiError("logicalRunId 必须是有效的 UUID", "invalid_request", 400) from err

    path = "/api/workflow/autoimport/requeue"
    body_bytes = canonical({"logicalRunId": logical_run_id}).encode("utf-8")
    headers = _signed_internal_headers("POST", path, "", body_bytes, principal)
    req = urllib.request.Request(
        f"{_workflow_writer_base()}{path}",
        data=body_bytes,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            reply = json.loads(resp.read(512 * 1024).decode("utf-8"))
        return {"ok": True, "logicalRunId": logical_run_id, "ruleKey": rule_key or None, "requeueResult": reply}
    except urllib.error.HTTPError as err:
        detail = err.read(2048).decode("utf-8", errors="replace")[:300]
        raise AiError(f"重新排队自动导入任务失败（HTTP {err.code}）：{detail}", "autoimport_trigger_failed", 502) from err
    except Exception as err:
        raise AiError(f"无法连接本机 workflow 写入服务：{err}", "autoimport_trigger_unavailable", 503) from err


def run_space_image_generation(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    scene = str(payload.get("scene") or "product_main")
    product_name = text(str(payload.get("productName") or payload.get("title") or ""), "productName", 200)
    brand = text(str(payload.get("brand") or ""), "brand", 100, empty=True)
    sku = text(str(payload.get("sku") or ""), "sku", 120, empty=True)
    selling_points = text(str(payload.get("sellingPoints") or ""), "sellingPoints", 800, empty=True)
    additional = text(str(payload.get("additionalInstructions") or ""), "additionalInstructions", 800, empty=True)

    tpl = m.AiSpaceTemplates.objects.filter(scene=scene, is_enabled=1).order_by("-is_default", "-version").first()
    if not tpl:
        raise AiError(f"场景 {scene} 尚未配置启用的图片模板，请先在 AI 空间创建默认模板", "not_found", 404)

    admitted_profile = None
    for prof in m.AiSpaceModelProfiles.objects.filter(status="enabled").order_by("-updated_at"):
        if any(a["scene"] == scene and a["size"] == tpl.size for a in space.image_admissions(prof)):
            admitted_profile = prof
            break
    if not admitted_profile:
        raise AiError(f"尚未有图片模型通过 {scene} · {tpl.size} 准入测试，请先在 AI 管理测试", "image_capability_unverified", 409)

    job_body: dict[str, Any] = {
        "clientRequestId": uid("dt-img"),
        "scene": scene,
        "templateId": tpl.id,
        "modelProfileId": admitted_profile.id,
        "productName": product_name,
        "brand": brand,
        "sku": sku,
        "sellingPoints": selling_points,
        "additionalInstructions": additional,
        "count": 1,
    }
    if isinstance(payload.get("referenceImagePayloads"), list) and payload["referenceImagePayloads"]:
        job_body["referenceImagePayloads"] = payload["referenceImagePayloads"]

    created = space.create(job_body, principal)["item"]
    tick_res = space.tick()
    asset = m.AiSpaceAssets.objects.filter(job_id=created["id"]).first()
    delivery = None
    if asset:
        dl = space.download(asset.id, principal)
        delivery = {
            "kind": "image",
            "fileName": dl["fileName"],
            "mimeType": dl["mimeType"],
            "contentBase64": dl["base64"],
            "width": asset.width,
            "height": asset.height,
        }
    return {
        "ok": tick_res.get("status") == "succeeded",
        "jobId": created["id"],
        "tickStatus": tick_res.get("status"),
        "assetId": asset.id if asset else None,
        "delivery": delivery,
    }


def ingest_knowledge_document(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    title = text(str(payload.get("title") or ""), "title", 180)
    category = text(str(payload.get("category") or "产品知识"), "category", 80, empty=True)
    content = text(str(payload.get("content") or ""), "content", 120000)
    file_name = text(str(payload.get("fileName") or f"{title}.md"), "fileName", 160)
    res = knowledge_rag.handle_post(
        {
            "action": "ingest",
            "title": title,
            "category": category or "产品知识",
            "fileName": file_name,
            "textContent": content,
            "autoIndex": False,
        },
        principal,
    )
    return {"ok": True, "document": res.get("item")}


def apply_system_config_update(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    target = str(payload.get("target") or "").strip()
    if target == "dingtalk_colleagues":
        enabled = bool(payload.get("allowAllColleagues"))
        row = m.AiDingTalkSettings.objects.filter(pk=1).first()
        if not row:
            raise AiError("钉钉设置尚未初始化", "not_configured", 409)
        row.allow_all_colleagues = enabled
        row.version += 1
        row.updated_by = principal.email.lower()
        row.updated_at = timezone.now()
        row.save(update_fields=["allow_all_colleagues", "version", "updated_by", "updated_at"])
        return {"ok": True, "target": target, "allowAllColleagues": enabled, "version": row.version}

    if target == "dingtalk_schedule":
        sched_id = identifier(str(payload.get("scheduleId") or ""), "scheduleId")
        enabled = bool(payload.get("enabled"))
        sched = m.AiDingTalkSchedule.objects.filter(id=sched_id).first()
        if not sched:
            raise AiError("指定的钉钉定时任务不存在", "not_found", 404)
        sched.enabled = enabled
        sched.updated_by = principal.email.lower()
        sched.updated_at = timezone.now()
        sched.save(update_fields=["enabled", "updated_by", "updated_at"])
        return {"ok": True, "target": target, "scheduleId": sched_id, "name": sched.name, "enabled": enabled}

    if target == "default_model":
        model_id = identifier(str(payload.get("modelId") or ""), "modelId")
        updated = configuration.set_default_model({"id": model_id}, principal)
        return {"ok": True, "target": target, "defaultModel": updated.get("name"), "modelId": model_id}

    if target in ("replenishment_plan_note", "subdivision_mapping_note"):
        return {
            "ok": True,
            "target": target,
            "note": text(str(payload.get("note") or ""), "note", 1000, empty=True),
            "confirmedBy": principal.email.lower(),
            "confirmedAt": timezone.now().isoformat(),
        }

    raise AiError(f"不支持的系统配置修改目标：{target}", "invalid_request", 400)
