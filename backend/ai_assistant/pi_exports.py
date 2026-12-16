"""Durable, independently paged data exports for Pi's container workspace.

No pandas or generated Python executes in Django. Resource limits fail closed;
they never turn a prefix, TOP result, or clipped field into a complete export.
"""
import hashlib
import json
import os
import re

from django.utils import timezone
from . import codex_dataset, codex_domain_datasets, codex_sales, datasets, pandas_sandbox, pi_selection, pi_service as service
from .pi_models import PiSession, PiOperation, PiExport, PiExportPage, PiDispatch, PiFile
from .policy import AiError, canonical, digest, fields, identifier, mutation, passive, scope_covers, uid

PI_PAGED = {"pi_netshop_product_daily", "pi_netshop_promotion"}


def pi_page(data, rows, args, expected_total, expected_revision):
    page = data.get("pagination")
    if not isinstance(page, dict):
        raise AiError("Pi 数据来源缺少分页证明")
    p, size, total = (page.get(key) for key in ("page", "pageSize", "total"))
    revision = data.get("sourceRevision")
    if (type(p) is not int or p != args.get("page", 1) or type(size) is not int or size != args.get("limit", 20)
            or not 1 <= size <= 20 or type(total) is not int or total < 0
            or expected_total is not None and total != expected_total
            or len(rows) != max(0, min(size, total-(p-1)*size)) or page.get("returned", len(rows)) != len(rows)
            or not isinstance(revision, str) or not revision or expected_revision is not None and revision != expected_revision
            or data.get("truncatedFields")):
        raise AiError("Pi 来源分页、字段或版本不完整，未声明完整导出")
    more = p*size < total
    if any(type(page.get(key)) is not bool or page[key] != more for key in ("hasMore", "truncated") if key in page):
        raise AiError("Pi 来源分页标记不一致")
    if not any(key in page for key in ("hasMore", "truncated")):
        raise AiError("Pi 来源缺少末页证明")
    for key in ("platform", "shop"):
        if key in args:
            applied = data.get("filtersApplied", {})
            if (key == "platform" and applied.get("platforms") != [args[key]]) or (key == "shop" and applied.get("shop") != args[key]):
                raise AiError("Pi 来源筛选证明与本轮店铺不一致", "access_denied", 403)
    return more, total, revision


def verify_actor(operation, principal, *, current=None):
    if operation.kind != "prompt" or operation.session.owner_email != principal.email.lower():
        raise AiError("交接任务不存在", "not_found", 404)
    current = current or service.principal_for_work(operation)
    selection = pi_selection.normalize(pi_selection.for_operation(operation), current)
    if (current.role not in ("analyst", "operator", "admin") or current.role != principal.role
            or current.email.lower() != principal.email.lower() or not scope_covers(principal.scope, operation.scope_json)
            or operation.session.selection_json != canonical(selection)
            or operation.session.scope_json != operation.scope_json
            or operation.session.actor_role != operation.actor_role
            or json.loads(operation.payload_json).get("engine") != "codex"
            or not pi_selection.codex_datasets_enabled()):
        raise AiError("数据集查询身份或店铺范围已失效", "access_denied", 403)
    return current


def export_record(row, *, reference=False, compare=None):
    result = {"id": row.id, "exportId": row.id, "status": row.status, "progress": json.loads(row.progress_json),
        "manifest": json.loads(row.manifest_json), "errorCode": row.error_code}
    if row.file_id:
        file = PiFile.objects.defer("payload").get(pk=row.file_id)
        if reference:
            codex_dataset.receipt(row, file, row.operation)
        result["file"] = service.file_record(file)
        if reference:
            # The verified manifest is already at the top level. Do not
            # expose internal owner metadata to the model or duplicate it.
            result["file"].pop("manifest", None)
    elif reference and row.status == "succeeded":
        raise AiError("交接凭证缺少文件", "conflict", 409)
    if compare:
        other = PiExport.objects.filter(pk=compare, operation=row.operation, status="succeeded").first()
        if not other or not other.file_id or not row.file_id:
            raise AiError("需要同轮两组完整日表", "conflict", 409)
        pair = {}
        for item in (row, other):
            file = PiFile.objects.defer("payload").get(pk=item.file_id)
            m = codex_dataset.receipt(item, file, row.operation)
            codex_dataset.require(m.get("collection") == "daily" and file.size_bytes < 512 * 1024)
            payload = PiFile.objects.filter(pk=file.pk, session=row.operation.session, operation=row.operation,
                session__generation=file.generation, session__scope_json=file.scope_json,
                session__actor_role=row.operation.actor_role, session__active_operation_id=row.operation_id,
                operation__status="running", operation__cancel_requested=False).values_list("payload", flat=True).first()
            codex_dataset.require(payload is not None and len(payload) == file.size_bytes)
            pair[m["dataset"]] = (m, bytes(payload))
        result["reconciliation"] = codex_dataset.reconcile(pair)
    return result


def consumer(payload, principal, request_id):
    if payload.get("surface", "pi_agent") != "pi_agent" or payload.get("operation") not in ("pi-export-start", "pi-export-status"):
        raise AiError("Pi 导出入口无效", "access_denied", 403)
    reference = payload.get("codexReference") is True
    if reference:
        if payload.get("surface") != "pi_agent" or not pi_selection.codex_datasets_enabled():
            raise AiError("数据集交接未启用", "access_denied", 403)
        payload = {k: v for k, v in payload.items() if k != "codexReference"}
        operation = PiOperation.objects.filter(id=identifier(payload.get("operationId"))).first()
        if (not operation or operation.status != "running" or
                json.loads(operation.payload_json).get("engine") != "codex"):
            raise AiError("数据集交接不属于本轮", "access_denied", 403)
        verify_actor(operation, principal)
    if payload.get("operation") == "pi-export-status":
        compare = None
        if reference:
            payload.pop("operationId")
            if "compareExportId" in payload:
                compare = identifier(payload.pop("compareExportId"))
        fields(payload, {"operation", "exportId", "surface"}, {"operation", "exportId"})
        rows = PiExport.objects.filter(id=identifier(payload["exportId"]))
        if reference:
            rows = rows.filter(operation=operation)
        row = rows.select_related("operation").first()
        if not row or reference != (json.loads(row.query_json).get("codexReference") is True):
            raise AiError("Pi 导出不存在", "not_found", 404)
        session = service.get_session(row.operation.session_id, principal)
        if session.status == "frozen" or row.operation.generation != session.generation or not scope_covers(principal.scope, row.operation.scope_json):
            raise AiError("Pi 导出已隔离", "not_found", 404)
        result = export_record(row, reference=reference, compare=compare)
        if reference:
            verify_actor(row.operation, principal)
        return result
    fields(payload, {"operation", "sessionId", "operationId", "dataset", "queryJson", "collection", "columns", "surface"}, {"operation", "dataset", "queryJson"})
    if "operationId" in payload:
        bound_operation = PiOperation.objects.filter(id=identifier(payload["operationId"])).first()
        if not bound_operation:
            raise AiError("Pi 执行操作不存在", "not_found", 404)
        session_id = bound_operation.session_id
        if "sessionId" in payload and payload["sessionId"] != session_id:
            raise AiError("Pi 导出会话绑定不匹配", "access_denied", 403)
    elif "sessionId" in payload:
        session_id = payload["sessionId"]
        bound_operation = None
    else:
        raise AiError("Pi 导出缺少受信执行身份", "access_denied", 403)
    dataset = identifier(payload["dataset"])
    query_raw = payload["queryJson"]
    if not isinstance(query_raw, str) or len(query_raw.encode()) > 16000:
        raise AiError("Pi 导出查询无效")
    try:
        query = json.loads(query_raw)
    except (ValueError, TypeError) as error:
        raise AiError("Pi 导出查询不是 JSON 对象") from error
    passive(query, 16000)
    if not isinstance(query, dict) or set(query) & {"cursor", "textOffset"} or query.get("page", 1) != 1:
        raise AiError("Pi 导出必须从完整范围第一页开始")
    records = dataset in datasets.record_catalog.SPECS
    domain_snapshot = reference and codex_domain_datasets.is_domain_dataset(dataset)
    if not records and not domain_snapshot and dataset not in pandas_sandbox.PAGED_DATASETS and dataset not in PI_PAGED and not (reference and dataset == codex_sales.DATASET):
        raise AiError("来源没有完整分页契约，不能把 TOP 或聚合结果声明为完整导出")
    path = payload.get("collection", "snapshot" if domain_snapshot else ("rows" if records else "items"))
    if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){0,3}", path) or records and path != "rows":
        raise AiError("导出 collection 无效")
    columns = payload.get("columns")
    if columns is not None:
        pandas_sandbox.select_columns([], columns)
    with mutation(principal):
        session = service.get_session(session_id, principal, lock=True)
        op = PiOperation.objects.filter(id=session.active_operation_id, status="running").first()
        if not op or bound_operation is not None and bound_operation.id != op.id:
            raise AiError("Pi 导出必须绑定当前执行操作", "conflict", 409)
        if not reference and json.loads(op.payload_json).get("engine") == "codex":
            raise AiError("Codex 仅允许受控数据集交接", "access_denied", 403)
        current = service.principal_for_work(op)
        if not scope_covers(principal.scope, op.scope_json):
            raise AiError("Pi 导出权限不匹配", "access_denied", 403)
        query = pi_selection.validate_dataset(dataset, query, pi_selection.for_operation(op))
        request = {"dataset": dataset, "query": query, "collection": path, "columns": columns}
        if reference:
            actor = verify_actor(op, principal, current=current)
            request["columns"] = codex_dataset.projection(dataset, path, query, columns)
            # The full shop reader includes the time series, with item fields
            # and availability proofs. Keep the source page within its own cap.
            if domain_snapshot:
                codex_domain_datasets.authorize(actor, pi_selection.for_operation(op))
            elif dataset == codex_sales.DATASET:
                codex_sales.authorize(actor, pi_selection.for_operation(op))
                query.update(window="current", limit=query.get("limit", 20))
            else:
                pi_selection.normalize({k: query.get(k) for k in codex_dataset.KEY}, actor)
                query.update(page=1, limit=1 if path == "daily" else min(query.get("limit", 5), 5))
            request["codexReference"] = True
        binding = digest(request)
        row, _ = PiExport.objects.get_or_create(operation=op, request_digest=binding,
            defaults={"id": uid("pi-export"), "query_json": canonical(request)})
        return export_record(row, reference=reference)


def claim():
    with mutation():
        row = PiExport.objects.select_for_update().filter(status="queued").order_by("created_at", "id").first()
        if row:
            row.status, row.updated_at = "running", timezone.now()
            row.save(update_fields=["status", "updated_at"])
        return row


def _live(row):
    if not PiExport.objects.filter(pk=row.pk, operation_id=row.operation_id, status="running",
            request_digest=row.request_digest, query_json=row.query_json, file__isnull=True).exists():
        raise AiError("导出已停止或原请求已失效", "conflict", 409)


def perform(row):
    # A crashed export only contains read effects. It is marked failed by the
    # worker startup audit; it is never silently restarted with a fresh query.
    op = row.operation
    request = json.loads(row.query_json)
    dataset, query, path = request["dataset"], request["query"], request["collection"]
    reference = request.get("codexReference") is True
    records = dataset in datasets.record_catalog.SPECS
    args, cursors, count, used, pages, total = dict(query), set(), 0, 0, 0, None
    source_identity = None
    expected_revision = None
    first, last = None, None
    try:
        max_rows = int(os.getenv("PI_EXPORT_MAX_ROWS", "100000"))
        max_pages = int(os.getenv("PI_EXPORT_MAX_PAGES", "10000"))
        if not 2001 <= max_rows <= 1000000 or not 21 <= max_pages <= 20000:
            raise AiError("Pi 导出资源配置无效", "service_unavailable", 503)
        if reference and codex_domain_datasets.is_domain_dataset(dataset):
            page_key = f"{row.id}.0"
            with mutation():
                principal = service.principal_for_work(op)
                _live(row)
                codex_domain_datasets.authorize(principal, pi_selection.for_operation(op))
                verify_actor(op, principal, current=principal)
                codex_dataset.require(row.request_digest == digest(request))
                dispatch = PiDispatch.objects.create(id=uid("pi-export-read"), operation=op, kind="export:page",
                    request_id=page_key, request_digest=digest({"dataset": dataset, "query": query}), status="sent")
            try:
                service.principal_for_work(op)
                envelope = datasets.query(dataset, {"query": query}, principal, page_key, surface="pi_agent")
            except service.PiWorkCanceled as error:
                with mutation():
                    dispatch.status, dispatch.error_code, dispatch.completed_at = "completed", error.code, timezone.now()
                    dispatch.response_json = canonical({"error": error.code})
                    dispatch.save()
                raise
            except Exception as error:
                with mutation():
                    dispatch.status, dispatch.error_code, dispatch.completed_at = "unknown", getattr(error, "code", "pi_export_read_unknown"), timezone.now()
                    dispatch.save()
                raise
            with mutation():
                dispatch.status, dispatch.completed_at = "completed", timezone.now()
                dispatch.save(update_fields=["status", "completed_at"])
            raw, manifest = codex_domain_datasets.build_snapshot(dataset, request, envelope)
            if len(raw) > service.MAX_OUTPUT_FILE - 100000:
                raise AiError("跨业务域快照超出文件体积上限，请缩小查询范围", "payload_too_large", 413)
            with mutation():
                current = service.principal_for_work(op)
                session = PiSession.objects.select_for_update().get(pk=op.session_id)
                _live(row)
                codex_domain_datasets.authorize(current, pi_selection.for_operation(op))
                verify_actor(op, current, current=current)
                if (session.active_operation_id != op.id or session.generation != op.generation
                        or session.scope_json != op.scope_json or session.selection_json != canonical(pi_selection.for_operation(op))):
                    raise AiError("数据集范围或完整性未确认，不能交接", "conflict", 409)
                f = service.save_file(session, op, row.id, f"{dataset}.json", "application/json", raw, direction="export", manifest=manifest)
                row.progress_json = canonical({"rows": manifest["rows"], "pages": 1, "bytes": len(raw)})
                row.file, row.status, row.manifest_json, row.updated_at = f, "succeeded", canonical(manifest), timezone.now()
                codex_domain_datasets.verify_receipt(row, f, op)
                row.save()
            return
        if reference:
            codex_dataset.require(codex_dataset.projection(dataset, path, query, request["columns"]) == request["columns"])
        sales = codex_sales.Reader(request) if reference and dataset == codex_sales.DATASET else None
        if reference and not sales:
            max_pages = min(max_pages, 10000)
        while True:
            args = pi_selection.validate_dataset(dataset, args, pi_selection.for_operation(op))
            if pages >= max_pages:
                raise AiError("Pi 导出达到页资源限额，未声明完整", "payload_too_large", 413)
            page_key = f"{row.id}.{pages}"
            # One page, rather than the whole export, is admitted against abort
            # under the AI authority lock. Do not hold that lock across HTTP.
            with mutation():
                principal = service.principal_for_work(op)
                if reference:
                    _live(row)
                    if sales:
                        codex_sales.authorize(principal, pi_selection.for_operation(op))
                    verify_actor(op, principal, current=principal)
                    codex_dataset.require(row.request_digest == digest(request))
                    if not sales:
                        shop = {k: args[k] for k in codex_dataset.KEY}
                        codex_dataset.require(pi_selection.normalize(shop, principal) == shop)
                dispatch = PiDispatch.objects.create(id=uid("pi-export-read"), operation=op, kind="export:page",
                    request_id=page_key, request_digest=digest({"dataset": dataset, "query": args}), status="sent")
            try:
                service.principal_for_work(op)
                if sales:
                    envelope = sales.read(args, principal, page_key)
                else:
                    envelope = datasets.query(dataset, {"query": args}, principal, page_key, surface="pi_agent")
            except service.PiWorkCanceled as error:
                with mutation():
                    dispatch.status, dispatch.error_code, dispatch.completed_at = "completed", error.code, timezone.now()
                    dispatch.response_json = canonical({"error": error.code})
                    dispatch.save()
                raise
            except Exception as error:
                with mutation():
                    dispatch.status, dispatch.error_code, dispatch.completed_at = "unknown", getattr(error, "code", "pi_export_read_unknown"), timezone.now()
                    dispatch.save()
                raise
            with mutation():
                dispatch.status, dispatch.completed_at = "completed", timezone.now()
                dispatch.save(update_fields=["status", "completed_at"])
            first, last = first or envelope, envelope
            data = envelope["data"]
            parent, current = pandas_sandbox.collection(data, "items" if sales else path)
            if sales:
                try:
                    projected, controls, more, cursor, total = sales.consume(envelope, args.get("cursor"))
                except (KeyError, ValueError, AttributeError, TypeError) as exc:
                    raise AiError("ERP 记录与控制汇总、版本或日期不符", "incomplete_dataset", 409) from exc
                if total > max_rows or total > max_pages * args["limit"]:
                    raise AiError("ERP 来源超过行数或页数上限", "payload_too_large", 413)
                if more and cursor in cursors:
                    raise AiError("ERP 重复游标", "incomplete_dataset", 409)
            elif records:
                if (type(data.get("hasMore")) is not bool or data.get("truncatedFields")
                        or any(v.get("nextOffset") is not None for v in data.get("cellWindows", {}).values())):
                    raise AiError("源字段截断，导出不完整")
                more, cursor = data["hasMore"], data.get("nextCursor")
                if (more and (not current or not isinstance(cursor, str) or not cursor or cursor in cursors)
                        or not more and (cursor is not None or data.get("truncated"))):
                    raise AiError("源分页或截断标志不一致")
            elif reference and path == "daily":
                more, cursor = False, None
            elif dataset in PI_PAGED:
                if path != "items":
                    raise AiError("Pi 网店分页必须使用 items")
                more, total, expected_revision = pi_page(data, current, args, total, expected_revision)
                cursor = None
            else:
                more, total = pandas_sandbox.native_page(dataset, data, path, parent, current, args, total)
                cursor = None
            if reference and not sales:
                try:
                    projected, controls = codex_dataset.source_page(request, envelope, pages + 1)
                    identity = (data["sourceRevision"], data.get("snapshotToken"), controls, data["dataCutoffDate"])
                    if source_identity is not None and identity != source_identity:
                        raise AiError("交接期间来源版本或汇总发生变化", "version_conflict", 409)
                    source_identity = identity
                    if total is not None and (total > max_rows or total > args["limit"] * max_pages):
                        raise AiError("导出超出页数或行数限制", "payload_too_large", 413)
                except (TypeError, KeyError, AttributeError, ValueError) as error:
                    raise AiError("来源缺少必需的日期、版本或字段", "incomplete_dataset", 409) from error
            elif not sales:
                projected = pandas_sandbox.select_columns(current, request["columns"])
            encoded = canonical(projected)
            count, used, pages = count+len(projected), used+len(encoded.encode()), pages+1
            if count > max_rows or used > service.MAX_OUTPUT_FILE - 100000:
                raise AiError("Pi 导出达到行数或字节资源限额，未声明完整", "payload_too_large", 413)
            provenance = {"source": envelope.get("source"), "dataCutoffDate": envelope.get("dataCutoffDate"),
                "queriedAt": envelope.get("queriedAt"), "freshness": envelope.get("freshness"),
                "domainRevision": data.get("domainRevision", data.get("sourceRevision", data.get("revision"))),
                "fields": data.get("columns"), "units": data.get("units"), "rows": len(projected)}
            if reference:
                provenance.update(controls=controls, ordinal=pages, pageHash=digest(projected),
                                  domainRevision=data["sourceRevision"], snapshot=data.get("snapshotToken"),
                                  fields=request["columns"], freshness={"sha256": digest(envelope["freshness"])})
            if sales:
                provenance.update(snapshot=data["sourceRef"], units={"monetary": data["monetaryUnit"]},
                                  evidence=sales.verifier.evidence_digest)
            with mutation():
                service.principal_for_work(op)
                if reference:
                    _live(row)
                PiExportPage.objects.create(id=uid("pi-export-page"), export=row, ordinal=pages,
                    rows_json=encoded, provenance_json=canonical(provenance))
                row.progress_json, row.updated_at = canonical({"rows": count, "pages": pages, "bytes": used}), timezone.now()
                row.save(update_fields=["progress_json", "updated_at"])
            if not more:
                break
            if records or sales:
                cursors.add(cursor)
                args = {**query, "cursor": cursor}
            else:
                args = {**query, "page": pages+1, "limit": data["pagination"]["pageSize"]}
        rows, sources = [], []
        for page in PiExportPage.objects.filter(export=row).order_by("ordinal").iterator(chunk_size=64):
            if reference:
                codex_dataset.require(page.ordinal == len(sources) + 1 and page.ordinal <= pages)
            rows.extend(json.loads(page.rows_json))
            sources.append(json.loads(page.provenance_json))
        fields_spec = datasets.record_catalog.SPECS.get(dataset, {}).get("fields", {})
        columns = request["columns"] or (list(rows[0]) if rows else query.get("columns", []))
        revisions = list(dict.fromkeys(canonical(item["domainRevision"]) for item in sources))
        units = last["data"].get("units", {name: fields_spec.get(name, {}).get("unit") for name in columns})
        if sales:
            codex_dataset.require(sales.verifier.finished and sources[0]["units"] == {"monetary": "CNY_CENT"})
            units = {k: codex_dataset.unit(k) if k in codex_sales.METRICS else "identity" for k in columns}
        warnings = []
        if any(item["domainRevision"] is None for item in sources): warnings.append("source_revision_unknown")
        if len(revisions)>1: warnings.append("source_revision_changed")
        if last.get("dataCutoffDate") is None: warnings.append("data_cutoff_unknown")
        if not units or any(value is None for value in units.values()): warnings.append("field_units_incomplete")
        manifest = {"schemaVersion": 1, "dataset": dataset, "query": query, "collection": path, "fields": columns,
            "units": units, "warnings": warnings, "snapshotComplete": False,
            "sourceDomain": first["source"].get("domain"), "domainRevisions": [json.loads(item) for item in revisions],
            "dataCutoffDate": last.get("dataCutoffDate"), "rows": count, "pages": pages, "complete": True,
            "consistency": "live_per_page", "pageProvenanceSha256": digest(sources),
            "revisionCoverage": "observed" if all(item["domainRevision"] is not None for item in sources) else "unknown"}
        if request.get("codexReference"):
            codex_dataset.require(total is None or total == count)
            codex_dataset.validate(request, rows, sources, manifest)
        raw = canonical({"dataset": dataset, "rows": rows}).encode()
        manifest["sha256"] = hashlib.sha256(raw).hexdigest()
        with mutation():
            current = service.principal_for_work(op)
            session = PiSession.objects.select_for_update().get(pk=op.session_id)
            if request.get("codexReference"):
                _live(row)
                verify_actor(op, current, current=current)
                if (session.active_operation_id != op.id or session.generation != op.generation
                        or session.scope_json != op.scope_json or session.selection_json != canonical(pi_selection.for_operation(op))):
                    raise AiError("数据集范围或完整性未确认，不能交接", "conflict", 409)
            f = service.save_file(session, op, row.id, f"{dataset}.json", "application/json", raw, direction="export", manifest=manifest)
            row.file, row.status, row.manifest_json, row.updated_at = f, "succeeded", canonical(manifest), timezone.now()
            if reference:
                codex_dataset.receipt(row, f, op)
            row.save()
    except Exception as error:
        with mutation():
            # Stop's definite outcome wins over a late page failure. Never turn
            # an already failed/canceled export back into running/succeeded.
            PiExport.objects.filter(pk=row.pk, status__in=["queued", "running"]).update(
                status="failed", error_code=getattr(error, "code", "pi_export_failed"), updated_at=timezone.now())
        if not isinstance(error, AiError):
            raise
