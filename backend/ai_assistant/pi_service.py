"""Authoritative Pi session, operation, event and passive file service."""
import base64
import hashlib
import json
import re
from pathlib import Path

from django.db import IntegrityError
from django.utils import timezone
from sales.auth import Principal
from .pi_models import PiSession, PiOperation, PiDispatch, PiEvent, PiFile
from .policy import (AiError, canonical, current_principal, digest, fields, identifier,
    integer, mutation, record, scope_covers, text, uid, valid_scope)

ACTIVE = {"queued", "running", "canceling", "unknown"}
TERMINAL = {"succeeded", "failed", "canceled", "frozen"}
MAX_INPUT_FILE = 512 * 1024
MAX_OUTPUT_FILE = 8 * 1024 * 1024
MIME_TYPES = {"text/plain", "text/csv", "text/markdown", "text/html", "application/json",
    "application/pdf", "application/zip", "application/octet-stream", "image/png", "image/jpeg", "image/webp",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation"}


def operation_record(row, *, skills_loaded=None):
    if skills_loaded is None:
        skills_loaded = PiDispatch.objects.filter(operation=row, kind="control:skills_loaded", status="completed").exists()
    from . import pi_business
    pinned = json.loads(row.payload_json or "{}").get("codexGuidance") if row.kind == "prompt" else None
    return {**record(row, "id client_request_id kind status epoch generation seq model_id model_version error_code created_at updated_at"),
        **({"guidanceVersion": pinned["version"]} if isinstance(pinned, dict) and type(pinned.get("version")) is int else {}),
        "executionType": "pi_rpc", "skills": json.loads(row.skills_json), "skillsLoaded": skills_loaded,
        "businessIntents": pi_business.intents(row)}


def session_record(row, *, engine=None, retired_view=False, execution_authorization=None):
    # retired_view: pi_retirement.viewable() already proved this frozen
    # session is a retired-host session the caller may read (owner, role and
    # scope unchanged). Every other frozen session stays hidden as before.
    result = record(row, "id title status epoch generation active_operation_id created_at updated_at")
    result["createClientRequestId"] = row.client_request_id
    if row.status == "frozen" and not retired_view:
        result["title"] = "已隔离会话"
    if row.status != "frozen" or retired_view:
        result["scope"] = json.loads(row.scope_json)
        result["shopSelection"] = json.loads(row.selection_json)
    if retired_view:
        result["retired"] = True
    # Contract 4.5: every session_record carries its engine. `engine=None`
    # means the caller has not already batch-resolved it (detail(), and
    # every other single-session call site) -- a single extra lookup per
    # call is fine there. listing() (below) is the one caller that must
    # never do this per row, so it always passes the value in instead.
    if engine is None:
        from . import pi_codex
        engine = pi_codex.engine_for(row)
    result["engine"] = engine
    if execution_authorization is None:
        from . import pi_full_auto
        execution_authorization = pi_full_auto.session_authorization(row)
    result["executionAuthorization"] = execution_authorization
    return result


def file_record(row):
    return {**record(row, "id client_request_id file_name mime_type size_bytes sha256 direction created_at"),
        "operationId": row.operation_id, "manifest": json.loads(row.manifest_json)}


def event(session, kind, data, operation=None):
    # Caller owns the session lock inside the AI authority transaction.
    encoded = canonical(data)
    if len(encoded.encode()) > 4 * 1024 * 1024 - 32768:
        raise AiError("Pi 单条事件超过传输边界，未截断保存", "payload_too_large", 413)
    session.event_seq += 1
    session.updated_at = timezone.now()
    session.save(update_fields=["event_seq", "updated_at"])
    return PiEvent.objects.create(id=uid("pi-event"), session=session, operation=operation,
        generation=session.generation, event_seq=session.event_seq, event_type=kind, data_json=encoded)


def _owner(session, principal):
    if session.owner_email != principal.email.lower():
        raise AiError("Pi 会话不存在", "not_found", 404)


def _freeze(session, reason="permission_changed", **extra):
    # Changing permissions must quarantine the old environment before any byte
    # or context is returned. Unknown effects retain the active session fence.
    if session.status != "frozen":
        operation = PiOperation.objects.filter(id=session.active_operation_id).first()
        discard_operation = None
        if operation and operation.status in ACTIVE:
            operation.status = "unknown"
            operation.error_code = operation.error_code or "pi_permission_changed"
            operation.capability_hash = ""
            operation.save(update_fields=["status", "error_code", "capability_hash"])
            request_freeze(operation)
            discard_operation = operation
        session.status = "frozen"
        session.save(update_fields=["status"])
        event(session, "environment_frozen", {"reason": reason, **extra})
        # G1 (reviewer finding, 2026-12-07): every caller of _freeze (get_session's
        # permission-change path, principal_for's own except-handler, pi_worker's
        # heartbeat auth failure, close_codex_session, maintenance isolation) froze
        # the operation/session without ever discarding a queued Codex follow-up or
        # telling the user it was dropped -- it would sit behind an operation that
        # can now never reach "succeeded" (pi_worker._settle_codex_follow_up only
        # ever resumes a follow-up queued behind an operation that completes that
        # way), so it would simply be lost silently. Centralized here (the one
        # choke point every one of those callers already goes through) rather than
        # repeated at each call site. Gated on this operation's own engine (G-pi-cost
        # finding, same review): a Pi session never has anything queued (pi_service.
        # prompt() only ever calls _queue_codex_follow_up when engine=="codex"), so
        # an extra engine_for() lookup plus discard_codex_follow_up's own PiDispatch
        # query would otherwise run, and find nothing, on every single Pi freeze --
        # every caller above runs for Pi sessions too. discard_operation's own
        # payload_json already carries "engine" whenever prompt() created it
        # (pi_service.prompt's op = PiOperation.objects.create(..., payload_json=
        # canonical({..., "engine": engine, ...}))) -- every seq on a session always
        # agrees on the same engine value, so reading it off this exact operation
        # is equivalent to (and skips) a second engine_for(session) query. A
        # workspace:* control operation (pi_workspace.py's _new_operation) is a
        # Pi-only path with no "engine" key in its payload at all, so .get("engine")
        # on one of those is None, never "codex" -- discard is correctly skipped.
        if discard_operation is not None:
            engine = json.loads(discard_operation.payload_json or "{}").get("engine")
            if engine == "codex":
                discard_codex_follow_up(discard_operation, reason, session=session)


def request_freeze(operation):
    PiDispatch.objects.get_or_create(operation=operation, kind="control:freeze", request_id="dispose",
        defaults={"id": uid("pi-freeze"), "request_digest": digest({"operationId": operation.id, "action": "dispose"}), "status": "prepared"})


def get_session(session_id, principal, *, lock=False):
    current_principal(principal)
    query = PiSession.objects.select_for_update() if lock else PiSession.objects
    row = query.filter(id=identifier(session_id)).first()
    if not row:
        raise AiError("Pi 会话不存在", "not_found", 404)
    _owner(row, principal)
    if row.actor_role != principal.role or not scope_covers(principal.scope, row.scope_json):
        with mutation():
            row = PiSession.objects.select_for_update().get(pk=row.pk)
            _freeze(row)
    return row


PREWARM_OWNER_COOLDOWN_SECONDS = 1800  # 30 minutes (task brief).
PREWARM_GLOBAL_LIMIT = 2
# Review fix (item 1): bounds how long a prewarm session's own environment
# can plausibly still be alive before counting against either cap -- the
# worker's own idle cleanup sweep (pi_worker.PREWARM_IDLE_CLEANUP_SECONDS)
# disposes an unprompted prewarm after 15 minutes and bumps its session's
# generation when it does, so nothing legitimately "alive" stays in the
# query below past that window plus a margin for the sweep's own interval
# (PI_PREWARM_CLEANUP_SWEEP_SECONDS, default 60s) and worst-case scheduling
# delay. Deliberately generous (not exactly 900s) -- undercounting here
# only means an eligible prewarm is skipped a little early, which is a
# missed optimization; overcounting is the bug this fixes (a session stuck
# counting forever after its environment is long gone).
PREWARM_ALIVE_WINDOW_SECONDS = 1200  # 20 minutes.


def _live_unprompted_prewarm_sessions():
    """Backend-driven pre-warm admission (task brief item 2, review fix
    item 1): "unprompted prewarm" sessions whose own environment can
    plausibly still exist, read the same way everywhere else this concept
    matters (the Runner-side skip check, the 15-minute cleanup sweep): a
    session whose own operation_seq is still exactly 1 and whose seq=1
    PiOperation.kind is "environment:prewarm" -- the first real prompt
    always bumps operation_seq to 2 and creates a seq=2 operation
    (pi_service.prompt), so this can never still be true once a user has
    actually sent anything.

    Narrowed from a plain "operation_seq==1" count (the original, buggy
    form of this query) by two further conditions, either of which alone
    already rules out a session whose prewarm attempt is resolved/gone:
    - session.generation still equals the prewarm operation's own
      generation. The only things that ever move session.generation are a
      scope-changing prompt (prompt()'s own rotate_root_environment) and
      the 15-minute idle cleanup sweep itself
      (pi_worker.cleanup_idle_unprompted_prewarm_sessions) -- both of
      which only run once this exact prewarm attempt is already settled
      one way or another (superseded by a real prompt, or disposed by the
      sweep). A mismatch here means this session's prewarm is already
      resolved regardless of how long ago.
    - the prewarm operation itself was created within
      PREWARM_ALIVE_WINDOW_SECONDS. Catches the gap between an attempt
      actually finishing (successfully or not) and the sweep/generation
      bump above ever running for it, and caps the worst case where
      something prevents that sweep from ever reaching this session at
      all (e.g. the session being otherwise abandoned) -- this count must
      never grow unbounded purely from elapsed time.
    """
    from django.utils import timezone
    from datetime import timedelta
    from django.db.models import F
    cutoff = timezone.now() - timedelta(seconds=PREWARM_ALIVE_WINDOW_SECONDS)
    return PiSession.objects.filter(operation_seq=1, generation=F("pioperation__generation"),
        pioperation__seq=1, pioperation__kind="environment:prewarm", pioperation__created_at__gt=cutoff)


def _prewarm_eligible(principal):
    """Backend-driven pre-warm admission (task brief item 2): silently skip
    creating the prewarm operation/dispatch -- never reject create_session
    itself -- when the owner already has a live unprompted prewarm session
    younger than PREWARM_OWNER_COOLDOWN_SECONDS, or when the whole system
    already has PREWARM_GLOBAL_LIMIT or more live unprompted prewarm
    sessions (see _live_unprompted_prewarm_sessions for what "live" means
    here, review fix item 1).
    """
    from django.utils import timezone
    from datetime import timedelta
    cutoff = timezone.now() - timedelta(seconds=PREWARM_OWNER_COOLDOWN_SECONDS)
    live = _live_unprompted_prewarm_sessions()
    if live.filter(owner_email=principal.email.lower(), created_at__gt=cutoff).exists():
        return False
    if live.count() >= PREWARM_GLOBAL_LIMIT:
        return False
    return True


def _create_prewarm_operation(session, engine, selection):
    """Task brief item 2: a terminal, never-dispatched-to-the-model
    PiOperation that exists only so the worker has a durable row to attach
    a PiDispatch(kind="prewarm:request") todo to, and so later reads
    (engine_for, admission()/pi_native's state_for, dispose_environment's
    "previous generation" scan) see a normal seq=1 operation shape. Written
    directly as "succeeded" -- this operation itself never runs on the
    model/gateway path, never sets session.active_operation_id, never
    changes session.status, and never writes a PiEvent (contract: prewarm
    is invisible in the ordinary event timeline; only detail()/listing()'s
    own kind filter, below, is what actually hides it from the UI -- this
    just avoids generating anything that filter would otherwise have to
    suppress).
    """
    session.operation_seq += 1
    op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id=uid("pi-prewarm-op"),
        request_digest=digest({"prewarm": True, "sessionId": session.id}), kind="environment:prewarm",
        status="succeeded", epoch=session.epoch, generation=session.generation, seq=session.operation_seq,
        actor_role=session.actor_role, scope_json=session.scope_json,
        payload_json=canonical({"engine": engine, "prewarm": True, "shopSelection": selection}))
    session.save(update_fields=["operation_seq"])
    PiDispatch.objects.create(id=uid("pi-dispatch"), operation=op, kind="prewarm:request", request_id="prewarm",
        request_digest=digest({"operationId": op.id, "kind": "prewarm:request"}), status="prepared")
    return op


def is_subagent_session(session) -> bool:
    """Return True if this PiSession is a non-root spawned Pi subagent session."""
    if session is None:
        return False
    from django.db.models import F, Q
    from .pi_models import PiAgent
    session_id = session.id if hasattr(session, "id") else str(session)
    return (
        PiAgent.objects.filter(session_id=session_id)
        .filter(Q(parent_session__isnull=False) | ~Q(root_session_id=F("session_id")))
        .exists()
    )


def is_session_ephemeral(session, *, _visited: set[str] | None = None) -> bool:
    """Return True if this PiSession (or its root/parent PiAgent session) is ephemeral (0 migrations)."""
    if session is None:
        return False
    session_id = session.id if hasattr(session, "id") else str(session)
    visited = set() if _visited is None else _visited
    if session_id in visited:
        return False
    visited.add(session_id)
    created = PiEvent.objects.filter(session_id=session_id, event_type="session_created").values_list(
        "data_json", flat=True
    ).first()
    if created:
        try:
            if json.loads(created).get("ephemeral") is True:
                return True
        except (ValueError, TypeError):
            pass
    first_op = (
        PiOperation.objects.filter(session_id=session_id)
        .exclude(kind="environment:prewarm")
        .order_by("seq")
        .values_list("payload_json", flat=True)
        .first()
    )
    if first_op:
        try:
            if json.loads(first_op).get("ephemeral") is True:
                return True
        except (ValueError, TypeError):
            pass
    from .pi_models import PiAgent
    lineage = PiAgent.objects.filter(session_id=session_id).values_list("root_session_id", "parent_session_id").first()
    if lineage:
        root_id, parent_id = lineage
        for anc_id in (root_id, parent_id):
            if anc_id and anc_id not in visited:
                if is_session_ephemeral(anc_id, _visited=visited):
                    return True
    return False


def create_session(payload, principal):
    from . import pi_full_auto, pi_selection, projects
    from .project_models import AiProjectThread
    fields(
        payload,
        {"clientRequestId", "title", "scope", "shopSelection", "engine", "prewarm", "executionAuthorization", "projectId", "ephemeral"},
        {"clientRequestId"},
    )
    key = identifier(payload["clientRequestId"], "clientRequestId")
    title = text(payload.get("title", "新对话"), "标题", 160)
    scope = payload.get("scope", principal.scope)
    if not valid_scope(scope) or not scope_covers(principal.scope, scope):
        raise AiError("会话范围超出当前授权", "access_denied", 403)
    selection = pi_selection.normalize(payload.get("shopSelection"), principal)
    exec_auth = pi_full_auto.validate_authorization_mode(
        payload.get("executionAuthorization"), principal, shop_selection=selection
    )
    # Contract 4.5: engine defaults to "pi" and participates in the binding
    # digest the same way every other create_session field does -- the same
    # clientRequestId replayed with a different engine is a conflicting
    # request body, not a silent no-op or an implicit upgrade/downgrade of
    # an existing environment.
    engine = payload.get("engine", "pi")
    if engine not in ("pi", "codex"):
        raise AiError("Pi 引擎类型无效")
    # Task brief item 1/2: only the explicit "新建任务/新建对话/新建空白对话"
    # buttons ever send this (app/ai-pi-agent-view.tsx's own createSession);
    # must be a plain bool, never truthy-coerced, and participates in the
    # binding digest exactly like every other field here (the full raw
    # `payload` dict, prewarm included, is already what digest() hashes
    # below) -- replaying the same clientRequestId with a different prewarm
    # value is a conflicting request body, never a silent no-op.
    prewarm = payload.get("prewarm", False)
    if not isinstance(prewarm, bool):
        raise AiError("Pi 预热标记无效")
    raw_ephemeral = payload.get("ephemeral", False)
    if raw_ephemeral is None:
        raw_ephemeral = False
    if type(raw_ephemeral) is not bool:
        raise AiError("ephemeral 必须是布尔值", "invalid_request", 400)
    ephemeral = raw_ephemeral
    raw_project_id = payload.get("projectId")
    if raw_project_id is not None and not isinstance(raw_project_id, str):
        raise AiError("projectId 无效", "invalid_request", 400)
    project_id_requested = (
        identifier(raw_project_id.strip(), "projectId")
        if isinstance(raw_project_id, str) and raw_project_id.strip()
        else None
    )
    if ephemeral and project_id_requested is not None:
        raise AiError("临时对话不支持绑定专题项目", "conflict", 409)
    if selection is not None and project_id_requested is not None:
        raise AiError("单店受限环境不支持绑定跨店专题项目", "access_denied", 403)
    binding = digest({"payload": payload, "scope": scope, "role": principal.role, "shopSelection": selection})
    with mutation(principal):
        existing = PiSession.objects.filter(owner_email=principal.email.lower(), client_request_id=key).first()
        if existing:
            if existing.request_digest != binding:
                raise AiError("请求标识已绑定其他内容", "conflict", 409)
            # A matching binding means this exact payload (engine included,
            # since engine participates in the digest above) already
            # created `existing` with this same effective engine -- no need
            # to re-derive it with another query.
            return {"session": session_record(existing, engine=engine), "replayed": True}
        bound_project = None
        if project_id_requested is not None:
            bound_project = projects._get_project(project_id_requested, principal)
            if bound_project.status != "active":
                raise AiError("已归档项目不支持绑定对话", "conflict", 409)
        row = PiSession.objects.create(id=uid("pi-session"), owner_email=principal.email.lower(),
            actor_role=principal.role, client_request_id=key, request_digest=binding, title=title,
            scope_json=canonical(scope), selection_json=canonical(selection))
        from .pi_native import state_for
        state_for(row, lock=True)
        # Contract 4.5: "会话创建时还没有 operation，引擎写进 session_created
        # 事件的 data_json" -- this event row exists before the first
        # operation ever does, so it is the only place the engine can be
        # recorded until prompt() creates seq=1's PiOperation and mirrors it
        # into that operation's own payload_json (engine_for()'s first,
        # preferred source).
        event(row, "session_created", {"engine": engine, **({"ephemeral": True} if ephemeral else {})})
        if bound_project is not None:
            now = timezone.now()
            AiProjectThread.objects.update_or_create(
                project=bound_project,
                thread_kind="agent",
                thread_id=row.id,
                defaults={"id": uid("ai-proj-thread"), "role_label": "", "status_summary": "", "updated_at": now},
            )
            bound_project.updated_at = now
            bound_project.save(update_fields=["updated_at"])
        if exec_auth == "full_auto":
            pi_full_auto.set_session_authorization(row, "full_auto", principal)
        if prewarm and _prewarm_eligible(principal):
            _create_prewarm_operation(row, engine, selection)
        return {"session": session_record(row, engine=engine, execution_authorization=exec_auth), "replayed": False}


def _delivery_states(op_ids, principal):
    """One bounded lookup, including outputs outside the recent-file window."""
    from django.db.models import F
    from .pi_models import CodexArtifact
    from .policy import scope_filter
    rows = CodexArtifact.objects.filter(
        operation_id__in=op_ids, direction="output", owner_email=principal.email.lower(),
        session__owner_email=F("owner_email"), session__generation=F("generation"),
        session__actor_role=principal.role, session__scope_json=F("scope_json"),
    ).exclude(session__status="frozen").exclude(validation_status="passed")
    states = {}
    for key, state in scope_filter(rows, principal).values_list("operation_id", "validation_status").distinct():
        if state == "failed":
            states[key] = "file_failed"
        else:
            states.setdefault(key, "file_pending")
    return states


def listing(params, principal):
    fields(params, {"limit", "q"})
    limit = number(params.get("limit", "30"), "limit", 1, 100)
    current_principal(principal)
    from django.db.models import OuterRef, Subquery
    # Task brief item 2: an environment:prewarm operation is a backend-only
    # bootstrap step the user never asked for and never sees a status for --
    # excluded here (and from detail()'s own operations list below) so it
    # can never surface as e.g. "succeeded" on a session the user has not
    # actually prompted yet.
    latest = PiOperation.objects.filter(session_id=OuterRef("pk")).exclude(
        kind="environment:prewarm").order_by("-seq")
    query = PiSession.objects.filter(owner_email=principal.email.lower())
    q = params.get("q")
    if isinstance(q, str) and q.strip():
        query = query.filter(title__icontains=text(q, "q", 100))
    rows = list(query.annotate(
        latest_operation_status=Subquery(latest.values("status")[:1]),
        latest_id=Subquery(latest.values("id")[:1])).order_by("-updated_at", "id")[:limit + 1])
    page = rows[:limit]
    # Contract 4.5: "listing 一次批量取当页会话的 seq=1 操作和 session_created
    # 事件，避免逐行查询" -- two queries for the whole page instead of
    # engine_for()'s own up-to-two queries repeated once per row.
    ids = [row.id for row in page]
    first_ops = dict(PiOperation.objects.filter(session_id__in=ids, seq=1).values_list("session_id", "payload_json"))
    created_events = dict(PiEvent.objects.filter(session_id__in=ids, event_type="session_created")
        .values_list("session_id", "data_json"))
    engines = {}
    for session_id in ids:
        engine = None
        if session_id in first_ops:
            engine = json.loads(first_ops[session_id]).get("engine")
        if engine is None and session_id in created_events:
            engine = json.loads(created_events[session_id]).get("engine")
        engines[session_id] = engine or "pi"
    from . import pi_full_auto, pi_retirement
    from .pi_models import PiWorkspace
    retired_ids = pi_retirement.retired_session_ids(ids)
    workspace_states = dict(PiWorkspace.objects.filter(session_id__in=ids).values_list("session_id", "state_json"))
    deliveries = _delivery_states([r.latest_id for r in page if r.latest_operation_status == "succeeded"
                                    and engines[r.id] == "codex"], principal)
    items = []
    for row in page:
        last_status = deliveries.get(row.latest_id, row.latest_operation_status)
        row = get_session(row.id, principal)
        retired_view = pi_retirement.viewable(row, principal, retired=row.id in retired_ids)
        auth_mode = pi_full_auto.session_authorization(row, workspace_state=workspace_states.get(row.id, ""))
        value = session_record(row, engine=engines[row.id], retired_view=retired_view, execution_authorization=auth_mode)
        if row.status != "frozen" or retired_view:
            value["latestOperationStatus"] = last_status
        if row.status == "frozen" and not retired_view:
            value["title"] = "已隔离会话"
        items.append(value)
    return {"items": items, "hasMore": len(rows) > limit}


def rename_session(session_id, payload, principal):
    from . import pi_full_auto
    fields(payload, {"title", "executionAuthorization"})
    if "title" not in payload and "executionAuthorization" not in payload:
        raise AiError("请提供标题或执行授权设置")
    new_title = text(payload["title"], "标题", 160) if "title" in payload else None
    new_auth = payload.get("executionAuthorization") if "executionAuthorization" in payload else None
    get_session(session_id, principal)
    with mutation(principal):
        row = get_session(session_id, principal, lock=True)
        if row.status == "frozen":
            raise AiError("已隔离会话不能修改设置", "conflict", 409)
        if new_title is not None:
            row.title = new_title
            row.updated_at = timezone.now()
            row.save(update_fields=["title", "updated_at"])
        auth_mode = None
        if new_auth is not None:
            auth_mode = pi_full_auto.set_session_authorization(row, new_auth, principal)
        return {"session": session_record(row, execution_authorization=auth_mode)}


def detail(session_id, principal):
    from . import pi_retirement
    row = get_session(session_id, principal)
    retired_view = pi_retirement.viewable(row, principal)
    if row.status == "frozen" and not retired_view:
        return {"session": {**session_record(row), "title": "已隔离会话"}, "operations": [], "files": []}
    # Task brief item 2: environment:prewarm never appears in the operations
    # list the UI renders -- see listing()'s own matching exclude for why.
    operations = list(PiOperation.objects.filter(session=row, generation=row.generation).exclude(
        kind="environment:prewarm").order_by("-seq")[:100])
    loaded_ids = set(PiDispatch.objects.filter(operation_id__in=[op.id for op in operations], kind="control:skills_loaded", status="completed").values_list("operation_id", flat=True))
    from . import codex_artifacts, codex_history, codex_checkpoints, pi_selection
    header = session_record(row, retired_view=retired_view)
    codex = header["engine"] == "codex"
    deliveries = _delivery_states([op.pk for op in operations if op.status == "succeeded"], principal) if codex else {}
    return {"session": header,
        **({"canContinueSummary": True} if codex and operations and not retired_view
           and codex_checkpoints.can_continue(row, operations[0]) else {}),
        **({"datasetReference": pi_selection.codex_datasets_enabled() and not retired_view,
            "artifactRead": True, "artifactWrite": codex_artifacts.enabled() and not retired_view,
            "queuedFollowUp": queued_follow_up(row) if not retired_view else None} if codex else {}),
        "operations": [{**operation_record(op, skills_loaded=op.id in loaded_ids),
                        **({"deliveryStatus": deliveries[op.pk]} if op.pk in deliveries else {})} for op in operations],
        "files": (codex_history.page(row, principal, {"limit": 100})["items"] if codex else
            [file_record(f) for f in PiFile.objects.filter(session=row, generation=row.generation).defer("payload").order_by("-created_at")[:100]]),
        "controlRequests": [{"clientRequestId": d.request_id, "operationId": d.operation_id, "status": d.status}
            for d in PiDispatch.objects.filter(operation__session=row, operation__generation=row.generation, kind="client:abort").order_by("-created_at")[:100]]}


def number(value, name, lo, hi):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value):
        value = int(value)
    return integer(value, name, lo, hi)


def events(session_id, params, principal):
    fields(params, {"after", "limit"})
    after, limit = number(params.get("after", "0"), "after", 0, 2**53-1), number(params.get("limit", "100"), "limit", 1, 200)
    from . import pi_retirement
    session = get_session(session_id, principal)
    retired_view = pi_retirement.viewable(session, principal)
    if session.status == "frozen" and not retired_view:
        return {"items": [], "after": after, "hasMore": False, "session": {**session_record(session), "title": "已隔离会话"}}
    rows = list(PiEvent.objects.filter(session=session, generation=session.generation, event_seq__gt=after).order_by("event_seq")[:limit+1])
    from . import codex_checkpoints
    header = session_record(session, retired_view=retired_view)
    candidates = None
    items, used = [], 0
    for row in rows[:limit]:
        item = {"eventSeq": row.event_seq, "operationId": row.operation_id, "type": row.event_type,
            "data": json.loads(row.data_json), "createdAt": row.created_at.isoformat()}
        if header["engine"] == "codex" and codex_checkpoints.eligible(session, row, item["data"]):
            if candidates is None:
                candidates = codex_checkpoints.receipts(session)
            checkpoint = codex_checkpoints.matches_event(item["data"], candidates)
            if checkpoint:
                item["data"]["categorySnapshot"] = checkpoint
        size = len(canonical(item).encode())
        if items and used + size > 1024 * 1024:
            break
        items.append(item)
        used += size
    return {"items": items,
        "after": items[-1]["eventSeq"] if items else after, "hasMore": len(rows)>len(items),
        "session": header}


def skills():
    from pi_runner.skills import build
    import os
    version = os.getenv("PI_SKILL_VERSION", "1.0.0")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise AiError("Pi 技能配置版本无效", "pi_skills_unavailable", 503)
    root = Path(__file__).resolve().parents[1] / "pi_runner" / "bundled_skills" / version
    if not root.is_dir():
        raise AiError("Pi 技能配置未部署", "pi_skills_unavailable", 503)
    try:
        manifest = build(root)
        if manifest != json.loads((root / "manifest.json").read_bytes()):
            raise ValueError("skill_manifest_changed")
        items = []
        for item in manifest["skills"]:
            source = (root / item["id"] / "SKILL.md").read_text(encoding="utf-8")
            native = manifest.get("schemaVersion") == 2
            head = source.split("---", 2)[1] if source.startswith("---\n") else ""
            name = re.search(r"^name:\s*(.+)$", head, re.M)
            description = re.search(r"^description:\s*(.+)$", head, re.M)
            if (not name or not description) and not native:
                raise ValueError("skill_frontmatter_missing")
            items.append({**item, "name": name[1] if name else item["id"], "description": description[1] if description else "审核内置技能；原生解析结果见工作区技能目录",
                "packageVersion": manifest["version"], "status": "available",
                "discovery": "reviewed_bundle_pending_native_discovery" if native else "configured_bundle"})
        return items
    except (OSError, ValueError, TypeError) as error:
        raise AiError("Pi 技能发现失败，未加载技能", "pi_skills_unavailable", 503) from error


def skill_selection(payload):
    if "skillRefs" in payload and "skillIds" in payload:
        raise AiError("请只提交一种技能选择")
    refs = payload.get("skillRefs", [])
    if not isinstance(refs, list) or len(refs) > 3:
        raise AiError("技能版本选择无效")
    for ref in refs:
        required = {"id", "packageVersion", "sha256"}
        fields(ref, required, required)
        if not (isinstance(ref["id"], str)
                and re.fullmatch(r"[a-z0-9-]{1,64}", ref["id"])
                and isinstance(ref["packageVersion"], str)
                and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", ref["packageVersion"])
                and isinstance(ref["sha256"], str)
                and re.fullmatch(r"[0-9a-f]{64}", ref["sha256"])):
            raise AiError("技能版本选择无效")
    ids = payload.get("skillIds", [ref["id"] for ref in refs])
    if (not isinstance(ids, list) or len(ids) > 3
            or any(not isinstance(item, str) for item in ids) or len(set(ids)) != len(ids)):
        raise AiError("技能标识无效")
    return ids, refs


def freeze_skills(ids, refs):
    selected = [item for item in skills() if item["id"] in ids]
    if refs:
        by_id = {item["id"]: item for item in selected}
        if any(
            ref["id"] not in by_id
            or any(ref[key] != by_id[ref["id"]][key] for key in ("packageVersion", "sha256"))
            for ref in refs
        ):
            raise AiError("所选 Pi 技能包版本已变更或撤回，请刷新并重新选择", "pi_skill_version_changed", 409)
    if len(selected) != len(ids):
        raise AiError("所选技能不在当前审核资源包中")
    if any(item["status"] != "available" for item in selected):
        raise AiError("所选技能尚未安装", "service_unavailable", 503)
    return selected


CODEX_FOLLOW_UP_DISPATCH_KIND = "codex_follow_up"
# Fixed, never derived from the client's own clientRequestId: the
# PiDispatch(operation, kind, request_id) unique constraint (pi_models.py's
# ai_pi_dispatch_identity_unique) is the only thing guaranteeing "at most one
# queued follow-up per operation" here, so this value must stay constant
# across every queue attempt on the same operation for that constraint to
# ever fire. A second queue attempt updates this same row's response_json in
# place (see _queue_codex_follow_up) rather than creating a second row.
CODEX_FOLLOW_UP_REQUEST_ID = "queued"


def _follow_up_row(operation_id, *, lock=False):
    if not operation_id:
        return None
    rows = PiDispatch.objects.select_for_update() if lock else PiDispatch.objects
    return rows.filter(operation_id=operation_id, kind=CODEX_FOLLOW_UP_DISPATCH_KIND,
                       request_id=CODEX_FOLLOW_UP_REQUEST_ID, status="prepared").first()


def _follow_up_view(row):
    if not row:
        return None
    entry = json.loads(row.response_json)
    if not entry:
        return None
    payload = entry["payload"]
    # A version identifies this operation and this edit, never an authorization.
    return {"operationId": row.operation_id, "version": digest([row.operation_id, entry]),
            "clientRequestId": entry["clientRequestId"], "message": payload["message"],
            "fileIds": payload.get("fileIds", []), "queuedAt": entry["queuedAt"]}


def queued_follow_up(session):
    return _follow_up_view(_follow_up_row(session.active_operation_id))


def _check_queue_version(actual, expected):
    if (actual["version"] if actual else None) != expected:
        raise AiError("排队消息已更新或已开始处理，请刷新后重试", "conflict", 409)


def _follow_up_receipt_id(session_id, key):
    return "pi-queued-" + digest([session_id, key])


def _remember_follow_up(session_id, operation_id, entry, *, existing_ok=True):
    # The reusable slot loses its previous key on edit/cancel. Keep an immutable
    # receipt without the message, including across capacity retries. Legacy
    # slots get their missing receipt the first time they are retired.
    _, created = PiDispatch.objects.get_or_create(
        id=_follow_up_receipt_id(session_id, entry["clientRequestId"]),
        defaults={"operation_id": operation_id, "kind": "client:codex_follow_up",
                  "request_id": entry["clientRequestId"], "request_digest": digest(entry["payload"]),
                  "status": "completed", "completed_at": timezone.now()})
    if not created and not existing_ok:
        raise AiError("该排队请求已经处理，请刷新后重新发送", "conflict", 409)


def _queue_codex_follow_up(session, key, payload, *, expected=None, moving=False):
    """The caller owns the session lock. Only the response, not the original
    dispatch binding, may change under the PostgreSQL identity trigger."""
    row = _follow_up_row(session.active_operation_id, lock=True)
    prior = _follow_up_view(row)
    if prior and key == prior["clientRequestId"]:
        if json.loads(row.response_json)["payload"] != payload:
            raise AiError("请求标识已绑定其他排队内容", "conflict", 409)
        return {"session": session_record(session), "queued": True, "replayed": True, "queuedFollowUp": prior}
    _check_queue_version(prior, expected)
    if prior:
        _remember_follow_up(session.id, row.operation_id, json.loads(row.response_json))
        event(session, "notice", {"message": "已替换上一条排队消息", "discardedClientRequestId": prior["clientRequestId"]})
    entry = {"clientRequestId": key, "payload": payload, "queuedAt": timezone.now().isoformat()}
    _remember_follow_up(session.id, session.active_operation_id, entry, existing_ok=moving)
    if row is None:
        row = PiDispatch.objects.create(id=uid("pi-dispatch"), operation_id=session.active_operation_id,
            kind=CODEX_FOLLOW_UP_DISPATCH_KIND, request_id=CODEX_FOLLOW_UP_REQUEST_ID,
            request_digest=digest(entry), status="prepared", response_json=canonical(entry))
    else:
        row.response_json = canonical(entry)
        row.save(update_fields=["response_json"])
    return {"session": session_record(session), "queued": True, "replaced": bool(prior),
            "queuedFollowUp": _follow_up_view(row)}


def edit_follow_up(session_id, payload, principal):
    from . import pi_codex
    fields(payload, {"version", "action", "message"}, {"version", "action"})
    if payload["action"] not in ("cancel", "replace"):
        raise AiError("排队操作无效")
    with mutation(principal):
        session = get_session(session_id, principal, lock=True)
        if (session.status not in {"queued", "running"} or pi_codex.engine_for(session) != "codex"
                or not PiOperation.objects.filter(pk=session.active_operation_id, session=session,
                    generation=session.generation, status__in=["queued", "running"], cancel_requested=False).exists()):
            raise AiError("排队消息已结束", "conflict", 409)
        row = _follow_up_row(session.active_operation_id, lock=True)
        _check_queue_version(_follow_up_view(row), identifier(payload["version"]))
        entry = json.loads(row.response_json)
        if payload["action"] == "cancel":
            _remember_follow_up(session.id, row.operation_id, entry)
            event(session, "notice", {"message": "已取消排队消息", "discardedClientRequestId": entry["clientRequestId"]})
            row.response_json = "{}"
        else:
            entry["revision"] = entry.get("revision", 0) + 1
            entry["payload"]["message"] = text(payload.get("message"), "消息", 200000)
            entry["editedAt"] = timezone.now().isoformat()
            row.response_json = canonical(entry)
        row.save(update_fields=["response_json"])
        return {"queuedFollowUp": _follow_up_view(row)}


def take_codex_follow_up(operation):
    """Consume at most once. Runtime grants deliberately disallow DELETE
    and operation rebinding on PiDispatch. Never store the consumed text."""
    with mutation():
        row = _follow_up_row(operation.id, lock=True)
        if row is None:
            return None
        entry = json.loads(row.response_json)
        if entry:
            _remember_follow_up(operation.session_id, row.operation_id, entry)
        row.status, row.response_json, row.completed_at = "completed", "{}", timezone.now()
        row.save(update_fields=["status", "response_json", "completed_at"])
    return entry or None


def discard_codex_follow_up(operation, reason, *, session=None):
    """User decision (batch 2 review): a queued follow-up is dropped --
    never silently lost, never carried into a later round -- on every path
    where the operation it was queued behind does not end in `succeeded`.
    Only a `succeeded` completion ever resumes it (pi_worker.
    _settle_codex_follow_up); every other outcome -- canceled (including
    the synchronous queued-abort path in abort() below, which never goes
    through pi_worker.complete() at all), failed, frozen/unknown, or a
    generation mismatch from a scope-changing message racing the queue --
    calls this instead so the user is told what happened to the message
    they sent.

    Pops the same way take_codex_follow_up does (operation-scoped, so a
    queued entry belonging to a *different*, still-active operation is
    never touched) and, only if one was actually present, records a visible
    "notice" event with a short, fixed Chinese reason string -- the same
    event type and shape codex_notice handling already uses. Writing the
    notice needs the session row (for event()'s own event_seq bump); most
    callers already have it locked moments earlier and can pass it in to
    avoid a second lookup/lock, but it is optional -- callers without one
    handy (pi_gateway.freeze, which only ever has the operation) have this
    look it up and lock it fresh instead. A session lookup/event-write
    failure here is swallowed (logged, not raised): every call site is
    itself already inside, or immediately after, a terminal transition for
    `operation` that must not be put at risk by this best-effort cleanup.
    """
    try:
        popped = take_codex_follow_up(operation)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "pi_service codex follow-up discard dequeue failed for operation %s; leaving any queued entry in place", operation.id)
        return
    if popped is None:
        return
    try:
        with mutation():
            from .pi_models import PiSession
            row = session if session is not None else PiSession.objects.select_for_update().get(pk=operation.session_id)
            # S1 (reviewer finding, 2026-12-07): carries the discarded
            # message's own clientRequestId (the one _queue_codex_follow_up
            # stored at queue time -- the exact id the frontend's own
            # mutate() minted and persisted to its pending-request ledger
            # before the original POST) so the frontend can clear that
            # specific pending entry on this notice alone, without ever
            # needing a PiOperation row to appear for it (one never will:
            # a discarded queue entry, unlike a resumed one, never becomes
            # an operation at all).
            discarded_client_request_id = popped.get("clientRequestId") if isinstance(popped, dict) else None
            event(row, "notice", {"message": f"排队消息已丢弃：{reason}"[:500],
                **({"discardedClientRequestId": discarded_client_request_id} if discarded_client_request_id else {})})
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "pi_service failed to record dropped-follow-up notice for operation %s", operation.id)


def prompt(session_id, payload, principal, *, resume_after=None):
    from . import pi_selection
    from . import pi_business
    from . import pi_network
    from . import projects
    from .project_models import AiProjectThread
    fields(payload, {"clientRequestId", "message", "modelId", "skillIds", "skillRefs", "scope", "fileIds",
        "shopSelection", "businessExecution", "network", "thinkingLevel", "engine", "queueVersion",
        "projectId", "ephemeral"}, {"clientRequestId", "message"})
    payload = dict(payload)
    expected = payload.pop("queueVersion", None)
    if expected is not None:
        identifier(expected, "queueVersion")
    ephemeral_param = None
    if "ephemeral" in payload and payload["ephemeral"] is not None:
        if type(payload["ephemeral"]) is not bool:
            raise AiError("ephemeral 必须是布尔值", "invalid_request", 400)
        ephemeral_param = payload["ephemeral"]
    raw_project_id = payload.get("projectId")
    if raw_project_id is not None and not isinstance(raw_project_id, str):
        raise AiError("projectId 无效", "invalid_request", 400)
    project_id_requested = (
        identifier(raw_project_id.strip(), "projectId")
        if isinstance(raw_project_id, str) and raw_project_id.strip()
        else None
    )
    if ephemeral_param is True and project_id_requested is not None:
        raise AiError("临时对话不支持绑定专题项目", "conflict", 409)
    business_grants = pi_business.grants(payload.get("businessExecution"))
    raw_thinking = payload.get("thinkingLevel")
    if raw_thinking is not None and (not isinstance(raw_thinking, str) or raw_thinking not in {"", "off", "minimal", "low", "medium", "high", "xhigh", "max"}):
        raise AiError("思考等级无效")
    key, message = identifier(payload["clientRequestId"], "clientRequestId"), text(payload["message"], "消息", 200000)
    existing_session = get_session(session_id, principal)
    from . import pi_codex, pi_retirement
    # A frozen session is normally revived into a new generation below; a
    # retired-host session must never be, it stays read-only history.
    pi_retirement.refuse_if_retired(existing_session)
    engine = pi_codex.engine_for(existing_session)
    if expected is not None and engine != "codex":
        raise AiError("只有 Codex 会话可替换排队消息")
    if "engine" in payload and payload["engine"] != engine:
        raise AiError("Pi 引擎与会话不一致", "pi_engine_mismatch", 409)
    scope = payload.get("scope", json.loads(existing_session.scope_json) if existing_session.status != "frozen" else principal.scope)
    if not valid_scope(scope) or not scope_covers(principal.scope, scope):
        raise AiError("本轮数据范围超出当前授权", "access_denied", 403)
    selection = pi_selection.normalize(payload.get("shopSelection", json.loads(existing_session.selection_json)), principal)
    if selection is not None and project_id_requested is not None:
        raise AiError("单店受限环境不支持绑定跨店专题项目", "access_denied", 403)
    # Admin-only, per-round authorization for the external-network tools
    # (web_search/web_fetch/image_generate). Validated once here, before the
    # operation is created, then frozen into that operation's own
    # payload_json.network below -- no tool argument and no later model text
    # can grant or widen it afterwards (pi_network.authorized() only ever
    # reads it back from the operation it was stored on). Rejected outright
    # alongside a single-shop `selection`: pi_selection.filter_catalog()
    # already hides every pi_business-surface tool from that environment's
    # catalog regardless of this grant, so storing "granted" here would only
    # ever sit stored-but-inert against what the model can actually call.
    # F2(a) (coordinator review): also rejected outright in plan mode, but
    # only when the payload actually asks for at least one flag -- an
    # all-false (or absent) `network` is already a no-op everywhere else
    # and must stay one here too. Same reasoning as the Codex engine's own
    # mode check just below (an unlocked read of the current mode is enough
    # for this fast, clear rejection at prompt() time; the authoritative
    # check that actually blocks a paid dispatch still happens at tool-
    # dispatch time via pi_native.authorize(kind="business"), since a user
    # can switch into plan mode after this exact prompt() call already
    # queued).
    raw_network = payload.get("network")
    if (isinstance(raw_network, dict) and any(raw_network.get(key) is True for key in ("search", "fetch", "image", "browser"))):
        from .pi_native import state_for as _network_state_for
        if _network_state_for(existing_session).mode != "execute":
            raise AiError("计划模式不支持联网、生图或浏览器授权，请先切换到执行模式", "pi_plan_read_only", 403)
    network_grant = pi_network.validate_network_grant(payload.get("network"), principal, shop_selection=selection)
    skill_ids, skill_refs = skill_selection(payload)
    from . import report_library
    mention_ids, _ = report_library.parse_skill_mentions(message)
    file_ids = payload.get("fileIds", [])
    if not isinstance(file_ids, list) or len(file_ids)>16:
        raise AiError("文件标识无效")
    # Contract 4.5's Codex-only prompt() gating: a Codex session never runs
    # the agent-tree/business-execution/plan machinery these three each
    # guard, so none of their payload shapes are even meaningful for it --
    # rejected up front (400/409, never an unknown effect) rather than
    # silently accepted and then ignored deeper in the dispatch. The fourth
    # check (require_codex_model) runs later, once `model` has actually been
    # resolved with its real modelId-or-workspace-default fallback -- not
    # re-derived here with a narrower fallback that could disagree with it.
    if engine == "codex":
        if business_grants:
            raise AiError("Codex 环境不支持业务执行授权", "pi_engine_unsupported", 400)
        if skill_ids or skill_refs:
            raise AiError("Codex 环境不支持技能选择", "pi_engine_unsupported", 400)
        from .pi_native import state_for as _codex_state_for
        if _codex_state_for(existing_session).mode != "execute":
            raise AiError("Codex 环境只支持执行模式", "pi_engine_unsupported", 400)
    from . import configuration
    from .pi_models import PiWorkspace, PiControl
    binding = digest({"payload": payload, "scope": scope, "role": principal.role, "shopSelection": selection})
    with mutation(principal):
        session = get_session(session_id, principal, lock=True)
        if resume_after is not None and (
                session.status != "idle" or session.active_operation_id or session.id != resume_after.session_id
                or (session.generation, session.epoch, session.operation_seq) !=
                   (resume_after.generation, resume_after.epoch, resume_after.seq)
                or session.scope_json != canonical(scope) or session.selection_json != canonical(selection)
                or not PiOperation.objects.filter(pk=resume_after.pk, session=session, status="succeeded",
                    cancel_requested=False, actor_role=principal.role).exists()):
            raise AiError("排队消息所属环境或当前任务已变化", "conflict", 409)
        from .pi_native import state_for
        native_state = state_for(session, lock=True)
        if native_state.transition_status != "stable":
            raise AiError("模式切换尚未完成，请观察原任务树", "pi_mode_switching", 409)
        prior = PiOperation.objects.filter(session=session, client_request_id=key).first()
        if prior:
            if prior.request_digest != binding:
                raise AiError("请求标识已绑定其他内容", "conflict", 409)
            if prior.generation != session.generation or session.status == "frozen":
                raise AiError("旧环境已隔离", "access_denied", 403)
            return {"session": session_record(session), "operation": operation_record(prior), "replayed": True}
        session_is_ephemeral = is_session_ephemeral(session)
        if session_is_ephemeral and ephemeral_param is False:
            raise AiError("临时对话不可中途转为普通对话", "conflict", 409)
        if not session_is_ephemeral and ephemeral_param is True:
            if (
                PiOperation.objects.filter(session=session).exclude(kind="environment:prewarm").exists()
                or AiProjectThread.objects.filter(thread_kind="agent", thread_id=session.id).exists()
            ):
                raise AiError("已存在的普通对话不可中途切换为临时对话", "conflict", 409)
        effective_ephemeral = session_is_ephemeral or (ephemeral_param is True)
        if effective_ephemeral and project_id_requested is not None:
            raise AiError("临时对话不支持绑定专题项目", "conflict", 409)
        if selection is not None and project_id_requested is not None:
            raise AiError("单店受限环境不支持绑定跨店专题项目", "access_denied", 403)
        subagent_sess = is_subagent_session(session)
        if subagent_sess and project_id_requested is not None:
            raise AiError("子代理会话不支持直接绑定项目", "subagent_session_cannot_bind_project", 400)
        bound_project = None
        bound_project_id = None
        if not effective_ephemeral and selection is None and not subagent_sess:
            existing_link = (
                AiProjectThread.objects.select_related("project")
                .filter(thread_kind="agent", thread_id=session.id)
                .order_by("-updated_at")
                .first()
            )
            if project_id_requested is not None:
                bound_project = projects._get_project(project_id_requested, principal)
                if bound_project.status != "active":
                    raise AiError("已归档项目不支持绑定对话", "conflict", 409)
                if existing_link is not None and existing_link.project_id != bound_project.id:
                    raise AiError("已绑定项目的对话不可中途更换为其他项目", "conflict", 409)
                bound_project_id = bound_project.id
            else:
                active_link = (
                    AiProjectThread.objects.select_related("project")
                    .filter(
                        thread_kind="agent",
                        thread_id=session.id,
                        project__owner_email=principal.email.lower(),
                        project__status="active",
                    )
                    .order_by("-updated_at")
                    .first()
                )
                bound_project_id = active_link.project_id if active_link else None
        from . import codex_artifacts
        protocol_v2 = engine == "codex" and codex_artifacts.enabled()
        active_operation = PiOperation.objects.filter(session=session, status__in=ACTIVE).first()
        if active_operation:
            if (engine == "codex" and active_operation.kind == "prompt" and not active_operation.cancel_requested
                    and active_operation.status in {"queued", "running"} and session.status in {"queued", "running"}
                    and (active_operation.id, active_operation.generation, active_operation.epoch) ==
                        (session.active_operation_id, session.generation, session.epoch)):
                if canonical(scope) != session.scope_json or canonical(selection) != session.selection_json:
                    raise AiError("排队消息不能切换店铺或数据范围", "conflict", 409)
                codex_artifacts.check_inputs(session, scope, file_ids, codex=True, v2=protocol_v2)
                return _queue_codex_follow_up(session, key, payload, expected=expected)
            raise AiError("会话已有执行或未知操作，请观察原操作", "pi_operation_active", 409)
        _check_queue_version(None, expected)
        if (engine == "codex" and resume_after is None
                and PiDispatch.objects.filter(pk=_follow_up_receipt_id(session.id, key)).exists()):
            raise AiError("该排队请求已经处理，请刷新后重新发送", "conflict", 409)
        # Pause/model controls and new prompts share this authority ordering.
        # The earlier optimistic session read is not a model/admission snapshot.
        workspace = PiWorkspace.objects.select_for_update().filter(session=session, generation=session.generation).first()
        if workspace and workspace.status in {"paused", "unknown"}:
            raise AiError("工作区已暂停或有未知控制，请先处理原回执", "pi_environment_paused", 409)
        if PiControl.objects.filter(session=session, generation=session.generation, status__in=["prepared", "queued", "sent", "accepted", "unknown"]).exists():
            raise AiError("工作区控制结果尚未确认", "pi_control_unknown", 409)
        model = configuration.resolve_model(payload.get("modelId") or (workspace.model_id if workspace else None))
        if engine == "codex":
            pi_codex.require_codex_model(model)
        # Validate mutable skill library state and unified daily dispatch budget AFTER
        # the idempotent `if prior:` replay check above so retries of already-admitted
        # requests never fail due to later skill toggles or quota exhaustion.
        library_skill_version = None
        if mention_ids:
            library_snapshot = report_library.snapshot()
            report_library.validate_skill_mentions(
                mention_ids, [{"name": "query_system_dataset"}], library=library_snapshot
            )
            library_skill_version = library_snapshot["version"]
        from . import chat as chat_module
        chat_module.dispatch_budget(principal.email.lower(), model.id)
        # A scope change starts a clean environment; no context or file is reused.
        if session.status == "frozen" or canonical(scope) != session.scope_json or canonical(selection) != session.selection_json or session.actor_role != principal.role:
            from .pi_native import rotate_root_environment
            rotate_root_environment(session)
            session.epoch += 1
            session.generation += 1
            session.runner_event_seq = 0
            session.scope_json, session.actor_role = canonical(scope), principal.role
            session.selection_json = canonical(selection)
            session.title = " ".join(message.split())[:60]
        from .pi_workspace import effective_model
        current_workspace = workspace if workspace and workspace.generation == session.generation else None
        effective_thinking = raw_thinking if raw_thinking is not None else (current_workspace.thinking_level if current_workspace else "")
        if effective_thinking:
            effective_model(model, effective_thinking)
        if raw_thinking is not None and current_workspace:
            current_workspace.thinking_level = effective_thinking
            current_workspace.save(update_fields=["thinking_level"])
        files = codex_artifacts.check_inputs(session, scope, file_ids, codex=engine == "codex", v2=protocol_v2)
        selected = freeze_skills(skill_ids, skill_refs)
        session.operation_seq += 1
        if session.title == "新对话":
            session.title = " ".join(message.split())[:60]
        from .pi_context import branch_binding
        from . import codex_guidance, pi_full_auto
        guidance = codex_guidance.pin(model.id, message, principal) if engine == "codex" else {}
        session_full_auto = (
            pi_full_auto.session_authorization(
                session, workspace_state=current_workspace.state_json if current_workspace else None
            ) == "full_auto"
            and principal.role == "admin"
            and principal.scope is None
            and scope is None
            and selection is None
            and native_state.mode == "execute"
        )
        if bound_project is not None:
            now_proj = timezone.now()
            AiProjectThread.objects.update_or_create(
                project=bound_project,
                thread_kind="agent",
                thread_id=session.id,
                defaults={"id": uid("ai-proj-thread"), "updated_at": now_proj},
            )
            bound_project.updated_at = now_proj
            bound_project.save(update_fields=["updated_at"])
        op = PiOperation.objects.create(id=uid("pi-op"), session=session, client_request_id=key, request_digest=binding,
            epoch=session.epoch, generation=session.generation, seq=session.operation_seq, actor_role=principal.role,
            scope_json=canonical(scope), model_id=model.id, model_version=model.version,
            skills_json=canonical(selected), payload_json=canonical({"message": message, "fileIds": files, "skillIds": skill_ids, "shopSelection": selection,
                **guidance,
                "nativeBranchBinding": branch_binding(session, workspace) if workspace and workspace.generation == session.generation else None,
                "businessExecution": {"allowedActions": business_grants},
                "engine": engine,
                **({"ephemeral": True} if effective_ephemeral else {}),
                **({"projectId": bound_project_id} if bound_project_id else {}),
                **({"fullAuto": True} if session_full_auto else {}),
                **({"artifactProtocol": 2} if protocol_v2 else {}),
                **({"thinkingLevel": effective_thinking} if effective_thinking else {}),
                **({"network": network_grant} if network_grant else {}),
                **({"librarySkillIds": mention_ids, "librarySkillVersion": library_skill_version} if mention_ids else {})}))
        pi_business.create_intents(session, op, business_grants, message, principal)
        session.active_operation_id, session.status = op.id, "queued"
        session.save()
        event(session, "user_message", {"text": message, **({"fileIds": files} if engine == "codex" else {})}, op)
        event(session, "status", {"status": "queued"}, op)
        return {"session": session_record(session), "operation": operation_record(op), "replayed": False}


def abort(session_id, payload, principal):
    fields(payload, {"clientRequestId", "operationId"}, {"clientRequestId"})
    identifier(payload["clientRequestId"], "clientRequestId")
    target = identifier(payload["operationId"], "operationId") if "operationId" in payload else None
    get_session(session_id, principal)
    with mutation(principal):
        session = get_session(session_id, principal, lock=True)
        prior = PiDispatch.objects.filter(operation__session=session, kind="client:abort", request_id=payload["clientRequestId"]).first()
        if prior:
            # A retry of an acknowledged stop can arrive after the next turn starts.
            # Never retarget it. A legacy client may omit operationId entirely.
            if target is not None and target != prior.operation_id:
                raise AiError("停止请求已绑定另一轮任务", "conflict", 409)
            if prior.operation.generation != session.generation:
                raise AiError("原任务所属环境已变化", "conflict", 409)
            return {"session": session_record(session), "operation": operation_record(prior.operation), "replayed": True}
        if target is not None and session.active_operation_id != target:
            raise AiError("原任务已结束或切换，请刷新后重试", "conflict", 409)
        op = PiOperation.objects.filter(id=session.active_operation_id, session=session, generation=session.generation).first()
        if target is not None and (not op or op.status not in ACTIVE):
            raise AiError("原任务已结束，请刷新后重试", "conflict", 409)
        from .pi_native import cancel_tree
        cancel_tree(session)
        if op:
            op.refresh_from_db()
        session.refresh_from_db()
        if not op or op.status not in ACTIVE:
            if op:
                PiDispatch.objects.create(id=uid("pi-control"), operation=op, kind="client:abort", request_id=payload["clientRequestId"],
                    request_digest=digest(payload), status="completed", completed_at=timezone.now())
            return {"session": session_record(session), "operation": operation_record(op) if op else None}
        op.cancel_requested = True
        if op.status == "canceling" and json.loads(op.payload_json).get("engine") == "codex":
            discard_codex_follow_up(op, "本轮已停止", session=session)
        # A request to stop cannot resolve an unknown POST or release its fence.
        #
        # Batch 2 item 6 (user decision): the real queued->canceled
        # transition for `op` (and the matching Codex follow-up discard)
        # already happened inside cancel_tree() -> pi_native._cancel_session
        # just above, for every session in the tree including this one
        # (the lone root session counts as a one-member "tree" here too).
        # op.refresh_from_db() right after that call means op.status here
        # is already "canceled", never still "queued" -- this branch is
        # therefore unreachable in practice (ACTIVE excludes "canceled", so
        # the early return above would already have fired first); kept only
        # as defense in depth in case that invariant is ever broken by a
        # future change to cancel_tree's own scope.
        if op.status == "queued":
            op.status = "canceled"
            session.active_operation_id, session.status = "", "idle"
            session.save()
            discard_codex_follow_up(op, "本轮已停止", session=session)
        elif op.status != "unknown":
            op.status, session.status = "canceling", "canceling"
            session.save()
        op.updated_at = timezone.now()
        op.save()
        stop_exports(op)
        from . import pi_business
        pi_business.cancel_parent(op)
        session.refresh_from_db(fields=["event_seq"])
        PiDispatch.objects.create(id=uid("pi-control"), operation=op, kind="client:abort", request_id=payload["clientRequestId"],
            request_digest=digest(payload), status="completed", completed_at=timezone.now())
        event(session, "status", {"status": op.status}, op)
        return {"session": session_record(session), "operation": operation_record(op)}


def stop_exports(operation):
    # Called in the same authority transaction as cancellation/completion. A
    # slow, already admitted page may finish its read, but cannot publish a file
    # or hold canceled operation completion open.
    from .pi_models import PiExport
    PiExport.objects.filter(operation=operation, status__in=["queued", "running"]).update(
        status="failed", error_code="pi_operation_canceled", updated_at=timezone.now())


def safe_name(file_name):
    name = text(file_name, "文件名", 160)
    if name in {".", ".."} or re.search(r'[\\/:<>"|?*\x00-\x1f]', name) or name.endswith((".", " ")):
        raise AiError("文件名无效")
    return name


def safe_file(file_name, mime_type, raw, maximum):
    name = safe_name(file_name)
    if mime_type not in MIME_TYPES or not isinstance(raw, bytes) or not 0 < len(raw) <= maximum:
        raise AiError("文件类型或大小无效", "payload_too_large", 413)
    return name


def save_file(session, operation, key, file_name, mime_type, raw, *, direction="input", manifest=None, request_binding=None):
    if not isinstance(mime_type, str) or not re.fullmatch(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", mime_type) or len(mime_type)>160:
        raise AiError("文件 MIME 类型无效")
    declared_mime = mime_type
    mime_type = mime_type if mime_type in MIME_TYPES else "application/octet-stream"
    source_path = None
    if direction != "input" and isinstance(file_name, str) and "/" in file_name:
        parts = file_name.split("/")
        if len(file_name)>500 or any(part in {"", ".", ".."} for part in parts) or "\\" in file_name:
            raise AiError("产物来源路径无效")
        source_path, file_name = file_name, parts[-1]
        file_name = hashlib.sha256(source_path.encode()).hexdigest()[:12]+"-"+file_name[-147:]
    name = safe_file(file_name, mime_type, raw, MAX_INPUT_FILE if direction == "input" else MAX_OUTPUT_FILE)
    sha = hashlib.sha256(raw).hexdigest()
    identity = request_binding or digest({"name": name, "mime": declared_mime, "sourcePath": source_path, "sha": sha, "generation": session.generation})
    old = PiFile.objects.defer("payload").filter(session=session, client_request_id=key).first()
    if old:
        if old.request_digest != identity:
            raise AiError("文件请求标识已绑定其他内容", "conflict", 409)
        return old
    from . import codex_artifacts
    codex_artifacts.admit_legacy(session, operation, len(raw))
    description = {"owner": session.owner_email, "conversationId": session.id, "operationId": operation.id if operation else None,
        "generation": session.generation, "sizeBytes": len(raw), "mimeType": mime_type, "declaredMimeType": declared_mime,
        "sourcePath": source_path, "sha256": sha, **(manifest or {})}
    f = PiFile.objects.create(id=uid("pi-file"), session=session, operation=operation, owner_email=session.owner_email,
        client_request_id=key, request_digest=identity, generation=session.generation, scope_json=operation.scope_json if operation else session.scope_json,
        file_name=name, mime_type=mime_type, size_bytes=len(raw), sha256=sha, direction=direction, manifest_json=canonical(description), payload=raw)
    event(session, "file_ready", {"file": file_record(f)}, operation)
    return f


def upload(session_id, payload, principal):
    fields(payload, {"clientRequestId", "fileName", "mimeType", "base64"}, {"clientRequestId", "fileName", "mimeType", "base64"})
    key = identifier(payload["clientRequestId"])
    if not isinstance(payload["base64"], str) or len(payload["base64"])>(MAX_INPUT_FILE+2)//3*4:
        raise AiError("附件超过 512 KiB", "payload_too_large", 413)
    try:
        raw = base64.b64decode(payload["base64"], validate=True)
    except (ValueError, TypeError) as error:
        raise AiError("文件不是有效 base64") from error
    get_session(session_id, principal)
    with mutation(principal):
        session = get_session(session_id, principal, lock=True)
        if session.status == "frozen":
            raise AiError("旧环境已隔离，请开始新会话", "access_denied", 403)
        from . import codex_artifacts, pi_codex
        from .pi_models import CodexArtifact
        if pi_codex.engine_for(session) == "codex":
            if codex_artifacts.enabled():
                # A lost v1 response may be replayed across a feature change.
                # New bytes always go through the independent validation gate.
                if not PiFile.objects.filter(session=session, client_request_id=key).exists():
                    return codex_artifacts.upload_small(session, key, payload, raw, principal)
            elif CodexArtifact.objects.filter(session=session, client_request_id=key).exists():
                raise AiError("该请求已由分片上传处理，请刷新会话查看", "conflict", 409)
        binding = digest({"payload": payload, "scope": principal.scope, "role": principal.role, "generation": session.generation})
        return {"file": file_record(save_file(session, None, key, payload["fileName"], payload["mimeType"], raw, request_binding=binding))}


def download(file_id, principal, *, content=False, params=None, codex_input=False):
    params = params or {}
    if "compare" in params:
        if content or params != {"compare": "1"}:
            raise AiError("版本比较仅支持文件详情的 compare=1")
        from .codex_versions import compare
        return compare(identifier(file_id), principal)
    if identifier(file_id).startswith("codex-art-"):
        from . import codex_artifacts
        return codex_artifacts.download(file_id, principal, content, params)
    fields(params, set())
    f = PiFile.objects.defer("payload").filter(id=identifier(file_id)).first()
    if not f:
        raise AiError("文件不存在", "not_found", 404)
    session = get_session(f.session_id, principal)
    from . import pi_retirement
    hidden = session.status == "frozen" and not pi_retirement.viewable(session, principal)
    if (hidden or session.owner_email != f.owner_email or session.generation != f.generation
            or not scope_covers(principal.scope, f.scope_json)
            or codex_input and f.direction not in {"input", "output", "export"}):
        raise AiError("文件不在当前授权范围", "not_found", 404)
    if codex_input and f.direction == "export":
        from .codex_dataset import check_reuse
        check_reuse(f, session)
    if not content:
        return {"file": file_record(f)}
    files = PiFile.objects.filter(pk=f.pk, session=session, session__generation=f.generation,
        session__actor_role=principal.role, session__scope_json=session.scope_json, session__owner_email=f.owner_email)
    if session.status != "frozen":
        files = files.exclude(session__status="frozen")
    body = files.values_list("payload", flat=True).first()
    if body is None:
        raise AiError("文件不在当前授权范围", "not_found", 404)
    raw = bytes(body)
    if len(raw) != f.size_bytes or hashlib.sha256(raw).hexdigest() != f.sha256:
        raise AiError("文件完整性核验失败", "service_unavailable", 503)
    return {"base64": base64.b64encode(raw).decode(), "mimeType": f.mime_type, "fileName": f.file_name, "sha256": f.sha256}


def principal_for(operation):
    session = PiSession.objects.get(id=operation.session_id)
    value = Principal(session.owner_email, session.owner_email, operation.actor_role, json.loads(operation.scope_json))
    try:
        value = current_principal(value, write=True, background=True)
        if (session.epoch, session.generation, session.active_operation_id) != (operation.epoch, operation.generation, operation.id):
            raise AiError("Pi 执行代际已失效", "access_denied", 403)
        if session.status == "frozen" or operation.status not in {"running", "canceling"}:
            raise AiError("Pi 执行权限已冻结", "access_denied", 403)
        return value
    except AiError:
        with mutation():
            locked = PiSession.objects.select_for_update().get(id=session.id)
            if (locked.active_operation_id, locked.epoch, locked.generation) == (operation.id, operation.epoch, operation.generation):
                _freeze(locked)
        raise


class PiWorkCanceled(AiError):
    """A local admission check proved this next unit has not been dispatched."""
    def __init__(self):
        super().__init__("Pi 已停止，禁止新增调用或发布产物", "pi_operation_canceled", 409)


def principal_for_work(operation):
    # Controls and terminal observations intentionally keep principal_for's
    # canceling access. Never send this ordinary stop through its freeze path.
    current = PiOperation.objects.get(pk=operation.pk)
    principal = principal_for(current)
    # Background authorization may involve a remote check. Cancellation can
    # commit while it runs when this helper is used outside a mutation block.
    current.refresh_from_db(fields=["cancel_requested", "status"])
    if current.cancel_requested or current.status != "running":
        raise PiWorkCanceled()
    return principal
