"""Connector/readiness disclosure. No secrets, implicit identity or enablement."""
import json
from .policy import current_principal

EXECUTION_ENABLED = False


def _persist_blocked_run(run_id: str, error_code: str, message: str) -> None:
    if not run_id:
        return
    from django.utils import timezone
    from .policy import canonical, identifier, mutation
    from .task_models import TaskRun
    now = timezone.now()
    with mutation():
        run = TaskRun.objects.select_for_update().filter(pk=identifier(run_id)).first()
        if run is None or run.operation_id or run.execution_ref:
            return
        if run.status in {"succeeded", "failed", "unknown", "canceled", "expired", "missed"}:
            return
        try:
            evidence = json.loads(run.evidence_json or "{}")
        except ValueError:
            evidence = {}
        if not isinstance(evidence, dict):
            evidence = {}
        evidence.update({
            "reason": error_code,
            "blockedMessage": str(message)[:300],
            "blockedAt": now.isoformat(),
        })
        run.status = "canceled"
        run.error_code = error_code
        run.evidence_json = canonical(evidence)
        run.version += 1
        run.updated_at = now
        run.save(update_fields=["status", "error_code", "evidence_json", "version", "updated_at"])


def guard_execution(
    principal,
    *,
    action_kind: str = "unified_task_run",
    payload=None,
    operation_id: str = "",
    task_id: str = "",
    run_id: str = "",
    request_id: str = "",
):
    """Step 6-1: Unified task executor pre-dispatch safety gate.

    Always runs Step 6-2 guardrails (emergency stop -> per-turn limit -> daily quota)
    before checking `EXECUTION_ENABLED` (default False), and persists blocked status on
    `TaskRun` rather than pretending execution succeeded.
    """
    from . import execution_guardrails
    from .policy import AiError
    try:
        guard_res = execution_guardrails.guard_automated_action(
            action_kind,
            payload if isinstance(payload, dict) else {},
            principal=principal,
            operation_id=operation_id,
            request_id=request_id or f"task-guard-{task_id or 'unknown'}",
            source="unified_task_executor",
        )
    except AiError as err:
        _persist_blocked_run(run_id, err.code, str(err))
        raise
    if not EXECUTION_ENABLED:
        err = AiError("统一任务执行器默认关闭，尚未启用", "task_executor_not_adopted", 409)
        err.pre_dispatch = True
        raise err
    return guard_res


def listing(principal, params=None):
    current_principal(principal, admin=True)
    from . import execution_guardrails
    from .policy import AiError, fields, digest
    params = params or {}
    fields(params, {"draftOptions"})
    if "draftOptions" in params and params["draftOptions"] != "1":
        raise AiError("draftOptions 仅接受 1")
    result = {"items": [
        {"id": "dingtalk", "status": "existing_channel_not_bound_to_unified_tasks",
         "capabilities": ["verified_message_ingress", "approved_group_delivery", "self_person_delivery"],
         "identityBindingRequired": True, "credentialLocation": "trusted_server_only"},
        {"id": "netshop", "status": "existing_single_shop_readers",
         "capabilities": ["single_shop_authorized_read"], "automaticDependencyAdapterReady": False},
        {"id": "wechat", "status": "awaiting_account_type_and_api_permission", "capabilities": []}],
        "executionEnabled": EXECUTION_ENABLED,
        "guardrails": execution_guardrails.public_summary()}
    if params.get("draftOptions") == "1":
        from . import models as m, report_library, pi_service
        library = report_library.snapshot()
        methods = [{"id": v["id"], "name": v["name"], "kind": "library_guidance", "version": library["version"], "digest": digest(v)}
            for v in library["config"]["skills"] if v["enabled"] and library["version"] >= 1]
        methods += [{"id": v["id"], "name": v["name"], "kind": "bundled", "version": v["version"], "digest": v["sha256"]}
            for v in pi_service.skills() if v["status"] == "available"]
        result["draftOptions"] = {"models": [{"id": v.id, "name": v.name, "version": v.version}
            for v in m.AiModels.objects.only("id", "name", "version", "status", "model_type").filter(status="enabled", model_type__in=["text", "vision"]).order_by("id")[:100]],
            "methods": methods, "firstScenario": {"platform": "京东", "shop": "志高商用设备旗舰店"},
            "productionExecutionEnabled": False}
    return result


def readiness(row, principal):
    from .task_definitions import revision_for, normalize
    from .task_models import TaskGrant
    from . import configuration
    from django.utils import timezone
    current_principal(principal, admin=True)
    revision = revision_for(row)
    spec = json.loads(revision.spec_json)
    blockers = []
    try:
        normalize(spec, principal)
        model = configuration.resolve_model(spec["modelId"])
        if model.version != spec["modelVersion"]:
            blockers.append("model_version_changed")
    except Exception as error:
        from .policy import AiError
        if not isinstance(error, AiError):
            raise
        blockers.append(error.code)
    if not TaskGrant.objects.filter(revision=revision, owner_email=row.owner_email,
            revoked_at__isnull=True, expires_at__gt=timezone.now()).exists():
        blockers.append("long_term_authorization_missing")
    if spec["skill"]["kind"] == "library_guidance":
        blockers.append("library_guidance_is_not_pi_runtime_skill")
    blockers.extend(["unified_pi_executor_not_adopted", "recurring_cost_authorization_not_bound"])
    if spec["trigger"]["kind"] != "time":
        blockers.append("trusted_trigger_adapter_not_bound")
    if spec["dataDependencies"]:
        blockers.append("trusted_dependency_reader_not_bound")
    if spec["deliveryTargets"]:
        blockers.append("principal_and_delivery_binding_not_bound")
    return {"ready": False, "blockers": list(dict.fromkeys(blockers)),
            "saveDoesNotEnable": True, "legacyOwnershipChanged": False}
