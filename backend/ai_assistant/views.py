from __future__ import annotations
import hashlib
import json
import logging
import re
import time
from datetime import timedelta
from threading import BoundedSemaphore
from django.conf import settings
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from sales.auth import PrincipalEnvelopeError, verify_principal
from . import (
    models as m,
    configuration,
    memory,
    chat,
    workflows,
    space,
    channels,
    sandbox,
    provider,
    transport,
    knowledge,
    datasets,
    dingtalk_settings,
    prompt_settings,
    report_library,
    reports,
    business_evidence,
    business_reports,
    dingtalk_schedules,
    customer_service_auto_analysis_settings,
)
from .control_models import AiWriteReceipt, AiMutationAudit
from .policy import (
    AiError,
    boolean,
    canonical,
    cas,
    choice,
    current_principal,
    digest,
    fields,
    identifier,
    mutation,
    revision,
    authority,
    text,
    uid,
)

logger = logging.getLogger(__name__)


# processing 回执的租期：进程崩溃在 handler() 执行期间（finish() 之前）会让回执永远停在
# processing，同一 request_id 之后永远 409，且 ai_write_authority / ai_cutover_check 只要
# 存在 processing 回执就拒绝切换。created_at 在创建时一次性写入、此后不再变化，可直接当租期
# 起点，不需要新增字段。超租期不自动重放 handler（不确定操作不可重放），只把回执转入
# stale_manual_review 人工对账状态，释放同 request_id 的后续请求与写权限切换门禁。
PROCESSING_LEASE = timedelta(minutes=30)

# 照 customer_service/write_requests.py 等域的 7 天 TTL 模板：AiWriteReceipt 当前无清理，
# response_payload 永久保存完整响应。其他域靠专用 expires_at 字段做到期批量删除；AI 域不新增
# 字段，直接复用已有的 completed_at 做同等的惰性清理（写入路径顺带删除早于 7 天前完成的回执），
# stale_manual_review/processing 状态不在此清理范围内，必须留给人工对账。
COMPLETED_RECEIPT_TTL = timedelta(days=7)


def _prune_expired_receipts():
    cutoff = timezone.now() - COMPLETED_RECEIPT_TTL
    stale_ids = list(
        AiWriteReceipt.objects.filter(status="completed", completed_at__lte=cutoff)
        .order_by("completed_at")
        .values_list("request_id", flat=True)[:20]
    )
    if stale_ids:
        AiWriteReceipt.objects.filter(request_id__in=stale_ids).delete()


def response(payload, status=200, replayed=False):
    result = JsonResponse(
        payload,
        status=status,
        json_dumps_params={"ensure_ascii": False, "separators": (",", ":")},
    )
    result["Cache-Control"] = "no-store"
    result["X-AI-Revision"] = revision()
    if replayed:
        result["X-Teruisi-Write-Replay"] = "1"
    return result


def body(request, *, max_bytes=1024 * 1024):
    if request.content_type != "application/json":
        raise AiError("请求必须使用 application/json", "invalid_request", 415)
    if len(request.body) > max_bytes:
        raise AiError("请求正文超限", "payload_too_large", 413)
    try:
        result = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise AiError("请求不是有效 JSON") from e
    if not isinstance(result, dict):
        raise AiError("请求不是 JSON 对象")
    return result


def write(request, principal, handler, *, external=False, audit_only=False, commit_in_handler=False):
    request_id = request.headers["X-Teruisi-Request-Id"]
    identity = {
        "actor_email": principal.email.lower(),
        "principal_digest": digest({"role": principal.role, "scope": principal.scope}),
        "method": request.method,
        "path": request.path,
        "query_sha256": hashlib.sha256(
            request.META.get("QUERY_STRING", "").encode()
        ).hexdigest(),
        "body_sha256": request.headers["X-Teruisi-Content-SHA256"].lower(),
    }
    lease_expired = False
    with mutation(principal, audit_only=audit_only):
        _prune_expired_receipts()
        existing = AiWriteReceipt.objects.select_for_update().filter(request_id=request_id).first()
        if existing:
            if any(getattr(existing, k) != v for k, v in identity.items()):
                raise AiError("请求标识绑定已变化", "conflict", 409)
            if existing.status == "completed":
                return response(existing.response_payload, existing.response_status, True)
            if existing.status == "processing" and existing.created_at <= timezone.now() - PROCESSING_LEASE:
                # 转 stale_manual_review 必须在本次 mutation() 事务内提交，不能跟随随后
                # 抛出的 AiError 一起回滚；否则同一 request_id 会永远卡在 processing。
                existing.status = "stale_manual_review"
                existing.save(update_fields=["status"])
                lease_expired = True
            else:
                raise AiError(
                    "请求已受理，禁止重复执行不确定操作", "request_pending", 409
                )
        else:
            receipt = AiWriteReceipt.objects.create(request_id=request_id, **identity)
            if not external:
                payload, status = handler()
                return finish(receipt, principal, payload, status)
    if lease_expired:
        raise AiError(
            "请求处理租期超时，结果未知，已转人工对账；不会自动重放",
            "processing_lease_expired",
            409,
        )
    if commit_in_handler:
        def complete(payload, status):
            from django.db import connection
            if not connection.in_atomic_block:
                raise AiError("证据提交缺少事务", "conflict", 409)
            receipt = AiWriteReceipt.objects.select_for_update().get(request_id=request_id)
            if receipt.status != "processing":
                raise AiError("请求完成栅栏失效", "conflict", 409)
            return finish(receipt, principal, payload, status)
        return handler(complete)
    payload, status = handler()
    with mutation(principal, audit_only=audit_only):
        receipt = AiWriteReceipt.objects.select_for_update().get(request_id=request_id)
        if receipt.status != "processing":
            raise AiError("请求完成栅栏失效", "conflict", 409)
        return finish(receipt, principal, payload, status)


def finish(receipt, principal, payload, status):
    receipt.status = "completed"
    receipt.response_payload = payload
    receipt.response_status = status
    receipt.completed_at = timezone.now()
    receipt.save()
    AiMutationAudit.objects.create(
        request_id=receipt.request_id,
        actor_email=principal.email.lower(),
        actor_role=principal.role,
        action=receipt.method + " " + receipt.path,
        scope_digest=digest(principal.scope),
        response_digest=digest(payload),
        revision=int(revision()) + 1,
    )
    return response(payload, status)


def _dispatch(request, path=""):
    try:
        if path == "pi/n8n-admission":
            from . import pi_business_n8n
            return pi_business_n8n.admission(request)
        if path == "pi/gateway":
            from . import pi_views
            return pi_views.gateway(request)
        principal = verify_principal(request)
        if path == "pi" or path.startswith("pi/"):
            from . import pi_views
            return pi_views.dispatch(request, path, principal)
        endpoint = path.strip("/")
        routes = {
            r"business-plan/preview": {"POST"},
            r"business-reports": {"POST"},
            r"market-v2-parked-reports": {"POST"},
            r"market-v2-parked-reports/[A-Za-z0-9_-]{1,160}/preview": {"GET"},
            r"market-v2-cap-approvals/[0-9a-f]{64}": {"POST"},
            r"market-v2-cap-approvals/[0-9a-f]{64}/(?:preview|outcome)": {"GET"},
            r"market-v2-cap-approvals/[0-9a-f]{64}/revoke": {"POST"},
            r"business-files/[A-Za-z0-9_-]{1,160}": {"GET"},
            r"business-files/[A-Za-z0-9_-]{1,160}/control": {"POST"},
            r"business-files/[A-Za-z0-9_-]{1,160}/chunks/(?:html|xlsx)": {"GET"},
            r"business-files/[A-Za-z0-9_-]{1,160}/volumes/(?:0|[1-9][0-9]?|100)/chunks/(?:html|xlsx|json)": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/files": {"GET", "POST"},
            r"reports/[A-Za-z0-9_-]{1,160}/budget": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/budget-reference": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/integrated-directory": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/integrated-analysis-table": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/integrated-budget": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/screening/(?:package|analysis|budget)": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/promotion-keyword-sku": {"GET"},
            r"promotion-tool-dispatch/[A-Za-z0-9_-]{1,160}": {"POST"},
            r"market-v2-tool-candidate/[A-Za-z0-9_-]{1,160}": {"POST"},
            r"market-v2-base-tool-candidate/[A-Za-z0-9_-]{1,160}": {"POST"},
            r"reports/[A-Za-z0-9_-]{1,160}/market-dynamics": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/market-observation": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/market-source-qualification": {"POST"},
            r"reports/[A-Za-z0-9_-]{1,160}/budget-preview": {"POST"},
            r"business-evidence": {"GET", "POST"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}": {"GET", "DELETE"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/mapping": {"GET"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/mapping-v2": {"GET"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/analysis": {"GET"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/budget-targets": {"GET"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/budget-preview": {"POST"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/sources(?:/[A-Za-z0-9_-]{1,160})?": {"GET"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/(?:collect|finish|control)": {"POST"},
            r"business-evidence/[A-Za-z0-9_-]{1,160}/chunks/[A-Za-z0-9_-]{1,160}": {"GET"},
            r"business-v3-source-read/[A-Za-z0-9_-]{1,160}/directory": {"POST"},
            r"business-v3-source-read/[A-Za-z0-9_-]{1,160}/pages/[A-Za-z0-9_-]{1,160}": {"POST"},
            r"report-library": {"GET", "POST"},
            r"skill-packages": {"GET", "POST", "DELETE"},
            r"projects": {"GET", "POST", "PATCH", "DELETE"},
            r"action-drafts": {"GET", "POST"},
            r"knowledge-base": {"GET", "POST", "DELETE"},
            r"reports": {"GET", "POST"},
            r"reports/[A-Za-z0-9_-]{1,160}": {"GET", "DELETE"},
            r"reports/[A-Za-z0-9_-]{1,160}/content": {"GET"},
            r"reports/[A-Za-z0-9_-]{1,160}/send": {"POST"},
            r"codex-guidance": {"GET", "POST"},
            r"prompt-settings": {"GET", "POST"},
            r"network-settings": {"GET", "PATCH"},
            r"browser-settings": {"GET", "PATCH", "POST"},
            r"dingtalk-settings": {"GET", "PATCH"},
            r"execution-guardrails": {"GET", "PATCH", "POST"},
            r"dingtalk-schedules": {"GET", "POST"},
            r"dingtalk-delivery-alerts": {"GET"},
            r"customer-service-auto-analysis-settings": {"GET", "PATCH"},
            r"dingtalk-schedules/run": {"POST"},
            r"datasets(?:/[a-z][a-z0-9_]{0,63})?": {"GET"},
            r"datasets/[a-z][a-z0-9_]{0,63}/query": {"POST"},
            r"models|channels|space/(?:profiles|templates)": {"GET", "POST", "DELETE"},
            r"model-costs": {"GET"},
            r"conversations": {"GET", "PATCH", "DELETE"},
            r"mentions": {"GET"},
            r"evidence/[A-Za-z0-9_-]{1,160}": {"GET"},
            r"chat-feedback": {"GET", "POST"},
            r"chat|memories|sandbox|agent-jobs|workflow-runs|space/jobs": {
                "GET",
                "POST",
            },
            r"memories/[A-Za-z0-9_-]{1,160}": {"GET", "PATCH", "DELETE"},
            r"(?:agent-jobs|workflow-runs|space/jobs)/[A-Za-z0-9_-]{1,160}": {"GET"},
            r"(?:agent-jobs|workflow-runs)/[A-Za-z0-9_-]{1,160}/(?:cancel|resume)|space/jobs/[A-Za-z0-9_-]{1,160}/cancel|chat/cancel": {
                "POST"
            },
            r"workflow-runs/[A-Za-z0-9_-]{1,160}/nodes/[A-Za-z0-9_-]{1,160}/review": {
                "POST"
            },
            r"artifacts/[A-Za-z0-9_-]{1,160}|space/(?:meta|assets|references)|space/assets/[A-Za-z0-9_-]{1,160}/content": {
                "GET"
            },
            r"space/assets/[A-Za-z0-9_-]{1,160}": {"PATCH"},
            r"consumer|scheduler|callback/[A-Za-z0-9_-]{1,160}|customer-service-auto-analysis-switch": {"POST"},
        }
        methods = next(
            (
                methods
                for pattern, methods in routes.items()
                if re.fullmatch(pattern, endpoint)
            ),
            None,
        )
        if not methods:
            raise AiError("AI 接口不存在", "not_found", 404)
        if request.method not in methods:
            raise AiError("AI 接口不支持当前方法", "invalid_request", 405)
        parts = path.strip("/").split("/")
        root = parts[0]
        payload = (
            body(
                request,
                max_bytes=(
                    16 * 1024 * 1024
                    if root in {"skill-packages", "projects", "knowledge-base"}
                    else 10 * 1024 * 1024
                    if endpoint == "space/jobs"
                    else 1024 * 1024
                ),
            )
            if request.method not in {"GET", "DELETE"} or request.body
            else {}
        )
        consumer_read = root == "consumer" and payload.get("operation") in {
            "memory-recall",
            "analysis-describe",
            "datasets-describe",
            "datasets-query",
            "skill-reference-read",
        }
        credential_read = root == "consumer" and payload.get("operation") in {
            "model-runtime", "model-list", "knowledge"}
        # Cost summary aggregates chat receipts and Pi dispatch ledgers, which
        # only the writer role may read (the reader role is deliberately
        # denied those tables), so it is routed like the model admin GET.
        model_admin_read = root in {"models", "model-costs", "network-settings", "customer-service-auto-analysis-settings", "execution-guardrails"} and request.method == "GET"
        chat_status_read = path == "chat" and request.method == "GET" and "clientRequestId" in request.GET
        report_detail_shape = (request.method == "GET" and
            re.fullmatch(r"reports/[A-Za-z0-9_-]{1,160}", endpoint) is not None)
        # URLConf accepts a trailing slash in its generic capture. Do not let
        # strip('/') turn that alternate signed path into the writer-only GET.
        if report_detail_shape and path != endpoint:
            raise AiError("AI 接口不存在", "not_found", 404)
        report_detail_read = report_detail_shape and path == endpoint
        if root in {"mentions", "evidence", "chat-feedback"} and path != endpoint:
            raise AiError("AI 接口不存在", "not_found", 404)
        human_cap_path = root == "market-v2-cap-approvals"
        if human_cap_path and path != endpoint:
            raise AiError("AI 接口不存在", "not_found", 404)
        writer = (
            request.method != "GET" or root in {"artifacts"} or
            root == "reports" and parts[-1] == "content" or
            model_admin_read or chat_status_read or report_detail_read or human_cap_path
        ) and not consumer_read and root != "datasets"
        if re.fullmatch(r"(?:reports|business-evidence)/[A-Za-z0-9_-]{1,160}/budget-preview", endpoint) and request.method == "POST":
            writer = False
        if endpoint == "business-plan/preview" and request.method == "POST":
            writer = False
        if root == "promotion-tool-dispatch" and request.method == "POST":
            writer = False
        if root == "market-v2-tool-candidate" and request.method == "POST":
            writer = False
        if root == "market-v2-base-tool-candidate" and request.method == "POST":
            writer = False
        source_qualification = re.fullmatch(
            r"reports/[A-Za-z0-9_-]{1,160}/market-source-qualification", endpoint) is not None
        if source_qualification:
            if path != endpoint:
                raise AiError("AI 接口不存在", "not_found", 404)
            writer = False
        role = settings.DJANGO_PROCESS_ROLE
        if role not in {"development", "ai_writer" if writer else "ai_reader"}:
            raise AiError("接口不属于当前读写进程", "access_denied", 403)
        authority()
        if any(len(request.GET.getlist(k)) != 1 for k in request.GET):
            raise AiError("查询参数不能重复")
        params = request.GET.dict()
        if root not in {"callback", "scheduler", "customer-service-auto-analysis-switch"}:
            edge_can_view_cost = bool(getattr(principal, "can_view_cost", True))
            edge_pages = tuple(getattr(principal, "pages", ()))
            principal = current_principal(
                principal, write=writer and not (model_admin_read or chat_status_read) and
                    root not in {"consumer", "artifacts", "reports"}
            )
            if (
                bool(getattr(principal, "can_view_cost", True)) != edge_can_view_cost
                or tuple(getattr(principal, "pages", ())) != edge_pages
            ):
                from sales.auth import Principal
                principal = Principal(
                    principal.email,
                    principal.display_name,
                    principal.role,
                    principal.scope,
                    pages=edge_pages,
                    can_view_cost=bool(getattr(principal, "can_view_cost", True)) and edge_can_view_cost,
                )
        if root in {"models", "model-costs", "channels", "codex-guidance", "prompt-settings", "network-settings", "browser-settings", "dingtalk-settings", "dingtalk-schedules", "customer-service-auto-analysis-settings", "execution-guardrails", "market-v2-cap-approvals"} or parts[:2] in [
            ["space", "profiles"],
            ["space", "templates"],
        ]:
            current_principal(principal, admin=True)
        request_id = request.headers["X-Teruisi-Request-Id"]
        if source_qualification:
            from . import business_market_source_qualification
            fields(params, set())
            current_principal(principal, admin=True)
            return response(business_market_source_qualification.inspect(
                parts[1], payload, principal))
        if human_cap_path:
            from . import business_market_v2_human_cap_owner as cap_owner
            if params:
                raise AiError("费用审批接口不接受查询参数", "invalid_request", 400)
            ledger_id = parts[1]
            if request.method == "GET":
                return response((cap_owner.preview if parts[2] == "preview"
                    else cap_owner.outcome)(ledger_id, principal))
            if parts[-1] == "revoke":
                return write(request, principal,
                    lambda: (cap_owner.revoke(ledger_id, payload, principal), 200))
            return write(request, principal,
                lambda: (cap_owner.approve(ledger_id, payload, principal), 200))
        if root == "market-v2-parked-reports":
            if getattr(settings, "AI_MARKET_V2_PREVIEW_ENABLED", False) is not True:
                raise AiError("市场v2停放预览尚未启用", "market_v2_preview_not_ready", 409)
            current_principal(principal, admin=True, write=request.method == "POST")
            if request.method == "GET":
                from .business_market_v2_parked_preview import read as parked_preview
                return response(parked_preview(parts[1], params, principal))
            from .business_market_v2_parked_creation import create as create_parked
            fields(params, set())
            return write(request, principal,
                lambda complete: create_parked(payload, principal,
                    commit=lambda result, status: complete({**result,
                        "materialAdmitted": False,
                        "agentReadPersisted": False,
                        "actualAgentBound": False,
                        "authorityVerified": False,
                        "renderer": False,
                        "requestMaterialReplayed": True}, status)),
                external=True, commit_in_handler=True)
        if root == "promotion-tool-dispatch":
            from . import business_promotion_dispatch_tool
            fields(params, set())
            fields(payload, {"name", "arguments", "providerCallId"},
                {"name", "arguments", "providerCallId"})
            if request_id != parts[1]:
                raise AiError("词货工具派发ID与签名请求不一致", "access_denied", 403)
            return response(business_promotion_dispatch_tool.read(
                parts[1], payload["name"], payload["arguments"],
                payload["providerCallId"], principal))
        if root == "market-v2-tool-candidate":
            from . import business_market_v2_transport_candidate as market_transport
            from . import business_market_v2_transport_contract as market_contract
            if getattr(settings, "AI_MARKET_V2_AGENT_RUNTIME_ENABLED", False) is not True:
                raise AiError("市场v2第五工具候选尚未启用", "conflict", 409)
            current_principal(principal, admin=True)
            fields(params, set())
            fields(payload, {"arguments", "providerCallId"},
                {"arguments", "providerCallId"})
            if (request_id != parts[1] or type(payload["providerCallId"]) is not str
                    or not 1 <= len(payload["providerCallId"]) <= 160
                    or any(ord(char) < 32 for char in payload["providerCallId"])):
                raise AiError("市场v2工具候选签名调用身份无效", "access_denied", 403)
            args = payload["arguments"]
            if type(args) is not dict:
                raise AiError("市场v2工具候选参数必须为对象")
            fields(args, {"reportId", "marketContextDigest", "marketManifestDigest",
                "role", "mode", "view", "offset", "limit", "rowIndex", "rowId"},
                {"reportId", "marketContextDigest", "marketManifestDigest",
                    "role", "mode"})
            claim = {"schemaVersion": "business-market-v2-fifth-read-injected-call-v1",
                "admittedReportId": args["reportId"],
                "jobId": "market-preview-job-" + parts[1],
                "providerDispatchId": "market-preview-provider-" + parts[1],
                "providerCallId": payload["providerCallId"],
                "role": args["role"],
                "marketManifestDigest": args["marketManifestDigest"],
                "marketContextDigest": args["marketContextDigest"]}
            selected = {key: value for key, value in args.items()
                if key not in {"role", "marketManifestDigest"}}
            from business_analysis.contracts import AnalysisContractError
            try:
                market_contract.request(market_contract.SURFACE,
                    market_contract.PROFILE, market_contract.TOOL, claim, selected)
            except AnalysisContractError as error:
                raise AiError("市场v2工具候选模式或身份参数无效",
                    "invalid_request", 400) from error
            return response(market_transport.read(market_contract.SURFACE,
                market_contract.PROFILE, market_contract.TOOL, claim,
                selected, principal))
        if root == "market-v2-base-tool-candidate":
            from . import business_market_v2_base_tool_candidate as base_tool
            if getattr(settings, "AI_MARKET_V2_AGENT_RUNTIME_ENABLED", False) is not True:
                raise AiError("市场v2基础工具别名尚未启用", "conflict", 409)
            current_principal(principal, admin=True)
            fields(params, set())
            fields(payload, {"name", "arguments", "providerCallId"},
                {"name", "arguments", "providerCallId"})
            if (request_id != parts[1] or type(payload["providerCallId"]) is not str
                    or not 1 <= len(payload["providerCallId"]) <= 160
                    or any(ord(char) < 32 for char in payload["providerCallId"])):
                raise AiError("市场v2基础工具签名候选身份无效", "access_denied", 403)
            if type(payload["name"]) is not str or payload["name"] not in base_tool.NAMES:
                raise AiError("市场v2基础工具别名不属于独立目录", "invalid_request", 400)
            return response(base_tool.read(payload["name"], payload["arguments"],
                principal))
        if root == "business-plan":
            from .business_planning import preview
            fields(params, set())
            return response(preview(payload, principal))
        if root == "reports" and parts[-1] in {"integrated-directory", "integrated-analysis-table", "integrated-budget"}:
            from . import business_integrated_tools
            operation = {"integrated-directory":"directory", "integrated-analysis-table":"analysis", "integrated-budget":"budget"}[parts[-1]]
            return response(business_integrated_tools.read(parts[1], operation, params, principal))
        if root == "reports" and len(parts)==4 and parts[2]=="screening":
            from . import business_screening_tools
            return response(business_screening_tools.read(parts[1],parts[3],params,principal))
        if root == "reports" and len(parts)==3 and parts[2]=="promotion-keyword-sku":
            from . import business_promotion_runtime_tools
            return response(business_promotion_runtime_tools.read(parts[1],params,principal))
        if root == "reports" and len(parts)==3 and parts[2]=="market-dynamics":
            from . import business_market_runtime_tools
            return response(business_market_runtime_tools.read(parts[1],params,principal))
        if root == "reports" and len(parts)==3 and parts[2]=="market-observation":
            from . import business_market_observation_runtime_tools
            return response(business_market_observation_runtime_tools.read(parts[1],params,principal))
        if root == "reports" and parts[-1] == "budget-reference":
            from . import business_budget_store
            fields(params, {"runId", "offset", "limit"}, {"runId"})
            report = reports.get(parts[1], principal)
            snapshot = json.loads(report.snapshot_json)
            if not business_reports.is_budget_snapshot(snapshot) or params["runId"] != snapshot.get("evidenceRunId"):
                raise AiError("预算报告与固定证据不一致", "access_denied", 403)
            offset = params.get("offset", "0")
            if not re.fullmatch(r"0|[1-9][0-9]?", offset) or params.get("limit", "20") != "20":
                raise AiError("固定预算分页无效")
            return response(business_budget_store.page(report, principal, offset=int(offset), limit=20))
        if root == "reports" and parts[-1] == "budget":
            from .business_budget import read as read_budget_scenarios
            return response(read_budget_scenarios(parts[1], params, principal))
        if root == "reports" and parts[-1] == "budget-preview":
            from .business_budget import preview
            fields(params, set())
            return response(preview(parts[1], payload, principal))
        if root == "business-files" or root == "reports" and parts[-1] == "files":
            from . import business_files
            current_principal(principal, admin=True)
            if root == "reports":
                fields(params, set())
                if request.method == "GET":
                    return response(business_files.listing(parts[1], principal))
                fixed = reports.get(parts[1], principal)
                if json.loads(fixed.snapshot_json).get("executionProfile") in {
                        "business-agent-screening-reference-v1", "business-agent-screening-promotion-reference-v1"}:
                    return write(request, principal, lambda commit: business_files.create(parts[1], payload, principal, commit=commit),
                        external=True, commit_in_handler=True)
                return write(request, principal, lambda: (business_files.create(parts[1], payload, principal), 200))
            if request.method == "GET":
                if len(parts) == 6:
                    from .business_volume_files import chunk as volume_chunk
                    return response(volume_chunk(parts[1], parts[3], parts[5], params, principal))
                if len(parts) == 4:
                    return response(business_files.chunk(parts[1], parts[3], params, principal))
                fields(params, set())
                return response({"item": business_files.mapping(business_files.get(parts[1], principal))})
            fields(params, set())
            if payload.get("action") in {"resume", "rebuild"}:
                fixed = business_files.get(parts[1], principal)
                if json.loads(fixed.report.snapshot_json).get("executionProfile") in {
                        "business-agent-screening-reference-v1", "business-agent-screening-promotion-reference-v1"}:
                    return write(request, principal, lambda commit: business_files.control(parts[1], payload, principal, commit=commit),
                        external=True, commit_in_handler=True)
            return write(request, principal, lambda: (business_files.control(parts[1], payload, principal), 200))
        if root == "business-reports":
            fields(params, set())
            if "analysisMode" in payload:
                if (payload.get("analysisMode") == "screening-promotion-v1"
                        and getattr(settings, "AI_PROMOTION_AGENT_RUNTIME_ENABLED", False) is not True):
                    raise AiError("词货五角色分析尚未启用", "promotion_runtime_not_ready", 409)
                return write(request, principal, lambda commit: business_reports.create(payload, principal, commit=commit),
                    external=True, commit_in_handler=True)
            return write(request, principal, lambda: (business_reports.create(payload, principal), 200))
        if root == "business-v3-source-read":
            from . import business_v3_source_read
            fields(params, set())
            current_principal(principal, admin=True, write=True)
            if parts[2] == "directory":
                return response(business_v3_source_read.directory(parts[1], payload, principal))
            return response(business_v3_source_read.page(parts[1], parts[3], payload, principal))
        if root == "business-evidence":
            current_principal(principal, admin=True)
            if parts[-1] == "budget-preview":
                from .business_budget_builder import preview as preview_initial_budget
                fields(params, set())
                return response(preview_initial_budget(parts[1], payload, principal))
            if request.method == "GET":
                if len(parts) == 1:
                    return response(business_evidence.listing(params, principal))
                if len(parts) >= 3 and parts[2] == "sources":
                    if len(parts) == 3:
                        return response(business_evidence.directory(parts[1], params, principal))
                    fields(params, set())
                    return response(business_evidence.source_detail(parts[1], parts[3], principal))
                if parts[-1] == "analysis":
                    return response(business_evidence.analysis_table(parts[1], params, principal))
                if parts[-1] == "budget-targets":
                    from .business_budget_builder import targets as initial_budget_targets
                    return response(initial_budget_targets(parts[1], params, principal))
                if parts[-1] == "mapping":
                    return response(business_evidence.reconcile_products(parts[1], params, principal))
                if parts[-1] == "mapping-v2":
                    from .business_identity import page as product_mapping_page
                    return response(product_mapping_page(parts[1], params, principal))
                if len(parts) == 4:
                    return response(business_evidence.chunk(parts[1], parts[3], params, principal))
                fields(params, set())
                return response(business_evidence.detail(parts[1], principal))
            fields(params, set())
            if request.method == "DELETE" and len(parts) == 2:
                return write(request, principal, lambda: (business_evidence.delete(parts[1], principal), 200))
            if len(parts) == 1:
                return write(request, principal, lambda: (business_evidence.create(payload, principal), 200))
            if parts[-1] == "collect":
                return write(request, principal, lambda commit: business_evidence.collect(parts[1], payload, principal, request_id, commit=commit), external=True, commit_in_handler=True)
            if parts[-1] == "control":
                from .business_collection import control
                return write(request, principal, lambda: (control(parts[1], payload, principal), 200))
            return write(request, principal, lambda: (business_evidence.finish(parts[1], payload, principal), 200))
        if root == "report-library":
            if request.method == "GET":
                return response(report_library.read(principal, params))
            fields(params, set())
            if payload.get("action") == "delete":
                return write(request, principal, lambda: (report_library.remove(payload, principal), 200))
            return write(request, principal, lambda: (report_library.save(payload, principal), 200))
        if root == "reports":
            if request.method == "GET":
                if len(parts) == 1:
                    return response(reports.listing(params, principal))
                if parts[-1] == "content":
                    return response(reports.download(parts[1], params, principal))
                fields(params, set())
                return response(reports.detail(parts[1], principal))
            fields(params, set())
            if request.method == "DELETE" and len(parts) == 2:
                return write(request, principal, lambda: (reports.delete(parts[1], principal), 200))
            if len(parts) == 1:
                return write(request, principal, lambda: (reports.create(payload, principal), 200), external=True)
            return write(request, principal, lambda: (reports.send(parts[1], payload, principal), 200), external=True)
        if root == "codex-guidance":
            from . import codex_guidance
            if request.method == "GET":
                return response(codex_guidance.read(principal, params))
            fields(params, set())
            if payload.get("action") in ("validate", "preview"):
                return response(codex_guidance.preview(principal, payload))
            return write(request, principal, lambda: (codex_guidance.save(principal, payload), 200))
        if root == "prompt-settings":
            if request.method == "GET":
                return response(prompt_settings.read(principal, params))
            fields(params, set())
            return write(request, principal, lambda: (prompt_settings.save(payload, principal), 200))
        if root == "datasets":
            if request.method == "GET":
                fields(payload, set())
                fields(params, {"page", "pageSize", "domain"} if len(parts) == 1 else set())
                return response(datasets.describe(principal, parts[1] if len(parts) == 2 else None,
                    page=int(params.get("page", "1")), page_size=int(params.get("pageSize", "20")), domain=params.get("domain")))
            fields(params, set())
            return response(datasets.query(parts[1], payload, principal, request_id))
        if root == "chat" and len(parts) == 1 and request.method == "POST":
            if "text/event-stream" in request.headers.get("Accept", ""):
                from .chat_stream import response as stream_response
                return stream_response(payload, principal, request_id)
            return response(chat.answer(payload, principal, request_id))
        if (
            root in {"agent-jobs", "workflow-runs"}
            and len(parts) == 1
            and request.method == "POST"
        ):
            result = workflows.create(payload, principal, root == "workflow-runs")
            return response(result, 200 if result["replayed"] else 201)
        if parts == ["space", "jobs"] and request.method == "POST":
            result = space.create(payload, principal)
            return response(result, 200 if result["replayed"] else 201)
        if root == "sandbox" and request.method == "POST":
            return response(sandbox.run(payload, principal, request_id), 201)
        if root == "scheduler":
            if (
                principal.email != "ai-scheduler@teruisi.internal"
                or principal.role != "operator"
                or principal.scope is not None
            ):
                raise AiError("调度身份无效", "access_denied", 403)
            fields(payload, {"queue"}, {"queue"})
            from .business_parallel import agent_queue_tick
            from .business_files import tick as file_tick
            from .business_collection import tick as collection_tick
            runner = {
                "agent": agent_queue_tick,
                "files": file_tick,
                "evidence": collection_tick,
                "workflow": workflows.workflow_tick,
                "space": space.tick,
            }.get(payload["queue"])
            if not runner:
                raise AiError("队列无效")
            return response(runner())
        if root == "callback":
            if (
                principal.email != "ai-callback@teruisi.internal"
                or principal.role != "viewer"
                or principal.scope is not None
            ):
                raise AiError("回调传输身份无效", "access_denied", 403)
            with mutation():
                return response(channels.callback(parts[1], payload))
        if root == "customer-service-auto-analysis-switch":
            if (
                principal.email != "ai-scheduler@teruisi.internal"
                or principal.role != "operator"
                or principal.scope is not None
            ):
                raise AiError("调度身份无效", "access_denied", 403)
            fields(payload, set())
            auto_analysis_enabled, backlog_enabled = customer_service_auto_analysis_settings.switch_for_background()
            return response({"autoAnalysisEnabled": auto_analysis_enabled, "backlogEnabled": backlog_enabled})
        if credential_read:
            # Read-only credential relay belongs to the protected writer
            # process.  Keep it outside write() so it creates no mutation
            # receipt and cannot be replayed as a state-changing request.
            return response(consumer(payload, principal, request_id))
        if chat_status_read:
            # Only this scoped lookup needs access to the protected receipts.
            return response(chat.messages(params, principal))
        if model_admin_read:
            # The existing administrator settings response includes a key
            # suffix and diagnostics.  It belongs to the credential process,
            # but remains a read and must not enter write-receipt handling.
            return response(read(parts, params, principal))
        if consumer_read:
            return response(consumer(payload, principal, request_id))
        if root == "consumer" and payload.get("operation") in {"pi-export-status", "pi-business-status", "pi-business-options"}:
            # This live observation belongs to the AI writer, like the Pi
            # session it observes. Keep the writer/authority/principal gates
            # above, but never cache a status snapshot in a write receipt.
            # The central tool executor retains its normal execution audits.
            return response(consumer(payload, principal, request_id))
        if not writer:
            return response(read(parts, params, principal))
        if root == "knowledge-base" and request.method == "POST":
            from . import knowledge_rag
            fields(params, set())
            raw_action = payload.get("action")
            action = "ingest" if raw_action is None or raw_action == "" else raw_action
            if not isinstance(action, str):
                raise AiError("不支持的产品知识库操作", "invalid_request", 400)
            if action == "search":
                # Pure read-only retrieval: keep outside write() so it never acquires
                # AiDataRevision lock, increments revision, or creates write receipts/audits.
                return response(knowledge_rag.handle_post(payload, principal))
            if action in {"ingest", "reindex"}:
                # Gate admin permission before creating any external AiWriteReceipt;
                # deterministic AiError inside handler is converged to a completed receipt
                # so no processing/stale_manual_review receipt can leak on 400/403/404/413.
                current_principal(principal, write=True, admin=True)
                return write(
                    request,
                    principal,
                    lambda: mutate_knowledge_base(payload, principal),
                    external=True,
                )
        if root == "workflow-runs" and len(parts) == 5 and parts[2] == "nodes" and parts[4] == "review":
            from .business_screening_readiness import report_for as screening_report_for
            from .business_promotion_readiness import report_for as promotion_report_for
            candidate = workflows.get(parts[1],principal,True)
            if (screening_report_for(candidate) is not None
                    or promotion_report_for(candidate) is not None):
                return write(request, principal,
                    lambda commit: workflows.review(parts[1],parts[3],payload,principal,commit=commit),
                    external=True, commit_in_handler=True)
        external = (
            root == "channels"
            and payload.get("action") in {"send", "test"}
            or root == "models"
            and payload.get("action") == "test"
            or root == "consumer"
            or root == "browser-settings"
        )
        if root == "action-drafts":
            from . import action_drafts
            # A confirm calls other services: a surrounding transaction would roll the
            # stored outcome back and let the same draft run a second time.
            # Some creations read another service first: not under the write lock either.
            external = payload.get("action") == "confirm" or (
                (payload.get("action") or "create") == "create" and action_drafts.reads_before_saving(payload))
        if payload.get("action") == "test" and (parts == ["space", "profiles"]
                or parts == ["models"] and payload.get("testMode") == "structured_output"):
            fields(params, set())
            key = payload.get("clientRequestId")
            if request.method != "POST" or not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", key):
                raise AiError("模型能力测试请求标识无效")
            binding = "\n".join((request.path, principal.email.lower(), key))
            if request_id != "w10-probe-" + hashlib.sha256(binding.encode()).hexdigest():
                raise AiError("模型能力测试请求标识绑定无效", "conflict", 409)
            return write(request, principal,
                         lambda: mutate_model_probe(parts, params, payload, principal, request_id), external=True)
        return write(
            request,
            principal,
            lambda: mutate(
                parts, params, payload, principal, request_id, request.method
            ),
            external=external,
            audit_only=root in {"artifacts", "consumer"},
        )
    except (AiError, PrincipalEnvelopeError) as error:
        return JsonResponse(
            {"error": str(error), "code": error.code},
            status=error.status,
            headers={"Cache-Control": "no-store"},
        )
    # ValueError 单独成层，因为它在这个 try 块里有已核实的真实客户端来源：少数取数接口
    # 对查询参数直接 int() 而没有就地 try，坏参数会以裸 ValueError 冒到这里，这些本来就
    # 该是 400。不在这里逐一枚举站点：清单会随代码漂移，而且相邻接口里既有裸 int() 也有
    # 自带 try/except 的（prompt_settings.read 就是后者），照清单反推会判错。要定位是哪
    # 一处，看下面这条 warning 带的栈。
    #
    # TypeError / KeyError 不在这一层：客户端字段一律先过 fields()/text()/integer()/
    # choice() 等校验器，它们只抛 AiError（走第一层），所以冒到这里的是内部编程错误，
    # 由下面第三层按 503 + logger.exception 兜底——报成"客户端请求格式错误"会让排障的
    # 人把它当调用方传错而跳过。
    except ValueError:
        # 级别用 warning 而不是 exception：这是调用方输错，不是服务端故障。保留 exc_info
        # 是因为异常消息本身区分不出站点（各处都只是 "invalid literal for int() with
        # base 10: 'abc'"，实测逐字节相同），栈是唯一的定位信息。
        logger.warning(
            "AI dispatch rejected malformed request input", exc_info=True
        )
        return JsonResponse(
            {"error": "AI 请求格式无效", "code": "invalid_request"},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    except Exception:
        logger.exception("Unhandled AI dispatch error")
        return JsonResponse(
            {"error": "AI 服务暂时不可用", "code": "service_unavailable"},
            status=503,
            headers={"Cache-Control": "no-store"},
        )


def read(parts, params, principal):
    root = parts[0]
    if root == "dingtalk-settings":
        fields(params, set())
        return dingtalk_settings.read(principal)
    if root == "customer-service-auto-analysis-settings":
        fields(params, set())
        return customer_service_auto_analysis_settings.read(principal)
    if root == "execution-guardrails":
        from . import execution_guardrails
        fields(params, set())
        return execution_guardrails.read_settings(principal)
    if root == "network-settings":
        from . import pi_network
        fields(params, set())
        return pi_network.read_search_settings(principal)
    if root == "browser-settings":
        from . import pi_browser
        fields(params, set())
        return pi_browser.read_settings(principal)
    if root == "dingtalk-schedules":
        fields(params, set())
        return dingtalk_schedules.listing(principal)
    if root == "dingtalk-delivery-alerts":
        fields(params, set())
        return dingtalk_schedules.delivery_alerts(principal)
    if root == "skill-packages":
        from . import skill_packages
        return skill_packages.handle_get(params, principal)
    if root == "projects":
        from . import projects
        return projects.handle_get(params, principal)
    if root == "action-drafts":
        from . import action_drafts
        return action_drafts.handle_get(params, principal)
    if root == "knowledge-base":
        from . import knowledge_rag
        return knowledge_rag.handle_get(params, principal)
    if root == "models":
        return {
            "items": [
                configuration.model_record(r)
                for r in m.AiModels.objects.only(*configuration.MODEL_ADMIN_COLUMNS).order_by(
                    "-is_default_text_model", "-updated_at"
                )[:100]
            ],
            "principal": {
                "email": principal.email,
                "displayName": principal.display_name,
                "role": principal.role,
                "scope": principal.scope,
            },
        }
    if root == "model-costs":
        fields(params, {"days"})
        from . import model_cost_summary
        raw_days = params.get("days")
        if raw_days is None or raw_days == "":
            days = 7
        else:
            if not isinstance(raw_days, str) or not raw_days.isdigit():
                raise AiError("days 必须为 1–30 的整数")
            days = int(raw_days)
            if not 1 <= days <= 30:
                raise AiError("days 必须在 1–30 之间")
        return model_cost_summary.summary(principal, days=days)
    if root == "channels":
        return {
            "items": [
                channels.mapping(r)
                for r in m.AiChannels.objects.order_by("-updated_at")[:100]
            ]
        }
    if root == "conversations":
        return chat.listing(params, principal)
    if root == "mentions":
        from . import mentions
        return mentions.search_mentions(principal, params)
    if root == "evidence" and len(parts) == 2:
        from . import evidence
        return evidence.get_message_evidence(principal, parts[1], params)
    if root == "chat-feedback":
        from . import sentence_feedback
        return sentence_feedback.list_feedback(params, principal)
    if root == "chat":
        return chat.messages(params, principal)
    if root == "memories":
        return (
            memory.listing(params, principal)
            if len(parts) == 1
            else {"item": memory.mapping(memory.get(parts[1], principal))}
        )
    if root == "sandbox":
        return sandbox.history(params, principal)
    if root in {"agent-jobs", "workflow-runs"}:
        return (
            workflows.listing(params, principal, root == "workflow-runs")
            if len(parts) == 1
            else {
                "item": workflows.mapping(
                    workflows.get(parts[1], principal, root == "workflow-runs")
                )
            }
        )
    if root == "space":
        section = parts[1]
        if section == "meta":
            return space.meta(principal)
        if section == "references":
            from . import space_references
            return space_references.list_reference_images(params, principal)
        if section == "profiles":
            return {
                "items": [
                    configuration.profile_record(r)
                    for r in m.AiSpaceModelProfiles.objects.only(*configuration.IMAGE_PROFILE_ADMIN_COLUMNS).order_by("-updated_at")[
                        :100
                    ]
                ]
            }
        if section == "templates":
            return {
                "items": [
                    space.template_record(r)
                    for r in m.AiSpaceTemplates.objects.order_by(
                        "scene", "-is_default"
                    )[:100]
                ]
            }
        if section == "jobs":
            return (
                space.listing(params, principal)
                if len(parts) == 2
                else {
                    "item": space.job_record(
                        space.get_job(parts[2], principal), principal
                    )
                }
            )
        if section == "assets":
            if len(parts) == 4 and parts[3] == "content":
                return space.download(parts[2], principal)
            return space.listing(params, principal, assets=True)
    raise AiError("AI 接口不存在", "not_found", 404)


def mutate_model_probe(parts, params, payload, principal, request_id):
    from .capability_probes import probe_outcome_known

    try:
        return mutate(parts, params, payload, principal, request_id, "POST")
    except AiError as error:
        if not probe_outcome_known(error):
            raise
        return {"error": str(error), "code": error.code}, error.status


_KB_ALLOWED_ERROR_STATUSES = {400, 401, 403, 404, 409, 413, 422, 429, 503}


def mutate_knowledge_base(payload, principal):
    """Run external knowledge-base ingest/reindex outside AiDataRevision lock while
    converging any error into a completed receipt response so no processing receipt leaks.
    """
    from . import knowledge_rag

    try:
        return knowledge_rag.handle_post(payload, principal), 200
    except AiError as error:
        status = error.status if error.status in _KB_ALLOWED_ERROR_STATUSES else 503
        return {"error": str(error), "code": error.code}, status
    except Exception:
        logger.exception("knowledge_base mutation failed")
        return {"error": "知识库写入未完成，请检查文件格式后重试", "code": "service_unavailable"}, 503


def mutate(parts, params, payload, principal, request_id, method):
    root = parts[0]
    if root == "dingtalk-settings":
        fields(params, set())
        return dingtalk_settings.save(payload, principal), 200
    if root == "customer-service-auto-analysis-settings":
        fields(params, set())
        return customer_service_auto_analysis_settings.save(payload, principal), 200
    if root == "execution-guardrails":
        from . import execution_guardrails
        fields(params, set())
        return execution_guardrails.save_settings(payload, principal, request_id=request_id), 200
    if root == "network-settings":
        from . import pi_network
        fields(params, set())
        return pi_network.save_search_settings(payload, principal), 200
    if root == "browser-settings":
        from . import pi_browser
        fields(params, set())
        return pi_browser.update_settings(payload, principal, request_id, method)
    if root == "dingtalk-schedules":
        fields(params, set())
        return (dingtalk_schedules.run_now(payload, principal) if parts[1:] == ["run"] else dingtalk_schedules.save(payload, principal)), 200
    if root == "skill-packages":
        from . import skill_packages
        if method == "DELETE":
            return skill_packages.handle_delete(params, principal), 200
        return skill_packages.handle_post(payload, principal), 200
    if root == "projects":
        from . import projects
        if method == "DELETE":
            return projects.handle_delete(params, principal), 200
        if method == "PATCH":
            return projects.handle_patch(payload, principal), 200
        return projects.handle_post(payload, principal), 200
    if root == "action-drafts":
        from . import action_drafts
        if action_drafts.is_browser_confirm(payload):
            fields(params, set())
            return action_drafts.confirm_browser(payload, principal, request_id)
        return action_drafts.handle_post(payload, principal), 200
    if root == "knowledge-base":
        from . import knowledge_rag
        if method == "DELETE":
            return knowledge_rag.handle_delete(params, principal), 200
        return knowledge_rag.handle_post(payload, principal), 200
    if root == "models":
        if method == "DELETE":
            return configuration.delete_model(params, principal), 200
        if payload.get("action") == "set_default":
            return {"item": configuration.set_default_model(payload, principal)}, 200
        if payload.get("action") == "test":
            mode = payload.get("testMode", "connection")
            required = {"id", "action", "expectedVersion", "clientRequestId"} if mode == "structured_output" else {"id", "action"}
            fields(payload, required | {"testMode"}, required)
            model = configuration.resolve_probe_model(payload["id"])
            if mode == "structured_output":
                cas(model, payload["expectedVersion"])
            from . import capability_probes
            return capability_probes.run(model, principal, request_id, mode), 200
        return {"item": configuration.save_model(payload, principal)}, 200
    if root == "channels":
        if method == "DELETE":
            fields(params, {"id"}, {"id"})
            count, _ = m.AiChannels.objects.filter(id=identifier(params["id"])).delete()
            return {"ok": True, "deleted": count > 0}, 200
        if payload.get("action") in {"test", "send"}:
            return channels.send(payload, principal), 200
        return channels.save(payload, principal), 200
    if root == "conversations":
        if method == "PATCH" and payload.get("action") == "activate":
            from .conversation_workspace import activate
            return activate(payload, principal), 200
        if method == "PATCH" and payload.get("action") == "rename":
            return chat.rename(payload, principal), 200
        if method == "PATCH" and payload.get("action") in {"archive", "unarchive"}:
            return chat.archive(payload, principal), 200
        if method == "PATCH" and payload.get("action") == "rewind":
            return chat.rewind(payload, principal), 200
        if method == "PATCH" and payload.get("action") == "fork":
            return chat.fork(payload, principal), 200
        if method == "PATCH" and payload.get("action") == "compress":
            return chat.compress_context(payload, principal), 200
        if method == "PATCH" and payload.get("action") == "switch_version":
            return chat.switch_version(payload, principal), 200
        if method == "DELETE":
            fields(params, {"id"}, {"id"})
            return chat.delete(params["id"], principal), 200
        return chat.change_model(payload, principal), 200
    if root == "memories":
        if method == "DELETE":
            return memory.archive(parts[1], payload, principal, request_id), 200
        result = memory.save(
            payload, principal, request_id, parts[1] if len(parts) > 1 else None
        )
        return result, 201 if result.get("created") else 200
    if root == "chat-feedback":
        from . import sentence_feedback
        fields(params, set())
        return sentence_feedback.handle_post(payload, principal, request_id), 200
    if root == "chat" and parts[1:] == ["cancel"]:
        fields(params, set())
        return chat.cancel(payload, principal), 200
    if root in {"agent-jobs", "workflow-runs"}:
        if len(parts) == 5 and parts[2] == "nodes" and parts[4] == "review":
            return workflows.review(parts[1], parts[3], payload, principal), 200
        if len(parts) == 3 and parts[2] in {"cancel", "resume"}:
            return workflows.control(
                parts[1], payload, principal, parts[2], root == "workflow-runs"
            ), 200
    if root == "artifacts":
        return chat.csv_download(parts[1], principal, request_id), 200
    if root == "space":
        section = parts[1]
        if section == "profiles":
            if payload.get("action") == "test":
                return space.test_profile(payload, principal, request_id), 200
            return (
                configuration.delete_model(params, principal, image=True)
                if method == "DELETE"
                else {"item": configuration.save_model(payload, principal, image=True)}
            ), 200
        if section == "templates":
            if method == "DELETE":
                fields(params, {"id", "expectedVersion"}, {"id", "expectedVersion"})
                row = m.AiSpaceTemplates.objects.get(id=identifier(params["id"]))
                space.cas(row, int(params["expectedVersion"]))
                if m.AiSpaceJobs.objects.filter(template_id=row.id).exists():
                    raise AiError("模板仍被历史任务引用，可停用", "conflict", 409)
                space.admin_audit(
                    principal,
                    "delete_template",
                    "template",
                    row.id,
                    space.template_record(row),
                    None,
                )
                row.delete()
                return {"ok": True, "deleted": True}, 200
            return space.save_template(payload, principal), 200
        if section == "jobs" and len(parts) == 4 and parts[3] == "cancel":
            fields(payload, set())
            return space.cancel(parts[2], principal), 200
        if section == "assets" and len(parts) == 3:
            fields(payload, {"favorite"}, {"favorite"})
            row = space.get_asset(parts[2], principal)
            value = space.boolean(payload["favorite"], "favorite")
            if value:
                m.AiSpaceAssetFavorites.objects.get_or_create(
                    asset_id=row.id, actor_email=principal.email.lower()
                )
            else:
                m.AiSpaceAssetFavorites.objects.filter(
                    asset_id=row.id, actor_email=principal.email.lower()
                ).delete()
            return {"item": space.asset_record(row, principal)}, 200
    if root == "consumer":
        if payload.get("operation") == "chat-attachment-inspect":
            try:
                return consumer(payload, principal, request_id), 200
            except AiError as err:
                err_status = (
                    err.status
                    if err.status in _KB_ALLOWED_ERROR_STATUSES
                    else (400 if isinstance(err.status, int) and 400 <= err.status < 500 else 503)
                )
                return {"error": str(err), "code": err.code}, err_status
            except Exception:
                logger.exception("chat-attachment-inspect consumer failed")
                return {"error": "附件深读暂不可用，请稍后重试", "code": "service_unavailable"}, 503
        return consumer(payload, principal, request_id), 200
    raise AiError("AI 接口不存在", "not_found", 404)


def consumer(payload, principal, request_id):
    operation = payload.get("operation")
    if operation == "pi-native-tool":
        from . import pi_native
        return pi_native.consumer(payload, principal)
    if operation in {"pi-business-prepare", "pi-business-status", "pi-business-options"}:
        from . import pi_business
        return pi_business.consumer(operation, {key: value for key, value in payload.items() if key != "operation"}, principal)
    if operation in {"pi-export-start", "pi-export-status"}:
        from . import pi_exports
        return pi_exports.consumer(payload, principal, request_id)
    if operation == "pandas-analysis":
        from .pandas_sandbox import run
        return run(payload, principal, request_id)
    if operation == "chat-attachment-inspect":
        from . import chat_attachments
        return chat_attachments.inspect_attachment(payload, principal, request_id)
    if operation == "skill-reference-read":
        from . import skill_packages
        reader = getattr(skill_packages, "read_skill_reference", None)
        if reader is None:
            raise AiError("技能按需读取尚未启用", "not_found", 404)
        return reader(payload, principal)
    if operation == "tool-audit":
        fields(payload, {"operation", "entry"}, {"operation", "entry"})
        entry = payload["entry"]
        fields(
            entry,
            {
                "requestId",
                "invocationId",
                "providerCallId",
                "actorEmail",
                "actorRole",
                "surface",
                "toolName",
                "arguments",
                "status",
                "durationMs",
                "result",
                "errorCode",
            },
            {
                "requestId",
                "actorEmail",
                "actorRole",
                "surface",
                "toolName",
                "status",
                "durationMs",
            },
        )
        if (
            entry["actorEmail"].lower() != principal.email.lower()
            or entry["actorRole"] != principal.role
        ):
            raise AiError("审计身份不匹配", "access_denied", 403)
        if entry["status"] not in {"started", "succeeded", "failed"}:
            raise AiError("审计状态无效")
        with mutation():
            chat.audit(
                principal,
                entry["requestId"],
                entry["toolName"],
                entry["status"],
                arguments=entry.get("arguments"),
                result=entry.get("result"),
                invocation_id=entry.get("invocationId", ""),
                provider_call_id=entry.get("providerCallId"),
                error_code=entry.get("errorCode"),
                duration=entry["durationMs"],
                surface=entry["surface"],
            )
        return {"ok": True}
    if operation in {"model-runtime", "model-list"}:
        fields(payload, {"operation", "id", "modelType", "allowFallback"})
        if operation == "model-list":
            query = m.AiModels.objects.only(
                *configuration.MODEL_ADMIN_COLUMNS).filter(status="enabled")
            if payload.get("modelType") == "vision":
                query = query.filter(model_type__in=["vision", "image"])
            elif payload.get("modelType") == "text":
                query = query.filter(Q(model_type="text") | Q(model_type="vision", is_default_text_model=1))
            elif payload.get("modelType"):
                query = query.filter(model_type=payload["modelType"])
            return {
                "items": [
                    configuration.model_record(r)
                    for r in query.order_by("-is_default_text_model", "-updated_at")[
                        :100
                    ]
                ]
            }
        if payload.get("id"):
            query = m.AiModels.objects.filter(
                id=identifier(payload["id"]), status="enabled"
            )
            if payload.get("modelType") == "vision":
                query = query.filter(model_type__in=["vision", "image"])
            elif payload.get("modelType") == "text":
                query = query.filter(Q(model_type="text") | Q(model_type="vision", is_default_text_model=1))
            elif payload.get("modelType"):
                query = query.filter(model_type=payload["modelType"])
            model = query.first()
            if not model:
                raise AiError("模型不存在或未启用", "not_found", 404)
        else:
            model = configuration.resolve_model()
        return {
            "model": {
                field.attname: getattr(model, field.attname)
                for field in model._meta.concrete_fields
                if field.attname not in {"created_at", "updated_at", "last_tested_at"}
            }
        }
    if operation == "analysis-reply":
        fields(
            payload,
            {"operation", "modelId", "prompt", "systemPrompt", "surface", "title", "background"},
            {"operation", "prompt", "systemPrompt"},
        )
        if "background" in payload:
            # Scheduling hint only (selects the background execution slots in dispatch()); the
            # signature check there decides whether it is honoured, never this field alone.
            boolean(payload["background"], "background")
        # The admin switch only governs the Worker's unattended scheduled lane; a human-triggered
        # (non-background) analysis-reply from the customer-service pages always proceeds.
        if payload.get("background") is True and payload.get("surface") == "customer_service_ai":
            if not customer_service_auto_analysis_settings.enabled_for_background():
                raise AiError("客服自动分析已被管理员关闭", "conflict", 409)
        model = configuration.resolve_model(payload.get("modelId"))
        prompt = configuration.text(payload["prompt"], "prompt", 48000)
        system = configuration.text(payload["systemPrompt"], "systemPrompt", 16000)
        with mutation(principal):
            chat.dispatch_budget(principal.email.lower(), model.id)
            chat.audit(
                principal,
                request_id,
                "configured_analysis",
                "started",
                arguments={"modelId": model.id, "promptDigest": digest(prompt)},
            )
        started_at = time.monotonic()
        try:
            # Streaming keeps the connection busy while the model reasons; a silent non-streaming
            # call can be dropped by middleboxes long before the model answers.
            result = provider.turn(model, [{"role": "user", "content": prompt}], system, [], on_text=lambda _content: None)
        except Exception as error:
            # started has no other closing row; record the failure (never counted by dispatch_budget,
            # which only counts status="started").
            try:
                with mutation(principal):
                    chat.audit(
                        principal,
                        request_id,
                        "configured_analysis",
                        "failed",
                        error_code=str(getattr(error, "code", "") or "internal_error")[:80],
                        duration=int((time.monotonic() - started_at) * 1000),
                    )
            except Exception:
                logger.warning("configured_analysis failure audit was not written", exc_info=True)
            raise
        reply = configuration.text(result["text"], "模型回复", 48000)
        response_payload = {"reply": reply}
        with mutation(principal):
            chat.audit(
                principal,
                request_id,
                "configured_analysis",
                "succeeded",
                result={"replyDigest": digest(reply)},
            )
            if payload.get("title"):
                conv = m.AiConversations.objects.create(
                    id=uid("ai-conversation"),
                    title=configuration.text(payload["title"], "title", 120),
                    model_id=model.id,
                    created_by=principal.email.lower(),
                )
                m.AiConversationScopes.objects.create(
                    conversation_id=conv.id, scope_json=canonical(principal.scope)
                )
                chat.append(conv.id, "user", prompt)
                chat.append(conv.id, "assistant", reply)
                response_payload["conversationId"] = conv.id
        return response_payload
    if operation == "analysis-plan":
        fields(payload, {"operation", "input"}, {"operation", "input"})
        return sandbox.run(payload["input"], principal, request_id)
    if operation in {"datasets-describe", "datasets-query"}:
        return datasets.consumer(payload, principal, request_id)
    if operation == "memory-recall":
        fields(payload, {"operation", "query", "singleShopRestricted"},
               {"operation", "query"})
        # Only the signed Pi gateway path sets this: pi_selection derives it
        # from the operation's own selection, never from model input.
        restricted = payload.get("singleShopRestricted", False)
        if type(restricted) is not bool:
            raise AiError("单店限制标记无效")
        return memory.recall(
            configuration.text(payload["query"], "query", 200), principal,
            single_shop=restricted,
        )
    if operation == "analysis-describe":
        fields(payload, {"operation"}, {"operation"})
        return sandbox.describe()
    if operation == "knowledge":
        from .knowledge_rag_models import DOC_KINDS

        fields(
            payload,
            {
                "operation",
                "query",
                "limit",
                "category",
                "brand",
                "product_code",
                "sku_id",
                "doc_kind",
                "productCode",
                "skuId",
                "docKind",
            },
        )
        category = (
            text(payload["category"], "category", 100, empty=True)
            if "category" in payload
            else ""
        )
        brand = (
            text(payload["brand"], "brand", 100, empty=True)
            if "brand" in payload
            else ""
        )
        product_code_primary = (
            text(payload["product_code"], "product_code", 120, empty=True)
            if "product_code" in payload
            else ""
        )
        product_code_alias = (
            text(payload["productCode"], "productCode", 120, empty=True)
            if "productCode" in payload
            else ""
        )
        product_code = product_code_primary or product_code_alias
        sku_id_primary = (
            text(payload["sku_id"], "sku_id", 120, empty=True)
            if "sku_id" in payload
            else ""
        )
        sku_id_alias = (
            text(payload["skuId"], "skuId", 120, empty=True)
            if "skuId" in payload
            else ""
        )
        sku_id = sku_id_primary or sku_id_alias
        doc_kind_primary = (
            text(payload["doc_kind"], "doc_kind", 40, empty=True)
            if "doc_kind" in payload
            else ""
        )
        doc_kind_alias = (
            text(payload["docKind"], "docKind", 40, empty=True)
            if "docKind" in payload
            else ""
        )
        doc_kind_raw = doc_kind_primary or doc_kind_alias
        doc_kind = choice(doc_kind_raw, list(DOC_KINDS), "doc_kind") if doc_kind_raw else ""
        return knowledge.search(
            payload.get("query"),
            principal,
            payload.get("limit", 4),
            category=category,
            brand=brand,
            product_code=product_code,
            sku_id=sku_id,
            doc_kind=doc_kind,
        )
    raise AiError("AI consumer 操作不在白名单")


# analysis-reply is a single blocking model call over up to 40,000 prompt characters. Successful
# batches take 1-1.5 minutes and slower ones used to hit the generic 120 s budget and return 503
# provider_timeout with only a "started" audit row. Kept below the writer's 320 s channel-timeout
# and the Worker's 250 s fetch timeout (lib/django/ai-service.ts).
ANALYSIS_REPLY_BUDGET_SECONDS = 240

# Background (scheduled, Worker-originated) analysis-reply calls get their own slots so that a
# backlog run can neither starve nor be starved by human requests. Only a request whose internal
# signature verifies may claim them (see _background_request).
BACKGROUND_ANALYSIS_SLOTS = 3
PI_GATEWAY_SLOTS = 6
PI_GATEWAY_ACQUIRE_TIMEOUT_SECONDS = 2.0
_primary_slots = BoundedSemaphore(2)
_pi_gateway_slots = BoundedSemaphore(PI_GATEWAY_SLOTS)
_consumer_slots = BoundedSemaphore(2)
_background_slots = BoundedSemaphore(BACKGROUND_ANALYSIS_SLOTS)
_dataset_slots = BoundedSemaphore(2)

_LIGHTWEIGHT_WRITE_ROOTS = frozenset({
    "conversations",
    "chat-feedback",
    "memories",
    "codex-guidance",
    "prompt-settings",
    "network-settings",
    "browser-settings",
    "dingtalk-settings",
    "dingtalk-schedules",
    "customer-service-auto-analysis-settings",
    "execution-guardrails",
    "report-library",
    "skill-packages",
    "projects",
    "action-drafts",
    "knowledge-base",
})


def _is_lightweight_write(request, path):
    root = path.split("/", 1)[0]
    if root in _LIGHTWEIGHT_WRITE_ROOTS:
        return True
    if path.startswith("space/") and not path.startswith("space/jobs"):
        if path == "space/profiles" and request.method != "DELETE":
            try:
                if body(request).get("action") == "test":
                    return False
            except AiError:
                return False
        return True
    if path.startswith("pi/") and path != "pi/gateway" and not path.endswith("/skill-candidates/distill"):
        return True
    if root in {"models", "channels"}:
        if request.method == "DELETE":
            return True
        try:
            payload = body(request)
        except AiError:
            return False
        return payload.get("action") not in {"test", "send"}
    return False


def _background_request(request, payload):
    """True only for a Worker-signed analysis-reply that asks for the background slots.

    The marker lives in the signed body (the signature covers its SHA-256), so a caller that cannot
    sign cannot set it; an unsigned or mismatching request falls back to the interactive consumer
    slots and is then rejected by _dispatch's own verification. A restricted-scope principal is
    never background.
    """
    if payload.get("background") is not True:
        return False
    try:
        principal = verify_principal(request)
    except PrincipalEnvelopeError:
        return False
    return principal.scope is None and principal.role in {"operator", "admin"}


def dispatch(request, path=""):
    # Writer threads: blocking primary requests (2) + their nested consumers (2) + dataset
    # queries (2) + background analysis-reply calls (BACKGROUND_ANALYSIS_SLOTS) each hold one
    # thread for the whole model call. The thread count in tools/django-ai.ps1 must exceed that
    # sum by a few threads left for tool audits and cancellation.
    gate = None
    gate_timeout = None
    analysis_reply_request = False
    dataset_request = path == "datasets" or path.startswith("datasets/")
    # The scheduler's once-per-tick switch read is a single-row SELECT; keep it out of the
    # model-call slots so a busy writer does not turn it into a 429 (treated as OFF).
    if request.method != "GET" and not path.endswith("/cancel") and path != "customer-service-auto-analysis-switch":
        if path == "consumer":
            try:
                payload = body(request)
                operation = payload.get("operation")
            except AiError:
                payload, operation = {}, None
            dataset_request = operation in {"datasets-describe", "datasets-query"}
            analysis_reply_request = operation == "analysis-reply"
            if operation == "analysis-reply" and _background_request(request, payload):
                gate = _background_slots
            elif operation in {"analysis-reply", "analysis-plan", "pandas-analysis", "chat-attachment-inspect"}:
                gate = _consumer_slots
        elif path == "pi/gateway":
            gate = _pi_gateway_slots
            gate_timeout = PI_GATEWAY_ACQUIRE_TIMEOUT_SECONDS
        elif not _is_lightweight_write(request, path):
            gate = _primary_slots
    if dataset_request:
        gate = _dataset_slots
        gate_timeout = None
    acquired = (
        gate.acquire(timeout=gate_timeout)
        if gate and gate_timeout is not None
        else gate.acquire(blocking=False)
        if gate
        else True
    )
    if gate and not acquired:
        return JsonResponse(
            {"error": "AI 执行繁忙，请稍后重试", "code": "rate_limited"},
            status=429,
            headers={"Cache-Control": "no-store"},
        )
    try:
        if path == "pi/gateway":
            # Each provider round has the selected model's own long deadline;
            # the legacy 120-second route budget does not govern Pi.
            return _dispatch(request, path)
        with transport.request_budget(
            28 if dataset_request else None if path == "chat" else 610 if path == "models" else 195 if path == "scheduler" else ANALYSIS_REPLY_BUDGET_SECONDS if analysis_reply_request else 120
        ):
            result = _dispatch(request, path)
        if result.status_code < 400:
            result["X-AI-Revision"] = revision()
        if getattr(result, "ai_stream", None) is not None and gate:
            # Transfer the existing permit to the producer. Returning headers or
            # closing the browser must not admit extra concurrent provider calls.
            result.ai_stream.release = gate.release
            gate = None
        return result
    finally:
        if gate:
            gate.release()
