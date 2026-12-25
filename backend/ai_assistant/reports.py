"""Reports bind immutable templates to the existing durable, reviewed DAG."""
import json
from datetime import date
from django.utils import timezone
from . import models as m, report_library as library, workflows
from .configuration import resolve_model
from .policy import AiError, authorize_owner, canonical, current_principal, digest, fields, identifier, mutation, owned, page, text, uid


_ALIAS_STATUS = "report_alias"
_ALIAS_PATH = "/internal/ai/report-create-alias/v1"
_DELETED_REPORT_PREFIX = "deleted:report:"
_ACTIVE_REPORT_STATUSES = {"queued", "running", "waiting_review"}


def deleted_report_ids():
    prefix_len = len(_DELETED_REPORT_PREFIX)
    return {
        entity_id[prefix_len:]
        for entity_id in m.AiExecutionGuidance.objects.filter(
            entity_id__startswith=_DELETED_REPORT_PREFIX
        ).values_list("entity_id", flat=True)
    }


def _is_report_deleted(report_id):
    return m.AiExecutionGuidance.objects.filter(pk=f"{_DELETED_REPORT_PREFIX}{report_id}").exists()


def run_snapshot(row):
    return json.loads(row.snapshot_json)


def mapping(row):
    data = run_snapshot(row)
    flow = row.workflow
    return {"id": row.id, "name": data["pipeline"]["name"], "createdAt": row.created_at.isoformat(),
            "status": flow.status, "dryRun": bool(flow.dry_run), "workflowId": flow.id,
            "modelId": flow.model_id, "modelVersion": flow.model_version,
            "selectedModelId": data.get("modelId"),
            # Requested only -- the model actually dispatched for may differ
            # (workflows.report_effective_model re-validates against it at
            # dispatch time); no separate "effective" value is persisted
            # anywhere today, so this is not claimed to be one.
            "thinkingLevel": data.get("executionOptions", {}).get("thinkingLevel"),
            "version": data["libraryVersion"], "scope": data["scope"], "template": data["template"]["name"],
            "format": data["template"]["format"], "skills": [s["name"] for s in data["skills"]]}


def get(report_id, principal):
    current_principal(principal)
    rid = identifier(report_id)
    if _is_report_deleted(rid):
        raise AiError("报告不存在", "not_found", 404)
    row = m.AiReportRun.objects.select_related("workflow").filter(pk=rid).first()
    if not row:
        raise AiError("报告不存在", "not_found", 404)
    authorize_owner(row, principal)
    authorize_owner(row.workflow, principal)
    return row


def listing(params, principal):
    fields(params, {"page", "pageSize"})
    qs = owned(m.AiReportRun.objects.select_related("workflow").all(), principal)
    deleted = deleted_report_ids()
    if deleted:
        qs = qs.exclude(id__in=deleted)
    return page(qs.order_by("-created_at", "id"), params, mapper=mapping)


def delete(report_id, principal):
    current_principal(principal, admin=True, write=True)
    rid = identifier(report_id)
    row = m.AiReportRun.objects.select_related("workflow").filter(pk=rid).first()
    if not row:
        raise AiError("报告不存在", "not_found", 404)
    authorize_owner(row, principal)
    authorize_owner(row.workflow, principal)
    if _is_report_deleted(row.id):
        return {"deleted": True, "id": row.id}
    if row.workflow.status in _ACTIVE_REPORT_STATUSES:
        raise AiError("运行中或待人工复核的报告不能删除，请先取消任务或完成复核后再删除", "conflict", 409)
    with mutation(principal):
        current_principal(principal, admin=True, write=True)
        live = m.AiReportRun.objects.select_related("workflow").filter(pk=row.id).first()
        if not live:
            raise AiError("报告不存在", "not_found", 404)
        authorize_owner(live, principal)
        authorize_owner(live.workflow, principal)
        if live.workflow.status in _ACTIVE_REPORT_STATUSES:
            raise AiError("运行中或待人工复核的报告不能删除，请先取消任务或完成复核后再删除", "conflict", 409)
        m.AiExecutionGuidance.objects.get_or_create(
            entity_id=f"{_DELETED_REPORT_PREFIX}{live.id}",
            defaults={
                "snapshot_json": canonical({
                    "deleted": True,
                    "kind": "report",
                    "targetId": live.id,
                    "ownerEmail": live.owner_email,
                    "actorEmail": principal.email.lower(),
                    "status": live.workflow.status,
                    "deletedAt": timezone.now().isoformat(),
                })
            },
        )
    return {"deleted": True, "id": row.id}


def scope(value):
    fields(value, {"platform", "shop", "startDate", "endDate"}, {"platform", "shop", "startDate", "endDate"})
    result = {k: text(value[k], k, 100 if k in {"shop", "platform"} else 10) for k in value}
    try:
        start, end = date.fromisoformat(result["startDate"]), date.fromisoformat(result["endDate"])
    except ValueError as error:
        raise AiError("日期格式无效") from error
    if start.isoformat() != result["startDate"] or end.isoformat() != result["endDate"] or not 0 <= (end-start).days <= 92:
        raise AiError("报告日期需为连续1–93天")
    return result


def create(body, principal):
    current_principal(principal, admin=True, write=True)
    required = {"clientRequestId", "pipelineId", "expectedVersion", "scope", "dryRun"}
    fields(body, required | {"modelId", "thinkingLevel"}, required)
    client = identifier(body["clientRequestId"])
    model_id = identifier(body["modelId"], "modelId") if "modelId" in body else None
    thinking_level = body.get("thinkingLevel") or ""
    if not isinstance(thinking_level, str):
        raise AiError("思考强度无效")
    if type(body["dryRun"]) is not bool or type(body["expectedVersion"]) is not int:
        raise AiError("空跑或版本字段无效")
    filters = scope(body["scope"])
    # thinkingLevel is part of the signed request body like modelId already
    # is, so a clientRequestId retried with a different level is a known
    # conflict (same "请求标识已绑定其他报告" path below), never a silent
    # replay of whatever level the first call happened to request.
    request_digest = digest(body)
    owner = principal.email.lower()
    # "/" puts the key outside the signed HTTP request ID grammar.
    alias_id = "report-alias-v1/" + digest([owner, client])
    alias_identity = {
        "actor_email": owner,
        "principal_digest": digest({"role": principal.role, "scope": principal.scope}),
        "method": "POST", "path": _ALIAS_PATH,
        "query_sha256": digest(""), "body_sha256": request_digest,
    }
    prefetched_catalog = None
    if not body["dryRun"]:
        from . import transport
        prefetched_catalog = transport.catalog(principal, "ai_agent")
    with mutation(principal):
        alias = m.AiWriteReceipt.objects.filter(pk=alias_id).first()
        if alias is not None:
            if alias.status != _ALIAS_STATUS or any(getattr(alias, key) != value for key, value in alias_identity.items()):
                raise AiError("请求标识已绑定其他报告", "conflict", 409)
            target = alias.response_payload
            if not isinstance(target, dict) or set(target) != {"reportId"}:
                raise AiError("报告请求绑定不可用", "service_unavailable", 503)
            return {"item": mapping(get(target["reportId"], principal)), "replayed": True}
        old = m.AiReportRun.objects.select_related("workflow").filter(owner_email=owner, client_request_id=client).first()
        if old:
            authorize_owner(old, principal)
            if old.request_digest != request_digest:
                raise AiError("请求标识已绑定其他报告", "conflict", 409)
            return {"item": mapping(old), "replayed": True}
        version = library.snapshot()
        if version["version"] != body["expectedVersion"]:
            raise AiError("资源库已更新，请刷新后启动", "version_conflict", 409)
        config = version["config"]
        pipeline = next((p for p in config["pipelines"] if p["id"] == body["pipelineId"] and p["enabled"]), None)
        if not pipeline:
            raise AiError("流水线未启用", "conflict", 409)
        template = next((t for t in config["templates"] if t["id"] == pipeline["templateId"] and t["enabled"]), None)
        skills = [s for s in config["skills"] if s["id"] in pipeline["skillIds"] and s["enabled"]]
        if not template or len(skills) != len(pipeline["skillIds"]):
            raise AiError("关联模板或技能已停用", "conflict", 409)
        snapshot = {"libraryVersion": version["version"], "libraryDigest": digest(config),
            "template": template, "skills": skills, "pipeline": pipeline, "scope": filters}
        selected_model = resolve_model(model_id) if model_id else None
        if selected_model is not None:
            snapshot["modelId"] = selected_model.id
        if thinking_level:
            # Same supported-level check chat.py's own thinkingLevel path
            # uses (thinking_levels_for_model) -- against the model this
            # report will actually run on (the explicit modelId, or the
            # pipeline/workflow default when none was given), so an
            # unsupported level is rejected here rather than silently
            # dropped or run under the wrong effective model.
            from .pi_native import thinking_levels_for_model
            if thinking_level not in thinking_levels_for_model(selected_model or resolve_model(None)):
                raise AiError("当前模型不支持该思考强度")
            # Not input_json: that field is concatenated verbatim into the
            # model prompt as <task_input> (workflows.py's own per-node
            # frame), so a reserved key there would be prompt content, not
            # settings. snapshot_json is report metadata only (template,
            # skills, pipeline, scope, modelId) -- read back by
            # workflows.report_effective_model, never by the model.
            snapshot["executionOptions"] = {"thinkingLevel": thinking_level}
        snapshot_json = canonical(snapshot)
        if len(snapshot_json.encode()) > 32768:
            raise AiError("本次模板与技能快照超过32 KiB，请精简正文", "payload_too_large", 413)
        active = m.AiReportRun.objects.select_related("workflow").filter(owner_email=owner,
            scope_json=canonical(principal.scope), snapshot_json=snapshot_json,
            workflow__status__in=workflows.ACTIVE, workflow__dry_run=int(body["dryRun"]))
        if selected_model is not None and not body["dryRun"]:
            active = active.filter(workflow__model_id=selected_model.id, workflow__model_version=selected_model.version)
        active = active.first()
        if active:
            # Domain request binding, distinct from the expiring signed HTTP
            # receipt. Persist only the target inside this same mutation.
            m.AiWriteReceipt.objects.create(
                request_id=alias_id, **alias_identity, status=_ALIAS_STATUS,
                response_payload={"reportId": active.id}, completed_at=timezone.now(),
            )
            return {"item": mapping(active), "replayed": True}
        specification = {"sections": [{"title": title, "body": "有依据的文字，包含必要数值及单位"} for title in template["sections"]]}
        graph = {"nodes": [
            {"key": "collect", "type": "agent", "dependsOn": [], "instruction": "为报告核验并获取数据。严格使用workflowInput内的平台、店铺或仓别、起止日期（含首尾日）；先查询覆盖，再查询已授权业务工具，不使用其他范围替代。输出不超过1800字的事实、单位、来源、完整性与缺口；事实不足也如实返回。取数方法：" + template["dataSteps"]},
            {"key": "report", "type": "agent", "dependsOn": ["collect"], "instruction": "根据已取得的事实生成报告，缺失不能补造。仅输出JSON，无代码块；严格使用下列章节名称和顺序，每章body为字符串，合计不超过10000字。结构：" + canonical(specification) + "\n写作要求：" + template["writingRules"]},
            {"key": "review", "type": "human_review", "dependsOn": ["report"], "instruction": "核对报告范围、数据完整性、取数证据与结论。通过后才可导出正式报告及确认通知；拒绝不自动重跑模型。"},
        ]}
        flow_body = {"clientRequestId": "report-"+digest([owner, client]),
            "name": pipeline["name"], "graph": graph, "input": filters, "dryRun": body["dryRun"]}
        if model_id is not None:
            flow_body["modelId"] = model_id
        result = workflows.create(
            flow_body, principal, True,
            skill_ids=pipeline["skillIds"], library_snapshot=version,
            catalog_entries=prefetched_catalog,
        )
        row = m.AiReportRun.objects.create(id=uid("ai-report"), owner_email=owner, scope_json=canonical(principal.scope),
            client_request_id=client, request_digest=request_digest, workflow_id=result["item"]["id"],
            snapshot_json=snapshot_json)
    return {"item": mapping(row), "replayed": False}


def content(row, principal=None):
    if run_snapshot(row).get("schemaVersion") == "business-report-v1":
        from . import business_reports
        return business_reports.content(row, principal)["sections"]
    if row.workflow.dry_run:
        raise AiError("空跑只校验流程，不生成报告", "conflict", 409)
    node = m.AiWorkflowNodeRuns.objects.filter(run_id=row.workflow_id, node_key="report", status="completed").first()
    if not node:
        raise AiError("报告正文尚未完成", "conflict", 409)
    answer = json.loads(node.output_json).get("answer", "")
    if answer.startswith("```json") and answer.endswith("```"):
        answer = answer[7:-3].strip()
    try:
        parsed = json.loads(answer)
    except (ValueError, TypeError) as error:
        raise AiError("模型报告结构不符合模板；保留原结果供复核，不自动重跑", "conflict", 409) from error
    fields(parsed, {"sections"}, {"sections"})
    sections = parsed["sections"]
    expected = run_snapshot(row)["template"]["sections"]
    if not isinstance(sections, list) or len(sections) != len(expected):
        raise AiError("报告章节与模板不一致", "conflict", 409)
    for section, title in zip(sections, expected):
        fields(section, {"title", "body"}, {"title", "body"})
        if section["title"] != title:
            raise AiError("报告章节与模板不一致", "conflict", 409)
        section["body"] = text(section["body"], "报告章节正文", 10000)
    return sections


def detail(report_id, principal):
    row = get(report_id, principal)
    result = {"item": mapping(row), "snapshot": run_snapshot(row), "workflow": workflows.mapping(row.workflow)}
    from .business_screening_runtime_contract import PROFILE as screening_profile
    if result["snapshot"].get("executionProfile") == screening_profile:
        from .business_screening_readiness import preparation_status
        result["screeningPreparation"] = preparation_status(row,principal)
    try:
        if run_snapshot(row).get("schemaVersion") == "business-report-v1":
            from . import business_reports
            result.update(business_reports.content(row, principal))
        else:
            result["sections"] = content(row, principal)
    except AiError as error:
        result["contentError"] = str(error)
    delivery = m.AiReportDelivery.objects.filter(report_id=row.id).first()
    result["delivery"] = {"status": delivery.status, "channelId": delivery.channel_id} if delivery else None
    return result


def evidence(row):
    """Read only this workflow's persisted tool receipts, never execute a query on download."""
    results = m.AiAgentToolResults.objects.filter(tool_dispatch__job__workflow_run_id=row.workflow_id).exclude(tool_dispatch__tool_name__startswith="describe_").select_related("tool_dispatch").order_by("tool_dispatch__reserved_at")[:81]
    output, size = [], 0
    for item in results:
        dispatch = item.tool_dispatch
        if dispatch.tool_name.startswith("describe_"):
            continue
        size += len(item.result_json.encode())
        if size > 1024*1024 or len(output) >= 80:
            raise AiError("取数证据超过导出上限，请缩小后续报告范围；当前结果保留", "payload_too_large", 413)
        output.append({"tool": dispatch.tool_name, "arguments": json.loads(dispatch.arguments_json),
            "digest": item.result_digest, "result": json.loads(item.result_json)})
    return output


def verify_sources(sources):
    successful = [s for s in sources if s["result"].get("ok") is True and s["result"].get("auditStatus") != "unavailable"]
    if not any(s["tool"] == "get_data_freshness" for s in successful):
        raise AiError("缺少成功的数据覆盖检查，不能通过复核或交付正式报告", "conflict", 409)
    if not any(s["tool"] not in {"get_data_freshness"} and not s["tool"].startswith("describe_") for s in successful):
        raise AiError("缺少成功的业务取数证据，不能交付正式报告", "conflict", 409)


def validate_review(workflow_id, principal):
    row = m.AiReportRun.objects.select_related("workflow").filter(workflow_id=workflow_id).first()
    if row:
        authorize_owner(row, principal)
        if run_snapshot(row).get("schemaVersion") == "business-report-v1":
            from . import business_reports
            business_reports.validate_review(row, principal)
            return
        content(row, principal)
        verify_sources(evidence(row))


def download(report_id, params, principal):
    from .report_render import render
    fields(params, {"format", "draft"}, {"format"})
    if params["format"] not in {"html", "xlsx"} or params.get("draft", "false") not in {"true", "false"}:
        raise AiError("导出参数无效")
    row = get(report_id, principal)
    draft = params.get("draft") == "true"
    if not draft and row.workflow.status != "completed":
        raise AiError("正式报告须先通过人工复核", "conflict", 409)
    if run_snapshot(row).get("schemaVersion") == "business-report-v1":
        raise AiError("经营分析的完整文件交付尚未接通，请查看结构化结果", "conflict", 409)
    sections, sources = content(row, principal), evidence(row)
    if not draft:
        verify_sources(sources)
    return render(row.id, run_snapshot(row), sections, sources, params["format"], draft)


def send(report_id, body, principal):
    from . import channels
    current_principal(principal, admin=True, write=True)
    fields(body, {"channelId", "targetDigest"}, {"channelId", "targetDigest"})
    channel_id = identifier(body["channelId"])
    row = get(report_id, principal)
    if row.workflow.status != "completed" or row.workflow.dry_run:
        raise AiError("报告尚未通过复核", "conflict", 409)
    validate_review(row.workflow_id, principal)
    with mutation(principal):
        current_principal(principal, admin=True, write=True)
        if m.AiReportDelivery.objects.filter(report_id=row.id).exists():
            raise AiError("此报告已有投递记录，禁止重复发送或重放未知结果", "conflict", 409)
        channel = m.AiChannels.objects.filter(id=channel_id, status="enabled", send_enabled=1).first()
        if not channel:
            raise AiError("通知渠道不可用", "conflict", 409)
        target_digest = channels.target_digest(channel)
        if body["targetDigest"] != target_digest:
            raise AiError("通知渠道配置已变化，请重新选择后确认", "conflict", 409)
        m.AiReportDelivery.objects.create(report_id=row.id, channel_id=channel_id, channel_digest=target_digest)
    try:
        filters = run_snapshot(row)["scope"]
        notice = f"报告已复核：{run_snapshot(row)['pipeline']['name']}\n{filters['platform']} · {filters['shop']}\n{filters['startDate']} 至 {filters['endDate']}\n报告编号：{row.id}\n请登录智能管理系统 AI流水线查看与下载。"
        channels.send({"id": channel_id, "action": "send", "text": notice}, principal, expected_target_digest=target_digest)
    except Exception:
        with mutation():
            m.AiReportDelivery.objects.filter(report_id=row.id, status="reserved").update(status="unknown")
        raise AiError("通知结果未确认，已保留投递记录，不自动重发", "conflict", 409)
    with mutation(principal):
        m.AiReportDelivery.objects.filter(report_id=row.id, status="reserved").update(status="sent")
    return {"ok": True}
