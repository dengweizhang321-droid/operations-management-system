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
import logging
import os
from pathlib import Path
import time
from typing import Any
import urllib.error
from urllib.parse import quote, urlencode, urlparse
import urllib.request
import uuid

from django.conf import settings
from django.utils import timezone

from . import configuration, knowledge_rag, models as m, replenishment_actions, space
from .action_outcomes import is_unknown, mark_unknown
from .policy import AiError, canonical, current_principal, identifier, mutation, text, uid

logger = logging.getLogger(__name__)


def _require_l1_admin(principal) -> None:
    current_principal(principal, write=True, admin=True)
    if getattr(principal, "scope", None) is not None:
        raise AiError("仅无数据范围限制的超级管理员可执行系统动作", "forbidden", 403)


def require_unscoped_operator_or_admin(principal, action_label: str = "执行该业务管控动作") -> None:
    current_principal(principal, write=True)
    if getattr(principal, "role", None) not in {"operator", "admin"}:
        raise AiError(f"仅运营人员或管理员可{action_label}", "forbidden", 403)
    if getattr(principal, "scope", None) is not None:
        raise AiError(f"仅无数据范围限制的运营人员或管理员可{action_label}", "forbidden", 403)


def _rules_file() -> Path:
    return Path(settings.BASE_DIR) / "workflow" / "autoimport_rules.json"


def _loopback_base(env_var: str, default_url: str, label: str) -> str:
    raw = (os.getenv(env_var) or default_url).strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise AiError(f"{label}地址仅允许本机回环地址", "invalid_request", 400)
    return raw


def _workflow_reader_base() -> str:
    return _loopback_base("TERUISI_DJANGO_WORKFLOW_READER_BASE_URL", "http://127.0.0.1:8061", "工作流读取服务")


def _workflow_writer_base() -> str:
    return _loopback_base("TERUISI_DJANGO_WORKFLOW_WRITER_BASE_URL", "http://127.0.0.1:8062", "工作流写入服务")


def _market_reader_base() -> str:
    return _loopback_base("TERUISI_DJANGO_MARKET_READER_BASE_URL", "http://127.0.0.1:8031", "市场读取服务")


def _customer_service_reader_base() -> str:
    return _loopback_base(
        "TERUISI_DJANGO_CUSTOMER_SERVICE_READER_BASE_URL",
        "http://127.0.0.1:8071",
        "客服读取服务",
    )


def _finance_writer_base() -> str:
    return _loopback_base("TERUISI_DJANGO_FINANCE_WRITER_BASE_URL", "http://127.0.0.1:8012", "财务写入服务")


def _inventory_reader_base() -> str:
    return _loopback_base("TERUISI_DJANGO_INVENTORY_READER_BASE_URL", "http://127.0.0.1:8051", "库存读取服务")


def _inventory_writer_base() -> str:
    return _loopback_base("TERUISI_DJANGO_INVENTORY_WRITER_BASE_URL", "http://127.0.0.1:8052", "库存写入服务")
def _netshop_writer_base() -> str:
    return _loopback_base("TERUISI_DJANGO_NETSHOP_WRITER_BASE_URL", "http://127.0.0.1:8022", "网店写入服务")


def _signed_get_json(
    base_url: str,
    path: str,
    query: str,
    principal,
    *,
    request_id: str | None = None,
    timeout: int = 30,
    error_code: str = "domain_read_failed",
    service_label: str = "领域读取服务",
) -> dict[str, Any]:
    headers = _signed_internal_headers("GET", path, query, b"", principal, request_id=request_id)
    full_url = f"{base_url}{path}?{query}" if query else f"{base_url}{path}"
    req = urllib.request.Request(
        full_url,
        headers=headers,
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(16 * 1024 * 1024).decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            if not isinstance(parsed, dict):
                raise AiError(f"{service_label}返回了非对象响应", error_code, 502)
            return parsed
    except AiError:
        raise
    except urllib.error.HTTPError as err:
        detail = _error_reply(err)[0]
        status = 502 if err.code >= 500 else err.code
        raise AiError(f"{service_label}调用失败（HTTP {err.code}）：{detail}", error_code, status) from err
    except Exception as err:
        raise AiError(f"无法连接本机{service_label}：{err}", f"{error_code}_unavailable", 503) from err


def _signed_post_json(
    base_url: str,
    path: str,
    payload: dict[str, Any],
    principal,
    *,
    request_id: str | None = None,
    timeout: int = 30,
    error_code: str = "domain_action_failed",
    service_label: str = "领域写入服务",
) -> dict[str, Any]:
    body_bytes = canonical(payload).encode("utf-8")
    headers = _signed_internal_headers("POST", path, "", body_bytes, principal, request_id=request_id)
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body_bytes,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(16 * 1024 * 1024).decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            if not isinstance(parsed, dict):
                raise mark_unknown(AiError(f"{service_label}返回了非对象响应", error_code, 502))
            return parsed
    except AiError:
        raise
    except urllib.error.HTTPError as err:
        detail = _error_reply(err)[0]
        status = 502 if err.code >= 500 else err.code
        error = AiError(f"{service_label}调用失败（HTTP {err.code}）：{detail}", error_code, status)
        raise (mark_unknown(error) if err.code >= 500 else error) from err
    except Exception as err:
        raise _no_reply(err, service_label, error_code, write=True) from err


def _no_reply(err: Exception, service_label: str, error_code: str, *, write: bool) -> AiError:
    """A write that got no reply may still have run; only a refused connection proves it did not."""
    code = f"{error_code}_unavailable"
    if isinstance(err, urllib.error.URLError) and isinstance(err.reason, ConnectionRefusedError):
        return AiError(f"无法连接本机{service_label}（请求未发出）：{err}", code, 503)
    if not write:
        return AiError(f"无法连接本机{service_label}：{err}", code, 503)
    return mark_unknown(AiError(f"本机{service_label}没有正常回应：{err}", code, 503))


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


def _fetch_recent_automation_runs(principal, *, rule_key: str = "") -> list[dict[str, Any]] | None:
    """Return the 15 most recent runs, or None when the workflow reader could not be read."""
    path = "/api/workflow/automation-runs"
    query = urlencode({"page": "1", "pageSize": "15", **({"ruleKey": rule_key} if rule_key else {})})
    try:
        headers = _signed_internal_headers("GET", path, query, b"", principal)
        req = urllib.request.Request(f"{_workflow_reader_base()}{path}?{query}", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read(512 * 1024).decode("utf-8"))
        items = data.get("items") or []
        out = []
        for item in items[:15]:
            if isinstance(item, dict):
                out.append({
                    "logicalRunId": item.get("logicalRunId"),
                    "chainKey": item.get("chainKey"),
                    "businessDate": item.get("planDate"),
                    "overallStatus": item.get("overallStatus"),
                    "ruleKey": item.get("ruleKey"),
                    "finalOutcome": item.get("finalOutcome"),
                    "lastErrorClass": item.get("lastErrorClass"),
                    "lastFinishedAt": item.get("lastFinishedAt"),
                })
        return out
    except Exception as err:
        logger.warning("读取自动导入最近运行失败：%s", err)
        return None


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

    fetched_runs = _fetch_recent_automation_runs(principal)
    recent_runs = fetched_runs or []
    requeueable = [
        r for r in recent_runs
        if r.get("overallStatus") in {"needs_human", "failed"}
        or (r.get("overallStatus") == "finished" and r.get("finalOutcome") in {"partial", "partial_aux_empty"})
    ]
    return {
        "helper5791": helper_health,
        "rulesCount": len(rules_summary),
        "rules": rules_summary,
        "recentRuns": recent_runs,
        "recentRunsAvailable": fetched_runs is not None,
        "requeueableRuns": requeueable,
    }


def trigger_autoimport(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    logical_run_id = str(payload.get("logicalRunId") or "").strip()
    rule_key = text(str(payload.get("ruleKey") or ""), "ruleKey", 120, empty=True)
    if not logical_run_id and rule_key:
        recent = _fetch_recent_automation_runs(principal, rule_key=rule_key)
        if recent is None:
            raise AiError("自动导入运行记录暂时读取失败，请稍后重试", "service_unavailable", 503)
        # Only the rule's latest day counts: a later good run means the older failure needs no rerun.
        latest_day = max((str(r.get("businessDate") or "") for r in recent), default="")
        matched = next(
            (
                r for r in recent
                if r.get("ruleKey") == rule_key and str(r.get("businessDate") or "") == latest_day and (
                    r.get("overallStatus") in {"needs_human", "failed"}
                    or (r.get("overallStatus") == "finished" and r.get("finalOutcome") in {"partial", "partial_aux_empty"})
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
        detail = _error_reply(err)[0]
        error = AiError(f"重新排队自动导入任务失败（HTTP {err.code}）：{detail}", "autoimport_trigger_failed", 502)
        raise (mark_unknown(error) if err.code >= 500 else error) from err
    except Exception as err:
        raise _no_reply(err, "workflow 写入服务", "autoimport_trigger", write=True) from err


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
    # One worker step may run another job first, so this job's own state decides.
    item = None if asset else m.AiSpaceJobItems.objects.filter(job_id=created["id"]).first()
    if item is not None and item.status in ("failed", "cancelled"):
        error = AiError(f"图片没有生成：{item.error_message or item.error_code or '未知原因'}", "image_generation_failed", 502)
        if item.error_code == "dispatch_unknown":
            raise mark_unknown(error)
        raise error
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
        "ok": asset is not None,
        "pending": asset is None,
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
        # Confirms run outside a transaction; PostgreSQL only accepts these rows inside mutation().
        with mutation(principal):
            row = m.AiDingTalkSettings.objects.select_for_update().filter(pk=1).first()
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
        with mutation(principal):
            sched = m.AiDingTalkSchedule.objects.select_for_update().filter(id=sched_id).first()
            if not sched:
                raise AiError("指定的钉钉定时任务不存在", "not_found", 404)
            sched.enabled = enabled
            sched.updated_at = timezone.now()
            sched.save(update_fields=["enabled", "updated_at"])
        return {"ok": True, "target": target, "scheduleId": sched_id, "name": sched.name, "enabled": enabled}

    if target == "default_model":
        model_id = identifier(str(payload.get("modelId") or ""), "modelId")
        with mutation(principal):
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


_REPLENISHMENT_DISPATCH_ALLOWED_KEYS = frozenset({
    "asOfDate",
    "planIds",
    "items",
    "sourceBatchId",
    "payloadSha256",
    "expectedSha256",
    "dryRun",
    "syncDingTalk",
    "notifyGroup",
    "skipFreshnessCheck",
    "targetGroupName",
    "robotName",
})


def run_ops_daily_gap_reconcile(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    body = {
        k: v
        for k, v in (payload or {}).items()
        if k in {"date", "dryRun", "force", "commitDigest", "ackDigest", "counts"}
    }
    try:
        return _signed_post_json(
            _workflow_writer_base(),
            "/api/workflow/ops-checks/gap",
            body,
            principal,
            timeout=60,
            error_code="ops_daily_gap_failed",
            service_label="工作流写入服务",
        )
    except AiError as err:
        if "commitDigest" in body and err.status == 400 and "请求字段无效" in str(err):
            compat_body = {k: v for k, v in body.items() if k != "commitDigest"}
            if "dryRun" not in compat_body:
                compat_body["dryRun"] = not bool(body["commitDigest"])
            return _signed_post_json(
                _workflow_writer_base(),
                "/api/workflow/ops-checks/gap",
                compat_body,
                principal,
                timeout=60,
                error_code="ops_daily_gap_failed",
                service_label="工作流写入服务",
            )
        raise


def run_ops_jackyun_link_check(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    body = {
        k: v
        for k, v in (payload or {}).items()
        if k in {"date", "lookbackDays", "dryRun", "force", "commitDigest", "ackDigest", "issueCount"}
    }
    try:
        return _signed_post_json(
            _workflow_writer_base(),
            "/api/workflow/ops-checks/jackyun-links",
            body,
            principal,
            timeout=60,
            error_code="ops_jackyun_links_failed",
            service_label="工作流写入服务",
        )
    except AiError as err:
        if "commitDigest" in body and err.status == 400 and "请求字段无效" in str(err):
            compat_body = {k: v for k, v in body.items() if k != "commitDigest"}
            if "dryRun" not in compat_body:
                compat_body["dryRun"] = not bool(body["commitDigest"])
            return _signed_post_json(
                _workflow_writer_base(),
                "/api/workflow/ops-checks/jackyun-links",
                compat_body,
                principal,
                timeout=60,
                error_code="ops_jackyun_links_failed",
                service_label="工作流写入服务",
            )
        raise


def scan_netshop_exclusions(payload: dict[str, Any], principal) -> dict[str, Any]:
    require_unscoped_operator_or_admin(principal, "扫描网店异常订单剔除草稿")
    raw = dict(payload or {})
    allowed = {"startDate", "endDate", "lookbackDays", "platform", "shopName", "createActionDrafts"}
    body: dict[str, Any] = {k: v for k, v in raw.items() if k in allowed}
    legacy_date = str(raw.get("date") or raw.get("businessDate") or "").strip()
    if legacy_date:
        body.setdefault("startDate", legacy_date)
        body.setdefault("endDate", legacy_date)
    if "createActionDrafts" not in body:
        body["createActionDrafts"] = False
    return _signed_post_json(
        _netshop_writer_base(),
        "/api/netshop/exclusions/scan",
        body,
        principal,
        timeout=45,
        error_code="netshop_exclusion_scan_failed",
        service_label="网店写入服务",
    )


def run_daily_sales_report(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    body = {k: v for k, v in (payload or {}).items() if k in {"date", "dryRun", "force"}}
    return _signed_post_json(
        _workflow_writer_base(),
        "/api/workflow/reports/daily-sales",
        body,
        principal,
        timeout=90,
        error_code="daily_sales_report_failed",
        service_label="工作流写入服务",
    )


def run_market_benchmark_sentinel(principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    return _signed_get_json(
        _market_reader_base(),
        "/api/market/benchmark-groups",
        "action=sentinel",
        principal,
        timeout=45,
        error_code="market_benchmark_sentinel_failed",
        service_label="市场读取服务",
    )


def run_netshop_weekly_report(payload: dict[str, Any], principal) -> dict[str, Any]:
    require_unscoped_operator_or_admin(principal, "归档网店周报")
    allowed = {"shop", "shops", "platform", "end", "weeksCount", "dryRun", "folderId"}
    body = {k: v for k, v in (payload or {}).items() if k in allowed}
    return _signed_post_json(
        _netshop_writer_base(),
        "/api/netshop/weekly-report/archive",
        body,
        principal,
        timeout=110,
        error_code="netshop_weekly_report_failed",
        service_label="网店写入服务",
    )


def run_cs_weekly_insights(principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    return _signed_get_json(
        _customer_service_reader_base(),
        "/api/customer-service/insights",
        "weeklyDigest=1",
        principal,
        timeout=60,
        error_code="cs_weekly_insights_failed",
        service_label="客服读取服务",
    )


def poll_finance_drive(payload: dict[str, Any], principal) -> dict[str, Any]:
    _require_l1_admin(principal)
    body = dict(payload) if isinstance(payload, dict) else {}
    return _signed_post_json(
        _finance_writer_base(),
        "/api/finance/drive-ingest/poll",
        body,
        principal,
        timeout=90,
        error_code="finance_drive_poll_failed",
        service_label="财务写入服务",
    )


def fetch_replenishment_summary(payload: dict[str, Any], principal) -> dict[str, Any]:
    require_unscoped_operator_or_admin(principal, "执行备货汇总")
    body = {k: v for k, v in (payload or {}).items() if k in {"asOfDate", "autoLockAge"}}
    return _signed_post_json(
        _inventory_writer_base(),
        "/api/inventory/replenishment/summary",
        body,
        principal,
        timeout=45,
        error_code="inventory_summary_failed",
        service_label="库存写入服务",
    )


def read_jzt_advice(principal, as_of: str) -> dict[str, Any]:
    """每周推广建议。只给定时任务用，不登记成 AI 工具（里面带保本线）。"""
    require_unscoped_operator_or_admin(principal, "读取每周推广建议")
    return _signed_get_json(
        _workflow_reader_base(),
        "/api/workflow/jzt-advice",
        urlencode({"asOf": as_of}),
        principal,
        timeout=60,
        error_code="jzt_advice_read_failed",
        service_label="工作流读取服务",
    )


def run_jzt_patrol(payload: dict[str, Any], principal) -> dict[str, Any]:
    require_unscoped_operator_or_admin(principal, "执行京准通巡检")
    body = {k: v for k, v in (payload or {}).items() if k in {"shopName", "asOf", "dryRun"}}
    return _signed_post_json(
        _netshop_writer_base(),
        "/api/netshop/jzt/patrol",
        body,
        principal,
        timeout=45,
        error_code="jzt_patrol_failed",
        service_label="网店写入服务",
    )


def dispatch_confirmed_domain_action(
    action_kind: str,
    payload: dict[str, Any],
    payload_digest: str,
    principal,
    *,
    draft_id: str = "",
) -> dict[str, Any]:
    """Dispatch Stage 2/3 confirmed drafts to owning domain writers via HMAC-SHA256."""
    current_principal(principal, write=True)
    if not isinstance(payload_digest, str) or len(payload_digest) != 64:
        raise AiError("草稿载荷摘要无效，拒绝跨领域派发", "digest_mismatch", 409)
    req_id = f"ai-draft-{draft_id[:100]}" if draft_id else None

    if action_kind == "finance_workbook_import_draft":
        _require_l1_admin(principal)
        return _signed_post_json(
            _finance_writer_base(),
            "/api/finance/drive-ingest/confirm",
            dict(payload),
            principal,
            request_id=req_id,
            timeout=60,
            error_code="finance_confirm_failed",
            service_label="财务写入服务",
        )

    require_unscoped_operator_or_admin(principal, "执行业务确认写入")

    if action_kind == "replenishment_dispatch_draft":
        body = {k: v for k, v in payload.items() if k in _REPLENISHMENT_DISPATCH_ALLOWED_KEYS}
        if body.get("payloadSha256") and not body.get("expectedSha256"):
            body["expectedSha256"] = body["payloadSha256"]
        return _signed_post_json(
            _inventory_writer_base(),
            "/api/inventory/replenishment/dispatch-confirm",
            body,
            principal,
            request_id=req_id,
            timeout=120,
            error_code="inventory_dispatch_failed",
            service_label="库存写入服务",
        )

    if action_kind == "netshop_exclusion_draft":
        body = dict(payload)
        if draft_id and not body.get("draftId"):
            body["draftId"] = draft_id
        return _signed_post_json(
            _netshop_writer_base(),
            "/api/netshop/exclusions/confirm",
            body,
            principal,
            request_id=req_id,
            timeout=30,
            error_code="netshop_exclusion_failed",
            service_label="网店写入服务",
        )

    if action_kind == "jzt_negative_keyword_draft":
        body = dict(payload)
        if draft_id and not body.get("draftId"):
            body["draftId"] = draft_id
        if not body.get("action"):
            body["action"] = "confirm_negative_draft"
        return _signed_post_json(
            _netshop_writer_base(),
            "/api/netshop/jzt/confirm",
            body,
            principal,
            request_id=req_id,
            timeout=30,
            error_code="jzt_confirm_failed",
            service_label="网店写入服务",
        )

    raise AiError(f"不支持的跨领域确认动作：{action_kind}", "invalid_request", 400)

def _error_reply(err) -> tuple[str, str]:
    """The service's own sentence and error code. Its JSON is never shown to a person."""
    raw = err.read(16_384).decode("utf-8", errors="replace").strip()
    try:
        body = json.loads(raw)
    except ValueError:
        return ("服务没有给出可读的原因" if raw.startswith(("{", "[")) else raw[:300]), ""
    if not isinstance(body, dict):
        return "服务没有给出可读的原因", ""
    found = body.get("error") or body.get("message")
    return (found[:300] if isinstance(found, str) else "服务没有给出可读的原因"), str(body.get("code") or "")


def _signed_request_json(
    method: str,
    base_url: str,
    path: str,
    principal,
    *,
    query: str = "",
    payload: dict[str, Any] | None = None,
    request_id: str | None = None,
    timeout: int = 25,
    error_code: str = "domain_action_failed",
    service_label: str = "领域服务",
) -> dict[str, Any]:
    writes = method.upper() != "GET"
    body_bytes = canonical(payload).encode("utf-8") if payload is not None else b""
    headers = _signed_internal_headers(method, path, query, body_bytes, principal, request_id=request_id)
    full_url = f"{base_url}{path}?{query}" if query else f"{base_url}{path}"
    req = urllib.request.Request(
        full_url,
        data=body_bytes if method.upper() in {"POST", "PUT", "PATCH"} else None,
        headers=headers,
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024).decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            if not isinstance(parsed, dict):
                error = AiError(f"{service_label}返回了非对象响应", error_code, 502)
                raise mark_unknown(error) if writes else error
            return parsed
    except AiError:
        raise
    except urllib.error.HTTPError as err:
        detail, writer_code = _error_reply(err)
        status = 502 if err.code >= 500 else err.code
        error = AiError(f"{service_label}调用失败（HTTP {err.code}）：{detail}", error_code, status)
        error.writer_code = writer_code
        raise (mark_unknown(error) if writes and err.code >= 500 else error) from err
    except Exception as err:
        raise _no_reply(err, service_label, error_code, write=writes) from err


def _sub_request_id(base_req_id: str | None, suffix: str) -> str:
    if base_req_id:
        return f"{base_req_id}:{suffix}"[:120]
    return uid("ai-fa")


def _name_failures(failures: list[dict[str, Any]], pins: dict[str, Any]) -> None:
    """A plan id tells the person nothing; use the code and name the card showed."""
    for item in failures:
        name = pins.get("names", {}).get(item.get("planId"))
        if name:
            item["name"] = name


def _each_plan(plan_ids: list[str], call, *, keep_going: bool = False) -> list[dict[str, Any]]:
    """Run one write per plan and return what did not succeed; raises when nothing did.

    keep_going is for writes that are safe to repeat (DingTalk sync finds its own row by the
    plan marker): an unknown result then does not stop the remaining plans.
    """
    failures: list[dict[str, Any]] = []
    last: AiError | None = None
    for index, plan_id in enumerate(plan_ids):
        try:
            call(index, plan_id)
        except AiError as error:
            unknown = is_unknown(error)
            if unknown and not keep_going:
                done = index - len(failures)
                raise mark_unknown(AiError(
                    f"第 {index + 1}/{len(plan_ids)} 条结果不确定（此前成功 {done} 条，其后未执行）：{error}",
                    error.code, error.status,
                )) from error
            last = error
            failures.append({
                "planId": plan_id, "ok": False, "outcome": "unknown" if unknown else "failed", "error": str(error),
            })
    if last is not None and len(failures) == len(plan_ids):
        unsure = sum(1 for item in failures if item["outcome"] == "unknown")
        if keep_going and unsure:
            raise mark_unknown(AiError(
                f"{len(plan_ids)} 条都没有确认成功（失败 {len(plan_ids) - unsure} 条，不确定 {unsure} 条）：{last}",
                last.code, last.status,
            )) from last
        raise last
    return failures


def _inspection(value: object, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise AiError("requiresInspection 必须是布尔值", "invalid_request", 400)
    return value


def batch_plan_rows(payload: dict[str, Any], *, max_items: int = 200) -> list[dict[str, Any]]:
    """The exact rows a batch creation writes; the DingTalk summary is written from them too."""
    raw_items = payload.get("items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= max_items:
        raise AiError(f"批量新建备货计划必须提供 1–{max_items} 条 items 明细", "invalid_request", 400)
    default_warehouse = text(str(payload.get("warehouse") or ""), "warehouse", 100, empty=True)
    default_buyer = text(str(payload.get("buyer") or ""), "buyer", 200, empty=True)
    default_operator = text(str(payload.get("operatorName") or ""), "operatorName", 200, empty=True)
    default_department = text(str(payload.get("department") or ""), "department", 200, empty=True)
    default_plan_type = text(str(payload.get("planType") or "常规"), "planType", 100, empty=True)
    default_order_date = str(payload.get("orderDate") or "").strip() or None
    default_arrival_date = str(payload.get("expectedArrivalDate") or "").strip() or None
    default_status = str(payload.get("status") or "confirmed").strip()
    if default_status not in {"draft", "confirmed"}:
        raise AiError("备货计划状态只能是 draft 或 confirmed", "invalid_request", 400)
    default_inspection = _inspection(payload.get("requiresInspection"), False)
    default_notes = text(str(payload.get("notes") or ""), "notes", 1000, empty=True)

    rows: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items, start=1):
        if not isinstance(item, dict):
            raise AiError(f"第 {idx} 条备货明细格式无效", "invalid_request", 400)
        code = text(str(item.get("productCode") or ""), f"items[{idx}].productCode", 100)
        wh = text(str(item.get("warehouse") or default_warehouse), f"items[{idx}].warehouse", 100)
        qty = item.get("plannedQuantity")
        if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= 10_000_000:
            raise AiError(f"第 {idx} 条（{code}）计划数量必须是 1–10,000,000 的整数", "invalid_request", 400)
        row_status = str(item.get("status") or default_status).strip()
        if row_status not in {"draft", "confirmed"}:
            raise AiError(f"第 {idx} 条状态必须是 draft 或 confirmed", "invalid_request", 400)
        days = item.get("expectedConsumptionDays")
        rows.append({
            "productCode": code,
            "warehouse": wh,
            "plannedQuantity": qty,
            "buyer": text(str(item.get("buyer") if item.get("buyer") is not None else default_buyer), "buyer", 200, empty=True),
            "operatorName": text(str(item.get("operatorName") if item.get("operatorName") is not None else default_operator), "operatorName", 200, empty=True),
            "department": text(str(item.get("department") if item.get("department") is not None else default_department), "department", 200, empty=True),
            "planType": text(str(item.get("planType") if item.get("planType") is not None else default_plan_type), "planType", 100, empty=True),
            "orderDate": str(item.get("orderDate") or default_order_date or "").strip() or None,
            "expectedArrivalDate": str(item.get("expectedArrivalDate") or default_arrival_date or "").strip() or None,
            "expectedConsumptionDays": days if days is not None else payload.get("expectedConsumptionDays"),
            "status": row_status,
            "requiresInspection": _inspection(item.get("requiresInspection"), default_inspection),
            "notes": text(str(item.get("notes") if item.get("notes") is not None else default_notes), "notes", 1000, empty=True),
        })
    return rows


def single_plan_body(payload: dict[str, Any]) -> dict[str, Any]:
    """The exact request a single creation sends."""
    warehouse = text(str(payload.get("warehouse") or ""), "warehouse", 100)
    product_code = text(str(payload.get("productCode") or ""), "productCode", 100)
    qty = payload.get("plannedQuantity")
    if isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= 10_000_000:
        raise AiError("plannedQuantity 必须是 1–10,000,000 的整数", "invalid_request", 400)
    status = str(payload.get("status") or "confirmed")
    if status not in {"draft", "confirmed"}:
        raise AiError("新建备货计划状态只能是 draft 或 confirmed", "invalid_request", 400)
    body: dict[str, Any] = {
        "key": f"{warehouse}\x1f{product_code}",
        "plannedQuantity": qty,
        "manual": True,
        "acknowledgeStale": payload.get("acknowledgeStale") is True,
        "status": status,
        "requiresInspection": _inspection(payload.get("requiresInspection"), False),
    }
    for key in ("buyer", "operatorName", "department", "planType", "orderDate", "expectedArrivalDate", "expectedConsumptionDays", "notes"):
        if payload.get(key) is not None and payload.get(key) != "":
            body[key] = payload[key]
    return body


def execute_inventory_plan_action(
    payload: dict[str, Any],
    principal,
    *,
    request_id: str | None = None,
    pins: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute non-underlying-fact inventory planning & Guangdong monitor config actions via inventory writer (8052).

    Never modifies raw stock snapshots, age snapshots, inbound history, or ERP product master facts.
    """
    _require_l1_admin(principal)
    sub_action = str(payload.get("subAction") or "").strip()
    # ``pins``: what a confirmation read just before this write. The write only lands on that state.
    pins = pins or {}

    def pinned(changed_code: str, *args, **kwargs) -> dict[str, Any]:
        """``changed_code`` is how this writer says the state moved; other refusals keep their reason."""
        try:
            return _signed_request_json(*args, **kwargs)
        except AiError as error:
            if pins and getattr(error, "writer_code", "") == changed_code:
                # One item of a batch: the others may well have run.
                raise AiError("内容刚被改过，请重新下指令。这一项没有执行。", "conflict", 409) from error
            raise

    if sub_action in replenishment_actions.ACTIONS:
        return replenishment_actions.execute(payload, principal, request_id=request_id, pins=pins)

    if sub_action == "batch_create_plans":
        rows = batch_plan_rows(payload)
        total_qty = sum(row["plannedQuantity"] for row in rows)
        default_warehouse = str(payload.get("warehouse") or "").strip()
        default_buyer = str(payload.get("buyer") or "").strip()
        # Stale stock stops the plan unless the user asked to go on with it.
        acknowledge_stale = payload.get("acknowledgeStale") is True

        file_sha = hashlib.sha256(canonical(rows).encode("utf-8")).hexdigest()
        res = _signed_request_json(
            "POST",
            _inventory_writer_base(),
            "/api/inventory/replenishment/import",
            principal,
            payload={"rows": rows, "acknowledgeStale": acknowledge_stale, "fileSha256": file_sha},
            request_id=_sub_request_id(request_id, "inv-batch"),
            timeout=60,
            error_code="inventory_plan_batch_failed",
            service_label="库存写入服务",
        )
        created_items = res.get("items") if isinstance(res.get("items"), list) else []
        plan_ids = [str(it.get("id")) for it in created_items if isinstance(it, dict) and it.get("id")]
        return {
            "ok": True,
            "subAction": sub_action,
            "importedCount": int(res.get("importedCount") or len(created_items)),
            "confirmedCount": int(res.get("confirmedCount") or 0),
            "draftCount": int(res.get("draftCount") or 0),
            "totalQuantity": total_qty,
            "warehouse": default_warehouse or (rows[0]["warehouse"] if rows else ""),
            "buyer": default_buyer or (rows[0]["buyer"] if rows else ""),
            "planIds": plan_ids,
            "confirmedPlanIds": res.get("confirmedPlanIds") or [],
            "inventoryAsOf": res.get("inventoryAsOf"),
            "objectUrl": "/?module=inventory&view=plan",
            "items": [
                {
                    "id": it.get("id"),
                    "productCode": it.get("productCode"),
                    "productName": it.get("productName"),
                    "warehouse": it.get("warehouse"),
                    "buyer": it.get("buyer"),
                    "plannedQuantity": it.get("plannedQuantity"),
                    "status": it.get("status"),
                }
                for it in created_items[:50]
                if isinstance(it, dict)
            ],
        }

    if sub_action == "create_single_plan":
        body = single_plan_body(payload)
        res = _signed_request_json(
            "POST",
            _inventory_writer_base(),
            "/api/inventory/replenishment",
            principal,
            payload=body,
            request_id=_sub_request_id(request_id, "inv-single"),
            error_code="inventory_plan_create_failed",
            service_label="库存写入服务",
        )
        item = res.get("item") if isinstance(res.get("item"), dict) else {}
        return {
            "ok": True,
            "subAction": sub_action,
            "planId": item.get("id"),
            "item": item,
            "objectUrl": "/?module=inventory&view=plan",
        }

    if sub_action == "update_plan_status":
        status = str(payload.get("status") or "").strip()
        if status not in {"draft", "confirmed", "completed", "cancelled"}:
            raise AiError("status 必须是 draft/confirmed/completed/cancelled", "invalid_request", 400)
        plan_ids: list[str] = []
        if payload.get("planId"):
            plan_ids.append(text(str(payload["planId"]), "planId", 128))
        elif isinstance(payload.get("planIds"), list) and 1 <= len(payload["planIds"]) <= 50:
            plan_ids = [text(str(x), "planId", 128) for x in payload["planIds"]]
        else:
            raise AiError("请提供 planId 或 1–50 个 planIds", "invalid_request", 400)
        updated: list[dict[str, Any]] = []

        def patch_plan(idx: int, pid: str) -> None:
            patch_body: dict[str, Any] = {"id": pid, "status": status}
            if payload.get("plannedQuantity") is not None and len(plan_ids) == 1:
                patch_body["plannedQuantity"] = payload["plannedQuantity"]
            if pid in pins.get("plans", {}):
                patch_body["expected"] = pins["plans"][pid]
            res = pinned(
                "plan_changed",
                "PATCH",
                _inventory_writer_base(),
                "/api/inventory/replenishment",
                principal,
                payload=patch_body,
                request_id=_sub_request_id(request_id, f"inv-upd-{idx}"),
                error_code="inventory_plan_update_failed",
                service_label="库存写入服务",
            )
            if isinstance(res.get("item"), dict):
                updated.append(res["item"])

        failures = _each_plan(plan_ids, patch_plan)
        _name_failures(failures, pins)
        return {
            "ok": not failures,
            "subAction": sub_action,
            "updatedCount": len(updated),
            "status": status,
            "planIds": [str(it.get("id")) for it in updated if it.get("id")],
            "failures": failures,
            "objectUrl": "/?module=inventory&view=plan",
        }

    if sub_action == "sync_plan_to_dingtalk":
        plan_ids = []
        if payload.get("planId"):
            plan_ids.append(text(str(payload["planId"]), "planId", 128))
        elif isinstance(payload.get("planIds"), list) and 1 <= len(payload["planIds"]) <= 20:
            plan_ids = [text(str(x), "planId", 128) for x in payload["planIds"]]
        else:
            raise AiError("同步钉钉备货计划请提供 planId 或 1–20 个 planIds", "invalid_request", 400)
        results: list[dict[str, Any]] = []

        def sync_plan(idx: int, pid: str) -> None:
            res = _signed_request_json(
                "POST",
                _inventory_writer_base(),
                "/api/inventory/replenishment/dingtalk",
                principal,
                payload={"id": pid},
                request_id=_sub_request_id(request_id, f"inv-dt-{idx}"),
                timeout=120,
                error_code="inventory_dingtalk_sync_failed",
                service_label="库存写入服务",
            )
            results.append({"planId": pid, "result": res})

        failures = _each_plan(plan_ids, sync_plan, keep_going=True)
        _name_failures(failures, pins)
        return {
            "ok": not failures,
            "subAction": sub_action,
            "syncedCount": len(results),
            "results": results,
            "failures": failures,
        }

    if sub_action == "notify_replenishment_group":
        raw_ids = payload.get("planIds")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 50:
            raise AiError("发送备货群通知必须提供 1–50 个 planIds", "invalid_request", 400)
        plan_ids = [text(str(x), "planId", 128) for x in raw_ids]
        group_name = text(str(payload.get("targetGroupName") or "志高/特睿思备货计划群"), "targetGroupName", 120)
        robot_name = text(str(payload.get("robotName") or "志高助手"), "robotName", 80)
        preview_res = _signed_request_json(
            "POST",
            _inventory_writer_base(),
            "/api/inventory/replenishment/dingtalk/group",
            principal,
            payload={"action": "preview", "planIds": plan_ids, "targetGroupName": group_name, "robotName": robot_name},
            request_id=_sub_request_id(request_id, "inv-grp-pre"),
            error_code="inventory_group_preview_failed",
            service_label="库存写入服务",
        )
        token = str(preview_res.get("previewToken") or "").strip()
        if not token:
            raise AiError("备货群消息预览未返回 previewToken，无法发送", "inventory_group_preview_failed", 502)
        for pid, approved in pins.get("plans", {}).items():
            current = _signed_get_json(
                _inventory_reader_base(), "/api/inventory/replenishment", urlencode({"id": pid}), principal,
                timeout=8, error_code="inventory_plan_read_failed", service_label="库存读取服务",
            ).get("item") or {}
            if any(current.get(key) != value for key, value in approved.items()):
                raise AiError("内容刚被改过，请重新下指令。本次没有执行。", "conflict", 409)
        send_res = _signed_request_json(
            "POST",
            _inventory_writer_base(),
            "/api/inventory/replenishment/dingtalk/group",
            principal,
            payload={"action": "send", "planIds": plan_ids, "targetGroupName": group_name, "robotName": robot_name, "previewToken": token},
            request_id=_sub_request_id(request_id, "inv-grp-send"),
            timeout=120,
            error_code="inventory_group_send_failed",
            service_label="库存写入服务",
        )
        return {"ok": True, "subAction": sub_action, "targetGroupName": group_name, "planCount": len(plan_ids), "result": send_res}

    if sub_action == "update_guangdong_item":
        watch = _signed_request_json(
            "GET",
            _inventory_reader_base(),
            "/api/inventory/guangdong-monitor/watchlist",
            principal,
            error_code="inventory_gd_read_failed",
            service_label="库存读取服务",
        )
        body = {
            "action": "item",
            "version": pins.get("version", watch.get("version")),
            "productCode": text(str(payload.get("productCode") or ""), "productCode", 200),
            "leadDays": payload.get("leadDays"),
            "bufferDays": payload.get("bufferDays"),
            "operatorName": text(str(payload.get("operatorName") or ""), "operatorName", 200, empty=True),
            "buyer": text(str(payload.get("buyer") or ""), "buyer", 200, empty=True),
            "risk": text(str(payload.get("risk") or ""), "risk", 80, empty=True),
            "riskReason": text(str(payload.get("riskReason") or ""), "riskReason", 1000, empty=True),
            "source": "AI全程授权维护",
        }
        res = pinned(
            "version_conflict",
            "PATCH",
            _inventory_writer_base(),
            "/api/inventory/guangdong-monitor/items",
            principal,
            payload=body,
            request_id=_sub_request_id(request_id, "gd-item"),
            error_code="inventory_gd_item_failed",
            service_label="库存写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=inventory&view=guangdong"}

    if sub_action == "update_guangdong_supplier":
        watch = _signed_request_json(
            "GET",
            _inventory_reader_base(),
            "/api/inventory/guangdong-monitor/watchlist",
            principal,
            error_code="inventory_gd_read_failed",
            service_label="库存读取服务",
        )
        body = {
            "action": "supplier",
            "version": pins.get("version", watch.get("version")),
            "supplier": text(str(payload.get("supplier") or ""), "supplier", 512),
            "leadDays": payload.get("leadDays"),
            "bufferDays": payload.get("bufferDays", 7),
            "source": "AI全程授权维护",
        }
        res = pinned(
            "version_conflict",
            "PATCH",
            _inventory_writer_base(),
            "/api/inventory/guangdong-monitor/suppliers",
            principal,
            payload=body,
            request_id=_sub_request_id(request_id, "gd-sup"),
            error_code="inventory_gd_supplier_failed",
            service_label="库存写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=inventory&view=guangdong"}

    if sub_action == "update_guangdong_category_rules":
        cur = _signed_request_json(
            "GET",
            _inventory_reader_base(),
            "/api/inventory/guangdong-monitor/category-rules",
            principal,
            error_code="inventory_gd_read_failed",
            service_label="库存读取服务",
        )
        body = {
            "action": "category_rules",
            "version": pins.get("version", cur.get("version")),
            "supplementCategories": payload.get("supplementCategories") or [],
            "source": "AI全程授权维护",
        }
        res = pinned(
            "version_conflict",
            "PATCH",
            _inventory_writer_base(),
            "/api/inventory/guangdong-monitor/category-rules",
            principal,
            payload=body,
            request_id=_sub_request_id(request_id, "gd-cat"),
            error_code="inventory_gd_cat_failed",
            service_label="库存写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=inventory&view=guangdong"}

    if sub_action == "update_guangdong_watchlist":
        raw_rows = payload.get("rows")
        if not isinstance(raw_rows, list) or not raw_rows or len(raw_rows) > 500:
            raise AiError("更新广东仓监控清单必须提供 1–500 条 rows", "invalid_request", 400)
        preview = _signed_request_json(
            "POST",
            _inventory_reader_base(),
            "/api/inventory/guangdong-monitor/preview",
            principal,
            payload={"rows": raw_rows},
            error_code="inventory_gd_preview_failed",
            service_label="库存读取服务",
        )
        if not preview.get("valid"):
            raise AiError("广东仓监控清单预校验未通过，请检查货品编码与格式", "invalid_request", 400)
        res = pinned(
            "version_conflict",
            "POST",
            _inventory_writer_base(),
            "/api/inventory/guangdong-monitor/import",
            principal,
            payload={
                "action": "import",
                "rows": raw_rows,
                "version": pins.get("version", preview.get("version")),
                "contentHash": preview.get("contentHash"),
                "source": "AI全程授权维护",
            },
            request_id=_sub_request_id(request_id, "gd-watch"),
            error_code="inventory_gd_watch_failed",
            service_label="库存写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=inventory&view=guangdong"}

    if sub_action == "update_inventory_settings":
        settings_payload = payload.get("settings")
        if not isinstance(settings_payload, dict) or not settings_payload:
            raise AiError("更新库存运营设置必须提供 settings 对象", "invalid_request", 400)
        res = _signed_request_json(
            "PUT",
            _inventory_writer_base(),
            "/api/inventory/settings",
            principal,
            payload=settings_payload,
            request_id=_sub_request_id(request_id, "inv-set"),
            error_code="inventory_settings_failed",
            service_label="库存写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=inventory"}

    raise AiError(f"不支持的库存备货计划动作：{sub_action}", "invalid_request", 400)


def execute_workflow_operation_action(
    payload: dict[str, Any],
    principal,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Execute workflow work plans, comments, reminders, operation records, and launch projects via workflow writer (8062)."""
    _require_l1_admin(principal)
    sub_action = str(payload.get("subAction") or "").strip()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    if sub_action == "create_work_plan":
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            "/api/workflow/tasks",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-task-create"),
            error_code="workflow_task_create_failed",
            service_label="运营事务写入服务",
        )
        item = res.get("item") if isinstance(res.get("item"), dict) else {}
        return {"ok": True, "subAction": sub_action, "taskId": item.get("id"), "item": item, "objectUrl": "/?module=workflow&view=plan"}

    if sub_action == "update_work_plan":
        task_id = text(str(payload.get("taskId") or ""), "taskId", 128)
        query = urlencode({"id": task_id})
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            "/api/workflow/tasks",
            principal,
            query=query,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-task-upd"),
            error_code="workflow_task_update_failed",
            service_label="运营事务写入服务",
        )
        item = res.get("item") if isinstance(res.get("item"), dict) else {}
        return {"ok": True, "subAction": sub_action, "taskId": task_id, "item": item, "objectUrl": "/?module=workflow&view=plan"}

    if sub_action == "add_task_comment":
        task_id = text(str(payload.get("taskId") or ""), "taskId", 128)
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            f"/api/workflow/tasks/{quote(task_id, safe='')}/comments",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-task-cmt"),
            error_code="workflow_comment_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "taskId": task_id, "item": res.get("item"), "objectUrl": "/?module=workflow&view=plan"}

    if sub_action == "add_task_reminder":
        task_id = text(str(payload.get("taskId") or ""), "taskId", 128)
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            f"/api/workflow/tasks/{quote(task_id, safe='')}/reminders",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-task-rem"),
            error_code="workflow_reminder_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "taskId": task_id, "item": res.get("item"), "objectUrl": "/?module=workflow&view=plan"}

    if sub_action == "create_inventory_work_item":
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            "/api/workflow/inventory-work-items",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-inv-work"),
            error_code="workflow_inv_work_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=workflow&view=plan"}

    if sub_action == "create_operation_record":
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            "/api/workflow/operations-records",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-rec-create"),
            error_code="workflow_record_create_failed",
            service_label="运营事务写入服务",
        )
        item = res.get("item") if isinstance(res.get("item"), dict) else {}
        return {"ok": True, "subAction": sub_action, "recordId": item.get("id"), "item": item, "objectUrl": "/?module=workflow&view=records"}

    if sub_action == "update_operation_record":
        record_id = text(str(payload.get("recordId") or ""), "recordId", 128)
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            f"/api/workflow/operations-records/{quote(record_id, safe='')}",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-rec-upd"),
            error_code="workflow_record_update_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "recordId": record_id, "item": res.get("item"), "objectUrl": "/?module=workflow&view=records"}

    if sub_action == "create_launch_project":
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            "/api/workflow/launch-projects",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-lp-create"),
            error_code="workflow_launch_create_failed",
            service_label="运营事务写入服务",
        )
        item = res.get("item") if isinstance(res.get("item"), dict) else {}
        return {"ok": True, "subAction": sub_action, "projectId": item.get("id"), "item": item, "objectUrl": "/?module=workflow&view=launch"}

    if sub_action == "update_launch_project":
        project_id = str(uuid.UUID(text(str(payload.get("projectId") or ""), "projectId", 64)))
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            f"/api/workflow/launch-projects/{project_id}",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-lp-upd"),
            error_code="workflow_launch_update_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "projectId": project_id, "item": res.get("item"), "objectUrl": "/?module=workflow&view=launch"}

    if sub_action == "update_launch_stage":
        project_id = str(uuid.UUID(text(str(payload.get("projectId") or ""), "projectId", 64)))
        stage_key = text(str(payload.get("stageKey") or ""), "stageKey", 40)
        if stage_key not in {"modeling", "pricing", "image", "video", "listing", "stocking", "review"}:
            raise AiError("stageKey 必须是 modeling/pricing/image/video/listing/stocking/review", "invalid_request", 400)
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            f"/api/workflow/launch-projects/{project_id}/stages/{stage_key}",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "wf-lp-stage"),
            error_code="workflow_launch_stage_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "projectId": project_id, "stageKey": stage_key, "item": res.get("item"), "objectUrl": "/?module=workflow&view=launch"}

    raise AiError(f"不支持的运营事务动作：{sub_action}", "invalid_request", 400)


def execute_auxiliary_config_action(
    payload: dict[str, Any],
    principal,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Execute safe auxiliary workflow/AI configuration updates without modifying any underlying business facts."""
    _require_l1_admin(principal)
    sub_action = str(payload.get("subAction") or "").strip()
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}

    if sub_action == "update_cs_auto_analysis_settings":
        from . import customer_service_auto_analysis_settings
        saved = customer_service_auto_analysis_settings.save(data, principal)
        return {"ok": True, "subAction": sub_action, "result": saved}

    if sub_action == "update_new_product_weekly_report_config":
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            "/api/workflow/new-product-weekly-report-config",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "aux-np-cfg"),
            error_code="workflow_report_config_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "result": res, "objectUrl": "/?module=workflow&view=launch"}

    if sub_action == "create_product_line":
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            "/api/workflow/new-product-lines",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "aux-pl-create"),
            error_code="workflow_product_line_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "item": res.get("item"), "objectUrl": "/?module=workflow&view=launch"}

    if sub_action == "update_product_line":
        line_id = str(uuid.UUID(text(str(payload.get("lineId") or ""), "lineId", 64)))
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            f"/api/workflow/new-product-lines/{line_id}",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "aux-pl-upd"),
            error_code="workflow_product_line_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "lineId": line_id, "item": res.get("item"), "objectUrl": "/?module=workflow&view=launch"}

    if sub_action == "create_work_template":
        res = _signed_request_json(
            "POST",
            _workflow_writer_base(),
            "/api/workflow/templates",
            principal,
            payload=data,
            request_id=_sub_request_id(request_id, "aux-tpl-create"),
            error_code="workflow_template_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "item": res.get("item"), "objectUrl": "/?module=workflow&view=plan"}

    if sub_action == "update_work_template":
        template_id = text(str(payload.get("templateId") or ""), "templateId", 128)
        res = _signed_request_json(
            "PATCH",
            _workflow_writer_base(),
            "/api/workflow/templates",
            principal,
            query=urlencode({"id": template_id}),
            payload=data,
            request_id=_sub_request_id(request_id, "aux-tpl-upd"),
            error_code="workflow_template_failed",
            service_label="运营事务写入服务",
        )
        return {"ok": True, "subAction": sub_action, "templateId": template_id, "item": res.get("item"), "objectUrl": "/?module=workflow&view=plan"}

    raise AiError(f"不支持的辅助配置动作：{sub_action}", "invalid_request", 400)
